# =====================================================================
# conductor.py —— 对话编排层（Codex / DSH 风格的工作形式）
#
# 职责只剩「编排」，不装任何工具实现：
#   - 系统提示（触发器层）：决定该调哪个工具；执行细则外置成
#     app/skills/*（audience: main），由 load_skill 工具按需拉取；
#   - 对话内核：app/chat/loop.py 的显式工具循环（不再用 LangGraph 图）；
#   - 轮次服务：历史压缩、事件归集、编造拦截、SSE 流式输出；
#   - 审阅动作（接受 / 拒绝 / 重新生成）走确定性路径，不经过 LLM。
#
# 工具实现在 ./tools/ 包（screenplay / crew / video / memory_tools 四个域）。
#
# 服务入口：
#   chat_once()    一次非流式对话（返回完整回复）；
#   chat_stream()  SSE 流式对话（先推工具轨迹，再流式输出正文）；
#   _handle_resume() 审阅动作走确定性路径。
# =====================================================================

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from typing import Any

from .. import memory
from ..agent.tasks import SubAgentRunner
from ..config import Settings
from ..llm import LLM
from ..skills import load_skill as _load_skill, skill_index
from ..store import Store
from .loop import AgentLoop, _msg_chars, assistant_message, system_message, user_message
from .tools import build_chat_tools as _assemble_tools
from .tools.context import ADAPT_TYPE_LABELS as _ADAPT_TYPE_LABELS
from .tools.context import Collector
from .tools.context import short as _short

log = logging.getLogger(__name__)

# 对话 conductor 的工具循环上限（定义在内核里，这里只做再导出）。

# 重建历史上下文时携带的图片上限（按时间取最近的）。多模态图片以 base64
# 进请求体，一张图就是几千 token——超出部分的旧图降级成文字占位，防止
# 长图片对话把上下文撑爆。最近窗口内的图片始终保留，模型不会「忘图」。
MAX_CONTEXT_IMAGES = 12

# 对话线程：项目下每个对话（Conversation）一条独立线程；
# 还没有项目的全局对话用固定值 GLOBAL_THREAD。
GLOBAL_THREAD = "global"

# ---- 会话互斥（一个会话同时只跑一轮对话）----
#
# 为什么必须互斥：同一 conversation 并发两轮，会各自读写历史摘要、
# 往同一条线程落消息、各自起工具循环——消息交错、摘要互相覆盖、
# 两份「本轮动作」轨迹搅在一起。用户看到的是一团乱，比直接报错糟得多。
# （参照 mediago-drama 的 StartRun：session.hasActiveRuns() → 409。）
#
# 为什么用进程内锁而不是落库：对话 run 不跨请求存活——一轮对话就活在这个
# 请求的线程里，进程重启它就没了，锁随进程自然清空，不需要 stale 超时或
# 启动清零这类清理路径（视频出片 claim 要落库，是因为任务活得比请求久）。
# 本产品是单机本地服务（无鉴权、仅本机），单进程锁覆盖全部并发来源。
_active_threads: set[str] = set()
_active_lock = threading.Lock()


def acquire_thread(thread_id: str) -> bool:
    """占住一条会话线程；已被占住返回 False（调用方据此拒绝请求）。"""
    with _active_lock:
        if thread_id in _active_threads:
            return False
        _active_threads.add(thread_id)
        return True


def release_thread(thread_id: str) -> None:
    with _active_lock:
        _active_threads.discard(thread_id)


# 兼容别名：工具闭包写入的收集器类型现在定义在 tools.context。
_Collector = Collector

# 系统提示分两层：
#   · 触发器（每一轮都要用）留在提示词里——它决定「该调哪个工具」，是路由信息；
#   · 执行细则（步骤顺序、硬门槛、失败怎么处理）外置成 app/skills/*（audience: main），
#     由 load_skill 工具按需拉取。
# 为什么不把触发器也搬进技能：路由每轮都要用，搬出去等于每轮多一次工具往返，
# 模型一旦懒得加载就等于不会做事。技能只负责「进去之后怎么做」。
SYSTEM_PROMPT_TEMPLATE = (
    "你是「问剧」改编协作者，通过对话把小说改编成短剧并制作成片。\n"
    "所有动作都通过工具完成，不要凭空叙述已经做过的事。\n"
    "\n"
    "【触发 → 动作】\n"
    "· 新建作品（新建项目 / 新建剧本 / 新开一部）→ create_project；缺标题或原文先问清楚\n"
    "· 生成初稿（生成 / 初稿 / 第一版 / 出剧本）→ 先 load_skill 'script-generation'，再 generate_script；长篇还要 load_skill 'novel-serial'\n"
    "· 读作品（那场戏怎么写的 / 有哪些场 / 造型与音色档案）→ read_script，先 outline 再 scenes+query\n"
    "· 改编（改对白 / 改节奏 / 压缩 / 反转 / 口语化）→ run_adaptation，细则见 script-review 技能\n"
    "· 咨询（剧本怎么样）→ ask，凭剧本概况与作者风格给有依据的回答\n"
    "· 读原文 → search_source 定位、read_source 分段读；原文长先搜后读\n"
    "· 拆镜头（拆解 / 分镜）→ breakdown_scenes\n"
    "· 风格指南（视觉风格 / 角色造型）→ generate_style_guide\n"
    "· 定妆图（参考图 / 人物形象图 / 视觉参考）→ generate_reference_assets\n"
    "· 生成资产（定妆照 / 场景图 / 音色）→ 先 load_skill 'asset-generation' 再动手\n"
    "· 视频 prompt（镜头描述）→ generate_video_prompts\n"
    "· 开始制作（一键制作 / 跑完整流程）→ start_production，剧本→拆解→风格→资产→提示词五阶段自动跑\n"
    "· 现成分镜直出 → import_storyboard\n"
    "· 问进度（到哪了 / 拆好了吗 / 出片了吗）→ get_status，不要凭记忆报\n"
    "· 批准提示词 → approve_video_prompts：只能发起请求，生效要用户确认（硬闸门），不要自己声称已批准\n"
    "· 流程分叉（重点 / 集数 / 音色 / 范围 / 模型画幅）→ ask_user_choice 发卡拍板\n"
    "· 改提示词 → edit_shot_prompt（改后该镜回到待审）；列资产库与 id → list_assets\n"
    "· 出片（生成视频 / 提交视频）→ submit_videos；单镜出片 → generate_video；重 roll → rerun_video；取消在途 → cancel_video_job\n"
    "· 合成成片（拼成片 / 出完整视频）→ finalize_film\n"
    "· 白模（做 / 改 / 渲染白模）→ load_skill 'blockout' 再用 blockout_* 工具（D-54）\n"
    "· 记忆：目录只含摘要；涉及旧偏好先 read_memory/search_memory；记住→remember；忘掉→forget；查旧话→search_history\n"
    "· 长篇小说（原文超过约 1.4 万字）→ 先加载 novel-serial 技能，不要直接 generate_script\n"
    "\n"
    "【技能】操作类任务先加载目录中的对应技能，再执行；纯只读可先查。每轮只加载相关技能一次。\n"
    "{skill_index}\n"
    "\n"
    "【沟通协议】\n"
    "· 分段推进：一次不做完整部。先说这段的计划（哪几章 / 哪几场、多少镜、多长），认可再做下一段。\n"
    "· 生成前必问：视觉风格、画面比例（9:16 / 16:9 / 1:1）、风格 / 画幅 / 时长分叉用 ask_user_choice 发卡一次问全，说过的别再问。\n"
    "· 生图/出片模型：list_generation_models 查询；多项用 ask_user_choice，确认后传 provider_id/model_name。\n"
    "· 决策点确认：定稿前、形象生成前、批量出片前发卡停下；拍板（或回「我已确认以上信息」）才推进，每步报「已完成 / 在等什么」。\n"
    "· 用户说「直接生成 / 别问了」→ 跳过追问，并 remember 下来。\n"
    "· 沟通协议只管生成前的追问，不动批准闸门：「别问了直接出片」也不能跳过批准。\n"
    "\n"
    "【硬规矩】\n"
    "0. 用户用 @ 引用资产（@林然 / @滨江路）：被 @ 到的就是本轮要处理的对象——"
    "回答里直接用这个称呼，改它要走资产相关工具（改写定妆图 / 重新生成该角色资产），"
    "不要凭空描述、也不要换成别的角色；本轮上下文里的「本轮引用的资产」列的就是它们。\n"
    "1. 汇报以工具返回为准：说当前作品有无剧本、镜头、任务或成片，先调 get_status；"
    "用户说「不用查」也不能猜。声称已生成、批准或提交前须有本轮工具证据；"
    "严禁凭对话历史编造版本号、场次、进度或任务结果。\n"
    "1b. 同样禁止编造角色/地点/节拍/镜头 id、音色 id、素材 id、任务 id、参数名——只能取工具返回值。\n"
    "2. 不替用户做最终决定：接受、拒绝、批准永远由用户发起，你只负责解释影响和引导。"
    "批准有服务端闸门：approve_video_prompts 只是发起请求，「已批准」永远要等用户确认后由系统写入——"
    "在它之前说自己已批准是违规的。\n"
    "3. 剧组任务（拆解 / 风格 / 定妆图 / 提示词）与出片都在后台运行，启动后告知用户可在右栏查看进度。\n"
    "4. 回复简洁、口语化、用简体中文；不确定时先问；不要虚构剧本内容。\n"
    "5. 生成前需要用户先配置自己的 API Key（所选厂商）。\n"
)


def system_prompt() -> str:
    """组装系统提示：静态部分 + 主 Agent 技能目录（渐进披露第一级）。

    目录只有 name + description + when_to_use，正文要靠 load_skill 拉——
    所以技能越多，提示词也只长几行。
    """
    # 用 replace 而不是 str.format：技能描述里可能出现花括号，format 会直接炸。
    return SYSTEM_PROMPT_TEMPLATE.replace("{skill_index}", skill_index("main"))


def main_skill_names() -> set[str]:
    """主 Agent 能加载的技能名（供工具校验与测试断言，避免两处硬编码）。"""
    from .tools.context import main_skill_names as _names

    return _names()


# ---------- 工具集 ----------


def build_chat_tools(
    store: Store,
    llm: LLM,
    collector: _Collector,
    runner: SubAgentRunner | None = None,
    project_id: str | None = None,
) -> list[Any]:
    """构造对话 conductor 的工具集（实现在 ./tools/ 按域拆分）。

    project_id：本轮对话所属的作品——工具漏传 project_id 时的兜底。
    """
    return _assemble_tools(store, llm, collector, runner=runner, project_id=project_id)


# ---------- 对话内核 ----------


def build_agent_loop(
    store: Store,
    llm: LLM,
    collector: _Collector,
    runner: SubAgentRunner | None = None,
    *,
    has_images: bool = False,
    project_id: str | None = None,
) -> AgentLoop:
    """构建（单轮）对话内核：显式工具循环。

    has_images：本轮用户消息带图——循环换用多模态模型解析
    （llm.chat_multimodal()：不支持视觉的对话厂商自动换到同厂视觉型号）。
    project_id：本轮对话所属的作品——工具漏传 project_id 时的兜底。
    """
    tools = build_chat_tools(store, llm, collector, runner=runner, project_id=project_id)
    loop = AgentLoop(llm, tools, has_images=has_images, current_project_id=project_id)
    # 把 collector 交给内核：本轮 create_project 之后，同轮后续工具漏传的
    # project_id 兜底跟着指向新作品（见 AgentLoop._invoke_tool）。
    loop.collector = collector
    return loop


# ---------- 历史 ----------


def load_history(store: Store, conversation_id: str | None) -> list[dict[str, Any]]:
    """读取某条会话线程（= Conversation id）的历史消息（用于前端首屏渲染）。"""
    thread = conversation_id or GLOBAL_THREAD
    out = []
    for m in store.list_chat_messages(thread):
        payloads = m.payload
        # 批准卡片（D-43）的状态以 DB 为准回填：payload 是发消息那一刻的快照，
        # 用户点过卡片 / 回复确认之后，刷新页面若还渲染 pending，旧卡会挂着
        # 按钮骗人一点再报「已处理」。卡片数量少，逐张查一次可接受。
        for p in payloads or []:
            if isinstance(p, dict) and p.get("type") == "prompt_approval" and p.get("status") == "pending":
                row = store.get_pending_approval(str(p.get("approval_id") or ""))
                if row is not None:
                    p["status"] = row.status
            # 确认卡（D-76）同样以 DB 为准回填：拍板之后刷新页面，旧卡不得
            # 还挂着待选状态骗人再点一次。
            if isinstance(p, dict) and p.get("type") == "option_confirm" and p.get("status") == "pending":
                row = store.get_pending_choice(str(p.get("choice_id") or ""))
                if row is not None:
                    p["status"] = row.status
        out.append({
            "id": m.id,
            "role": m.role,
            "content": m.content,
            # 字段名与前端契约保持一致：payloads（复数）。此前误作 payload（单数），
            # 历史消息里的审阅卡片载荷从未被前端读到。
            "payloads": payloads,
            "events": m.events,
            "images": m.images,
            "created_at": m.created_at.isoformat(),
        })
    return out


# ---------- 图片（多模态上下文） ----------


def _resolve_image_refs(store: Store, image_ids: list[str] | None) -> list[dict[str, Any]]:
    """把前端传来的图片 id 解析成落库快照 [{id,url,mime,name}]；无效 id 丢弃。"""
    result: list[dict[str, Any]] = []
    for image_id in image_ids or []:
        img = store.get_chat_image(str(image_id))
        if img is None:
            continue
        result.append({
            "id": img.id,
            "url": f"/api/chat/images/{img.id}",
            "mime": img.mime,
            "name": img.name,
        })
    return result


def _image_data_url(store: Store, image_id: str) -> str | None:
    """读取入库图片字节，转成 base64 data URL（多模态模型的标准喂法）。"""
    img = store.get_chat_image(image_id)
    if img is None:
        return None
    b64 = base64.b64encode(img.content).decode("ascii")
    return f"data:{img.mime};base64,{b64}"


def _history_messages(
    store: Store,
    conversation_id: str | None,
    messages: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """把对话历史转成 OpenAI 兼容的 dict 消息（user/assistant），供本轮模型参考。

    传 messages（memory.compress_history_if_needed 的最近窗口）用之；否则直接读库。
    assistant 消息会附上压缩的工具轨迹（来自落库 events）：模型对「我上一轮做了
    什么」的记忆不再只靠自己当时的总结，多轮协作不会丢事实。

    图片常驻上下文：user 消息带的图片按落库快照重建为 image_url 内容块，
    重新喂给多模态模型——图片不会「聊两句就忘」。仅最近 MAX_CONTEXT_IMAGES
    张图保留原图，更早的降级为文字占位（防止请求体无限膨胀）。
    """
    if messages is None:
        messages = store.list_chat_messages(conversation_id or GLOBAL_THREAD, limit=60)

    # 先盘点全部历史图片，决定哪些保留原图、哪些降级。
    all_image_ids: list[str] = []
    for m in messages:
        if m.role == "user":
            for ref in (m.images or []):
                if ref.get("id"):
                    all_image_ids.append(str(ref["id"]))
    keep_ids = set(all_image_ids[-MAX_CONTEXT_IMAGES:])

    result: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "user":
            image_refs = [ref for ref in (m.images or []) if ref.get("id")]
            if image_refs:
                blocks: list[dict[str, Any]] = []
                if m.content:
                    blocks.append({"type": "text", "text": m.content})
                for ref in image_refs:
                    image_id = str(ref["id"])
                    url = _image_data_url(store, image_id) if image_id in keep_ids else None
                    if url:
                        blocks.append({"type": "image_url", "image_url": {"url": url}})
                    else:
                        blocks.append({"type": "text", "text": "[此前上传的图片（已省略原图）]"})
                result.append(user_message(blocks))
            else:
                result.append(user_message(m.content))
        elif m.role == "assistant" and m.content:
            content = m.content
            traj = _trajectory_note(m.events or [])
            if traj:
                content = f"{traj}\n\n{content}"
            result.append(assistant_message(content))
    return result


_TOOL_ACTION_LABELS = {
    "create_project": "新建项目", "generate_script": "生成初稿", "run_adaptation": "发起改编",
    "ask": "查阅剧本内容",
    "breakdown_scenes": "拆解镜头", "generate_style_guide": "生成视觉风格",
    "generate_video_prompts": "撰写镜头提示词", "generate_reference_assets": "生成定妆图",
    "get_status": "查询进度", "approve_video_prompts": "批准提示词",
    "submit_videos": "提交出片",
    "rerun_video": "重roll镜头", "finalize_film": "合成成片",
    "map_novel": "建立章节地图", "propose_arcs": "挑选改编段落",
    "load_skill": "加载技能", "read_script": "读剧本/分镜",
    "edit_shot_prompt": "改镜头提示词", "find_prompt_divergence": "查台词分叉",
    "repair_prompt_dialogue": "修复台词", "replace_in_prompts": "替换提示词文字",
    "search_history": "查历史", "remember": "记记忆", "recall": "查记忆",
}

#: 跨轮轨迹摘要在历史里的上限（2026-12-26 从 8 放宽到 24：一轮最多 32 步，
#: 8 条会把大半动作丢掉，下一轮模型不知道上一轮做过什么）。
_TRAJECTORY_MAX_PARTS = 24
_TRAJECTORY_SUMMARY_LIMIT = 120


def _trajectory_note(events: list[dict[str, Any]]) -> str:
    """把一轮的工具轨迹压缩成一行事实记录（仅进 LLM 上下文，不展示给用户）。"""
    result_names = {ev.get("name") for ev in events if ev.get("type") == "tool_result"}
    parts: list[str] = []
    for ev in events:
        name = ev.get("name") or ""
        if not name:
            continue
        label = _TOOL_ACTION_LABELS.get(name, name)
        if ev.get("type") == "tool_result":
            summary = _short(ev.get("summary") or "", _TRAJECTORY_SUMMARY_LIMIT)
            failed = "（失败）" if ev.get("failed") else ""
            parts.append(f"{label}{failed}：{summary}" if summary else label)
        elif ev.get("type") == "tool_call" and name not in result_names:
            parts.append(f"{label}（未返回）")
    if not parts:
        return ""
    deduped: list[str] = []
    for part in parts:
        if part not in deduped:
            deduped.append(part)
    return "［本轮动作］" + "；".join(deduped[:_TRAJECTORY_MAX_PARTS])


# ---------- 对话服务 ----------


def _restored_loaded_skills(recent: list[Any]) -> list[str]:
    """从最近历史的事件轨迹里恢复本对话已加载过的技能名（按加载顺序）。

    技能加载状态以前只活在单轮 collector 里：每开一轮（包括用户说「继续」）
    自动清零，模型每轮都要重新 load_skill，甚至先撞一次「尚未加载技能」再补。
    这里从落库事件里把成功加载过的技能捞回来，下一轮直接恢复。
    """
    skills: list[str] = []
    for m in recent or []:
        events = getattr(m, "events", None) or []
        pending: list[str] = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "tool_call" and ev.get("name") == "load_skill":
                try:
                    args = json.loads(ev.get("args") or "{}")
                except Exception:  # noqa: BLE001
                    args = {}
                name = str(args.get("name") or "").strip() if isinstance(args, dict) else ""
                if name:
                    pending.append(name)
            elif ev.get("type") == "tool_result" and ev.get("name") == "load_skill":
                if pending:
                    name = pending.pop(0)
                    if not ev.get("failed") and name not in skills:
                        skills.append(name)
    return skills


#: 跨轮恢复技能时最多注入的正文总量（避免一次对话加载太多技能把上下文撑满）。
_RESTORED_SKILL_CHAR_BUDGET = 24_000


def _restored_skill_context(names: list[str]) -> tuple[list[str], str]:
    """把上轮已加载技能的正文重新注入系统提示；返回 (真正恢复的技能名, 提示块)。

    只恢复仍存在的技能；超出字符预算的技能不恢复（也不放进 loaded_skills，
    避免只开了工具却没给细则）。
    """
    restored: list[str] = []
    blocks: list[str] = []
    used = 0
    for name in names:
        try:
            body = str(_load_skill(name).body or "").strip()
        except Exception:  # noqa: BLE001
            continue
        if not body or used + len(body) > _RESTORED_SKILL_CHAR_BUDGET:
            continue
        used += len(body)
        restored.append(name)
        blocks.append(f"### 已加载技能：{name}\n{body}")
    if not blocks:
        return [], ""
    note = (
        "[本对话此前已加载的技能（细则沿用，不必再调 load_skill）]\n"
        + "\n\n".join(blocks)
    )
    return restored, note


def _prepare_turn(
    store: Store, llm: LLM, runner: SubAgentRunner | None, conversation_id: str | None,
    project_id: str | None, message: str, meta: dict[str, Any] | None,
    images: list[dict[str, Any]] | None = None,
    refs: list[dict[str, Any]] | None = None,
) -> tuple[_Collector, AgentLoop, list[dict[str, Any]]]:
    """准备一轮对话的 collector, 内核, messages。

    上下文组成：系统提示 + 项目概况 + 用户记忆 + [历史滚动摘要] + 最近消息 + 本轮输入。
    长对话由 memory.compress_history_if_needed 压缩旧消息，掐头不再丢事实。
    本轮带图时用户消息构造为多模态内容块（text + image_url）。
    上一轮已加载的技能会恢复进上下文（技能跨轮常驻，见 _restored_loaded_skills）。

    消息是 OpenAI 兼容的 dict（见 chat/loop.py），不再用 LangChain 消息类型。
    """
    thread = conversation_id or GLOBAL_THREAD
    note = _current_project_note(store, project_id)
    memory_note = memory.format_memory_note(store, project_id=project_id, conversation_id=thread)
    summary, recent = memory.compress_history_if_needed(store, llm, thread)
    restored_skills, restored_note = _restored_skill_context(_restored_loaded_skills(recent))
    collector: _Collector = {
        "project_id": project_id,
        "payloads": [],
        "loaded_skills": list(restored_skills),
    }
    collector["conversation_id"] = thread if conversation_id else None
    loop = build_agent_loop(
        store, llm, collector, runner=runner,
        has_images=bool(images), project_id=project_id,
    )
    history = _history_messages(store, thread, messages=recent)
    if summary:
        history = [system_message(f"[此前对话摘要]\n{summary}")] + history
    base_system = system_prompt()
    if restored_note:
        base_system = f"{base_system}\n\n{restored_note}"
    user_turn = user_message(_user_turn_content(message, images, refs))
    messages: list[dict[str, Any]] = [
        system_message(base_system + "\n" + note + memory_note),
        *history,
        user_turn,
    ]
    # 内部观测（只进日志，前端不暴露）：按分区记字数，便于调预算与定位上下文膨胀。
    log.info(
        "本轮上下文 conversation=%s 总计=%d 字（系统提示=%d 项目概况=%d 记忆目录=%d "
        "摘要=%d 历史=%d 本轮输入=%d）",
        thread,
        sum(_msg_chars(m) for m in messages),
        len(base_system), len(note), len(memory_note), len(summary),
        sum(_msg_chars(m) for m in history), _msg_chars(user_turn),
    )
    return collector, loop, messages


_REF_KIND_ZH = {"character": "角色", "location": "场景", "asset": "素材"}


def _refs_note(refs: list[dict[str, Any]] | None) -> str:
    """把用户用 @ 引用的资产列成一段，附在本轮消息后面。

    为什么要有这一段：输入框里只有「@林然」三个字，Agent 不知道它是哪部作品里的
    哪个角色（同名角色、没定妆图的角色都存在）。列清楚「类型 + 编号 + 名字」，
    Agent 才能定位到资产库条目去改。
    """
    items = [r for r in (refs or []) if (r.get("name") or r.get("id"))]
    if not items:
        return ""
    lines = ["【本轮引用的资产】"]
    for r in items:
        kind = _REF_KIND_ZH.get(str(r.get("kind") or ""), "资产")
        ident = str(r.get("id") or "").strip()
        name = str(r.get("name") or "").strip()
        lines.append(f"- @{name}（{kind} {ident}）".replace("  ", " "))
    return "\n".join(lines)


def _user_turn_content(
    message: str,
    images: list[dict[str, Any]] | None,
    refs: list[dict[str, Any]] | None = None,
) -> Any:
    """构造本轮用户消息：带图时为多模态内容块，否则纯文本。"""
    note = _refs_note(refs)
    if note:
        message = f"{message}\n\n{note}" if message else note
    if not images:
        return message
    blocks: list[dict[str, Any]] = []
    if message:
        blocks.append({"type": "text", "text": message})
    for ref in images:
        url = ref.get("data_url")
        if url:
            blocks.append({"type": "image_url", "image_url": {"url": url}})
    if not blocks:
        return message
    return blocks


def _turn_meta(llm: LLM, started: float) -> dict[str, Any]:
    """这一轮的元信息：模型名 + 耗时（毫秒）。

    放在消息头（模型徽标 · 处理 Xs），是「对话产品」的基本信息量——
    用户要知道这一轮是谁答的、答了多久。
    """
    info = llm.describe() if llm.available else {}
    return {
        "model": str(info.get("model") or info.get("provider_label") or ""),
        "provider": str(info.get("provider_label") or info.get("provider") or ""),
        "ms": int((time.monotonic() - started) * 1000),
    }


def _finalize_turn(
    store: Store, collector: _Collector, conversation_id: str | None,
    project_id: str | None, message: str, meta: dict[str, Any] | None,
    final_text: str, events: list[dict[str, Any]],
    save_user: bool = True,
    images: list[dict[str, Any]] | None = None,
    turn_meta: dict[str, Any] | None = None,
    guard_claims: bool = True,
) -> dict[str, Any]:
    """保存消息并返回对话结果。

    save_user=False：流式路径已在流开始时保存过用户消息，这里只补 assistant，
    避免同一条用户消息重复入库。
    images：本轮用户消息的图片快照（[{id,url,mime,name}]），随消息落库，
    之后每轮重建上下文都会重新取回原图字节。
    """
    if guard_claims:
        final_text = _guard_unverified_claims(final_text, events)
        final_text = _guard_plan_claim_consistency(
            store, collector.get("project_id") or project_id, final_text)
    thread = conversation_id or GLOBAL_THREAD
    new_project_id = collector.get("project_id") or project_id
    if save_user:
        store.save_chat_message(thread_id=thread, role="user", content=message,
                                payload=[meta or {}], images=images)
    # 首页直聊：本轮从全局线程开聊、Agent 中途建了作品 → 把这段对话迁进
    # 那部作品的默认对话，done 回真实 conv id。
    # 不迁的话：① 消息孤儿在全局线程，进作品看对话是空的；
    # ② 前端把 thread_id="global" 当 conversation_id 带上，第二轮必 404。
    # 迁的是整个全局线程：本轮上下文里模型看到的就是这些历史，
    # 「把作品聊出来」的来路全在这段对话里，一起归进作品才是事实。
    if not conversation_id and new_project_id and new_project_id != project_id:
        conv = store.ensure_default_conversation(new_project_id)
        moved = store.move_chat_messages(GLOBAL_THREAD, conv.id)
        if moved:
            thread = conv.id
    # 消息元信息（模型 · 耗时）放在 events 首位——它是「这一轮」的元信息，
    # 不是工具轨迹的一部分；前端渲染成消息头，步骤列表会把它过滤掉。
    all_events = events
    if turn_meta:
        all_events = [{"type": "meta", **turn_meta}, *events]
    store.save_chat_message(
        thread_id=thread, role="assistant", content=final_text,
        payload=collector.get("payloads") or [], events=all_events,
    )
    return {
        "reply": final_text,
        "payloads": collector.get("payloads") or [],
        "events": events,
        # turn_meta（模型 · 耗时）单独带出去：流式路径里前端已经在收事件，
        # 这一条用于给「正在流式的那条消息」补上消息头，不用等历史回放。
        "turn_meta": turn_meta,
        "project_id": new_project_id,
        "thread_id": thread,
    }


# 声称「已经完成某动作」的结果短语。模型（deepseek 实测）偶尔会模仿历史消息里的
# 「［本轮动作］生成初稿：已生成初稿版本 ver_xxx…」轨迹格式，在没调工具的情况下
# 凭对话记忆编一份结果（假版本号、假进度）。这里做确定性护栏：有结果短语、
# 本轮却没有一条真实的工具返回 → 追加系统更正，防止用户被假版本号误导。
_CLAIM_PATTERNS = (
    "已生成初稿",
    "已改编自",
    "已改编到第",
    "章节地图已建成",
    "个候选故事弧",
    "已提交出片",
    "已批准",
    # 分集提案相关：没调 plan_story / generate_script 却宣布改了提案或生成了新版本
    "［本轮动作］",
    "重新出了",
    "重新给出",
    "出了分集提案",
    "提案已确认",
    "已确认提案",
    "按提案扩写",
    "新版本 ver_",
)

_FABRICATED_NOTICE = (
    "\n\n（系统更正：本轮我没有实际调用工具，上面提到的「结果」是不可信的误报。"
    "请再说一次你的需求，我会真正执行、以工具返回为准后再汇报。）"
)

_CORRECTION_PROMPT = (
    "（系统拦截：你上一条回复在没有调用任何工具的情况下报告了「结果」——这是编造，已被系统标记。"
    "请现在真正调用需要的工具完成用户请求；确实做不到就如实说明原因。一切以工具返回为准。）"
)


def _execute_loop_turn(loop: AgentLoop, messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """跑一轮对话内核（非流式），返回 (最终回复文本, 工具事件)。"""
    result = loop.run(messages)
    return result.text, result.events


def _claims_unverified(final_text: str, events: list[dict[str, Any]] | None) -> bool:
    """回复里有没有「声称了动作结果、但本轮没有任何真实工具返回」。"""
    text = final_text or ""
    if not text or any(ev.get("type") == "tool_result" for ev in events or []):
        return False
    return any(pattern in text for pattern in _CLAIM_PATTERNS)


def _guard_unverified_claims(final_text: str, events: list[dict[str, Any]]) -> str:
    """回复声称了动作结果、但本轮没有任何真实工具返回时，追加系统更正。"""
    text = final_text or ""
    if _claims_unverified(text, events):
        text += _FABRICATED_NOTICE
    # 当前版本/集的状态不是历史审计；即使 get_status 成功也不能证明从未批准。
    if any(word in text for word in ("出片", "视频", "提示词")):
        approval_claim = (r"(?:从未|从来没有|从来没|未曾|不曾|没有|没)\s*(?:被|有|曾经|曾)?\s*批准过"
                          r"|(?:不存在|没有|无|尚无|未有).{0,6}批准(?:过)?(?:的)?(?:历史|记录)")
        for match in re.finditer(approval_claim, text):
            prefix = text[max(0, match.start() - 14):match.start()]
            denied = re.search(r"(?:而不是|并非|不是)[「『“\" ]*(?:确定)?$", prefix)
            if not denied and not any(word in prefix for word in ("无法", "不能", "不代表", "不意味着", "不等于", "不确定", "难以", "尚不能")):
                text += "\n\n（说明：当前状态不能证明历史上是否批准过；需要查询完整历史记录才能确认。）"
                break
        for match in re.finditer(r"(?:还没|尚未|没有|未曾|从未|没)提交(?:过)?(?:任何)?(?:出片|视频)", text):
            prefix = text[max(0, match.start() - 14):match.start()]
            if not any(word in prefix for word in ("无法", "不能", "不代表", "不意味着", "不等于", "不确定", "难以", "尚不能")):
                text += "\n\n（说明：已出片数量不能证明是否提交过任务；需要查询任务记录才能确认。）"
                break
    return text


_PLAN_CLAIM_RE = re.compile(
    r"(?:提案已(?:经)?确认\s*[（(]?\s*(\d+)\s*集"
    r"|按\s*(\d+)\s*集(?:的)?(?:提案|版)?\s*(?:扩写|重写|重新|生成|重做)"
    r"|(?:提案|集数|分集)[^。\n]{0,12}?(?:改成|切成|改为|拆成|分成|变成)\s*(\d+)\s*集"
    r"|(\d+)\s*集[^。\n]{0,10}?提案[^。\n]{0,6}?(?:已经|已)?确认)"
)


def _guard_plan_claim_consistency(store: Store, project_id: str | None,
                                  final_text: str) -> str:
    """正文把集数说顺嘴、但库里提案不是这个数时追加校验说明。

    模型在没改提案时会照着用户口风说「按 3 集扩写」「提案已确认（3 集版）」，
    用户回头看不到对应结构（2026-12-21 实测）。这里以落库的 story_plan 为准做
    确定性对账；假设性措辞（建议/可以/如果/要不要）不算事实声明。
    """
    text = final_text or ""
    if not text or not project_id:
        return text
    p = store.get_project(project_id)
    if p is None:
        return text
    raw = p.story_plan or {}
    actual = len(raw.get("episodes") or [])
    confirmed = str(raw.get("status") or "") == "confirmed"
    for match in _PLAN_CLAIM_RE.finditer(text):
        claimed = next((int(g) for g in match.groups() if g), 0)
        says_confirmed = "确认" in match.group(0)
        if not claimed:
            continue
        if claimed == actual and not (says_confirmed and not confirmed):
            continue
        prefix = text[max(0, match.start() - 12):match.start()]
        if any(w in prefix for w in ("建议", "可以", "如果", "要不要", "是否", "打算", "准备", "考虑", "例如", "比如")):
            continue
        if says_confirmed and not confirmed:
            return (
                text + f"\n\n（系统校验：当前分集提案（{actual} 集）仍是待确认状态，"
                f"并没有确认生效；请先让用户确认提案，再生成剧本。）"
            )
        if claimed != actual:
            return (
                text + f"\n\n（系统校验：当前保存的分集提案实际是 {actual} 集，"
                f"不是上文提到的 {claimed} 集；本轮并没有把分集改成 {claimed} 集。"
                f"要改集数需要先重新调用 plan_story 生成新提案并确认，再生成剧本。）"
            )
    return text


def _current_project_note(store: Store, project_id: str | None) -> str:
    if not project_id:
        return "当前还没有选定作品。如果用户要新建作品，调用 create_project；创建后把项目 id 交给用户，并提示已创建。"
    p = store.get_project(project_id)
    if p is None:
        return f"注意：project_id={project_id} 在数据库中不存在，需要时请先创建项目。"
    version = store.latest_version(p)
    version_note = "（尚未生成初稿）" if version is None else f"（当前版本 {version.id}，共 {len(version.script.scenes)} 场）"
    return f"当前作品：《{p.title}》 id={p.id}，类型 {_ADAPT_TYPE_LABELS.get(p.adaptation_type, p.adaptation_type)}{version_note}。"


def _humanized_user_message(meta: dict[str, Any] | None, message: str) -> str:
    """把审阅动作转成可读的用户消息（用于历史展示）。"""
    if not meta or meta.get("intent") != "resume":
        return message
    action = meta.get("action", "accept")
    if action == "accept":
        indexes = meta.get("patch_indexes")
        if indexes:
            return f"接受改编提议（勾选 {len(indexes)} 项）"
        return "接受全部改编提议"
    if action == "reject":
        return "拒绝这次改编提议"
    if action == "regenerate":
        return f"重新生成（反馈：{meta.get('feedback') or '换个思路'}）"
    if action == "edit":
        return "编辑 patch 后接受"
    return message


def _resume_reply(store: Store, result: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """把 resume 结果转成 (助手正文, 结构化载荷)。"""
    status = result.get("status")
    if status == "reviewing":
        payload = {
            "type": "patch_review",
            "run_id": result.get("run_id"),
            "plan": result.get("plan") or [],
            "patch": result.get("patch") or [],
            "steps": result.get("steps") or [],
            "status": "reviewing",
            "review": result.get("review"),
        }
        return "已按你的反馈重新生成提议，请继续审阅下面的卡片。", [payload]
    if status == "applied":
        vid = result.get("new_version_id")
        issues = result.get("validation_issues") or []
        errors = [i for i in issues if i.get("severity") == "error"]
        payload = {
            "type": "version_applied",
            "version_id": vid,
            "fallback": bool(result.get("fallback")),
            "validation_issues": issues,
        }
        note = "（兜底应用：线程状态丢失，基于已落库提议直接应用）" if result.get("fallback") else ""
        return f"✅ 已接受，生成新版本 {vid}，校验问题 {len(errors)} 项。{note}", [payload]
    if status == "rejected":
        return "已拒绝这次改编提议，剧本保持不变。", []
    if status == "failed":
        return f"⚠️ 应用改动失败，未生成新版本：{result.get('error') or '校验未通过'}。", []
    if status == "stale":
        return f"这条提议基于旧剧本，未覆盖当前版本。{result.get('error') or '请基于最新版重新发起改编'}。", []
    if status == "not_found":
        return "运行记录不存在，可能已过期。", []
    return f"操作完成（状态：{status}）。", []


def _handle_resume(
    store: Store,
    llm: LLM,
    settings: Settings,
    *,
    run_id: str,
    action: str,
    patch_indexes: list[int] | None,
    feedback: str | None,
    patch: list[dict[str, Any]] | None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """确定性处理审阅动作（不经过 LLM），复用底层 resume_agent_run。"""
    from ..agent import runner as agent_svc

    run = store.get_agent_run(run_id)
    if run is None:
        return {"reply": "运行记录不存在，可能已过期。", "payloads": [], "result": {"status": "not_found"}}
    if run.status in ("applied", "rejected", "stale"):
        return {
            "reply": f"这条提议已处理过（状态：{run.status}），无需重复操作。",
            "payloads": [],
            "result": {"status": run.status},
        }
    result = agent_svc.resume_agent_run(
        store,
        llm,
        settings,
        run_id=run_id,
        action=action,
        patch_indexes=patch_indexes,
        patch=patch,
        feedback=feedback,
    )
    # 审阅动作沉淀为记忆：接受 → 项目决定；拒绝/重生成带反馈 → 对话反馈。
    if result.get("status") != "stale":
        memory.learn_from_decision(
            store,
            project_id=run.project_id,
            conversation_id=conversation_id,
            action=action,
            instruction=run.user_prompt,
            feedback=feedback,
            patch_count=len(run.patch) if action == "accept" else 0,
            source_ref={"agent_run_id": run.id, "action": action},
        )
    reply, payloads = _resume_reply(store, result)
    return {"reply": reply, "payloads": payloads, "result": result}


# ---------- 批准硬闸门（D-43）：确定性确认路径 ----------


def _handle_approval(
    store: Store,
    *,
    project_id: str | None,
    conversation_id: str | None,
    message: str,
    meta: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """提示词批准的确定性执行路径（不进 LLM），返回 {reply, payloads, user_note} 或 None。

    为什么模型不能直接批准：出片花钱，approve 若只是普通工具，模型可以同轮
    自批自出（小说原文进上下文还有注入面）。工具只能发起 PendingApproval；
    真正落 approved 只有两条路，都走这里：
      1. 用户点对话里的确认卡片（meta.intent=approve_prompts，浏览器发的）；
      2. 用户下一条消息被 detect_confirmation 判为确认（保守：短、肯定、非疑问）。
    消息来自 API 请求体——模型伪造不了，这就是「用户发起」的服务端证据。
    """
    from .approvals import apply_approval, detect_confirmation

    # 待确认请求登记时全局线程存的是空串（approve 工具读 collector），这里同口径；
    # 消息落库用 GLOBAL_THREAD 是另一套约定，两边不能混用否则查不到。
    conv = conversation_id or ""
    approval = None
    action = ""
    if meta and meta.get("intent") == "approve_prompts":
        approval = store.get_pending_approval(str(meta.get("approval_id") or ""))
        action = str(meta.get("action") or "confirm")
    elif project_id and detect_confirmation(message):
        approval = store.latest_pending_approval(project_id=project_id, conversation_id=conv)
        action = "confirm"
        if approval is None:
            return None  # 只是嘴上说批准但没有待确认请求：交回 LLM 正常对话
    else:
        return None
    if approval is None or approval.status != "pending":
        return {"reply": "这条批准请求不存在或已处理过，无需重复操作。",
                "payloads": [], "user_note": "处理批准请求"}

    if action == "cancel":
        store.resolve_pending_approval(approval.id, "cancelled")
        return {"reply": "已取消这次批准请求，提示词状态保持不变。",
                "payloads": [], "user_note": "取消批准请求"}

    result = apply_approval(store, approval.project_id, approval.version_id, approval.shot_ids)
    # 请求总是终结（要么批准落地、要么发现已无内容可批）；失败时置 cancelled，
    # 不留 pending 挡后面的新请求——旧卡片本来就代表旧方案。
    store.resolve_pending_approval(approval.id, "confirmed" if result["ok"] else "cancelled")
    if result["ok"]:
        # 例行批准是可由批准/版本表推导的操作状态，不再自动写长期记忆（降噪，D-118）。
        payloads = [{
            "type": "version_applied", "version_id": result["version_id"],
            "fallback": False, "validation_issues": [],
        }]
    else:
        payloads = []
    return {"reply": result["message"], "payloads": payloads, "user_note": "确认批准镜头提示词"}


def _handle_choice_confirm(
    store: Store, *, conversation_id: str | None, meta: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """分叉确认卡的确定性执行路径（D-76，对标即梦「每一步都选项确认」）。

    ask_user_choice 只发起 PendingChoice；用户在卡片上点选 + 确认走这里
    （meta.intent=confirm_options，浏览器发的，模型伪造不了）。选择结果两条去向：
      1. 拼成人话回复落对话——下一轮 Agent 读历史自然带上；
      2. 写进项目记忆（decision），跨会话不丢。
    模型不参与、零对话费用。返回 None = 本轮不是确认卡动作。
    """
    if not (meta and meta.get("intent") == "confirm_options"):
        return None
    choice = store.get_pending_choice(str(meta.get("choice_id") or ""))
    if choice is None:
        return {"reply": "这张确认卡不存在或已过期，无需重复提交。",
                "payloads": [], "user_note": "处理确认卡"}
    if choice.status == "expired":
        return {"reply": "这张确认卡已被更新的确认请求取代，请在最新那张卡上拍板。",
                "payloads": [], "user_note": "确认卡已过期"}
    if choice.status != "pending":
        return {"reply": "这张确认卡已经确认过了，无需重复提交。",
                "payloads": [], "user_note": "重复确认"}

    by_q: dict[str, list[str]] = {}
    for sel in meta.get("choices") or []:
        if isinstance(sel, dict) and sel.get("question"):
            by_q[str(sel["question"])] = [str(x) for x in (sel.get("option_ids") or [])]
    parts: list[str] = []
    missing: list[str] = []
    for q in choice.questions:
        valid = {o["id"]: o for o in (q.get("options") or [])}
        picked = [valid[i] for i in by_q.get(q.get("question") or "", []) if i in valid]
        if picked:
            parts.append(f"{q.get('question')} → {'、'.join(o['label'] for o in picked)}")
        elif not q.get("multi"):
            missing.append(q.get("question") or "")
    if missing:
        # fail-closed：单选题没选完不放行，卡片保持 pending 让用户补选
        return {"reply": f"还有没选完的题：{'、'.join(m for m in missing if m)}——请在卡片上补选后再点确认。",
                "payloads": [], "user_note": "确认卡未选完"}
    if not parts:
        store.resolve_pending_choice(choice.id, "cancelled")
        return {"reply": "没有勾选任何选项，已按取消处理。需要的话让我重新整理选项。",
                "payloads": [], "user_note": "确认卡空选取消"}

    store.resolve_pending_choice(choice.id, "confirmed", selected=by_q)
    note = str(meta.get("note") or "").strip()
    summary = f"【{choice.title or '确认方向'}】" + "；".join(parts)
    try:
        store.add_memory(
            kind="decision", scope="project", project_id=choice.project_id,
            content=f"确认卡拍板：{summary}" + (f"（补充：{note}）" if note else ""),
            source="auto", source_ref={"choice_id": choice.id},
        )
    except Exception as e:  # noqa: BLE001  记忆是副产品，不挡主流程
        log.warning("确认卡选择落记忆失败（不阻断）：%s", e)
    reply = (
        f"已确认：{summary}。"
        + (f"\n你的补充说明：{note}" if note else "")
        + "\n下一步按这个选择推进。"
    )
    return {"reply": reply, "payloads": [], "user_note": "在确认卡上拍板",
            "choice_confirmed": True}


def _run_deterministic_turn(
    store: Store, llm: LLM, settings: Settings, *,
    conversation_id: str | None, project_id: str | None,
    message: str, meta: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """一轮里不经过 LLM 的确定性动作：审阅 resume（卡片）+ 批准确认（卡片/文本）
    + 分叉确认卡（D-76）。

    三条服务入口（_run_turn / chat_stream）共用。返回 None = 本轮不是确定性动作，走 LLM。
    """
    thread = conversation_id or GLOBAL_THREAD
    choice_confirmed = False

    if meta and meta.get("intent") == "resume":
        handled = _handle_resume(
            store, llm, settings,
            run_id=str(meta.get("run_id") or ""),
            action=str(meta.get("action") or "accept"),
            patch_indexes=meta.get("patch_indexes"),
            feedback=meta.get("feedback"),
            patch=meta.get("patch"),
            conversation_id=conversation_id,
        )
        user_text = _humanized_user_message(meta, message)
        payloads = handled["payloads"]
        reply = handled["reply"]
    else:
        choice = _handle_choice_confirm(store, conversation_id=conversation_id, meta=meta)
        if choice is not None:
            user_text = message or choice["user_note"]
            payloads = choice["payloads"]
            reply = choice["reply"]
            choice_confirmed = bool(choice.get("choice_confirmed"))
        else:
            approval = _handle_approval(
                store, project_id=project_id, conversation_id=conversation_id,
                message=message, meta=meta,
            )
            if approval is None:
                return None
            user_text = message or approval["user_note"]
            payloads = approval["payloads"]
            reply = approval["reply"]

    store.save_chat_message(thread_id=thread, role="user", content=user_text, payload=[meta or {}])
    store.save_chat_message(thread_id=thread, role="assistant", content=reply, payload=payloads, events=[])
    result = {
        "reply": reply,
        "payloads": payloads,
        "events": [],
        "project_id": project_id,
        "thread_id": thread,
    }
    if choice_confirmed:
        result["choice_confirmed"] = True
    return result


def _run_turn(
    store: Store,
    llm: LLM,
    settings: Settings,
    *,
    conversation_id: str | None,
    project_id: str | None,
    message: str,
    meta: dict[str, Any] | None,
    runner: SubAgentRunner | None = None,
    images: list[str] | None = None,
    refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行一轮对话（非流式），返回 {reply, payloads, events, project_id, thread_id}。"""
    # 确定性动作（审阅 resume / 批准确认）不进 LLM。
    handled = _run_deterministic_turn(
        store, llm, settings,
        conversation_id=conversation_id, project_id=project_id,
        message=message, meta=meta,
    )
    if handled is not None:
        return handled

    image_refs = _resolve_image_refs(store, images)
    turn_images = [
        {**ref, "data_url": _image_data_url(store, ref["id"])}
        for ref in image_refs
    ]
    collector, loop, messages = _prepare_turn(
        store, llm, runner,
        conversation_id, project_id, message, meta, images=turn_images, refs=refs,
    )
    events: list[dict[str, Any]] = []
    final_text = ""
    started = time.monotonic()
    try:
        final_text, events = _execute_loop_turn(loop, messages)
        if _claims_unverified(final_text, events):
            # 编造拦截：模型没调工具就报告了「结果」。带着更正指令重跑一次，
            # 让请求真正落到工具上；重跑仍失败则如实把更正留给 finalize。
            log.warning("对话轮检测到未执行的动作报告，自动重跑一次")
            retry_messages = list(messages) + [user_message(_CORRECTION_PROMPT)]
            retry_text, retry_events = _execute_loop_turn(loop, retry_messages)
            if retry_text:
                final_text, events = retry_text, events + retry_events
    except Exception as e:  # noqa: BLE001
        log.warning("对话运行失败：%s", e)
        final_text = f"对话运行出错了：{e}"

    return _finalize_turn(store, collector, conversation_id, project_id, message, meta, final_text, events,
                          images=image_refs, turn_meta=_turn_meta(llm, started))


def chat_once(
    store: Store,
    llm: LLM,
    settings: Settings,
    *,
    conversation_id: str | None,
    project_id: str | None,
    message: str,
    meta: dict[str, Any] | None = None,
    runner: SubAgentRunner | None = None,
    images: list[str] | None = None,
    refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """非流式对话：执行一轮并返回完整结果。"""
    return _run_turn(
        store, llm, settings,
        conversation_id=conversation_id, project_id=project_id, message=message, meta=meta,
        runner=runner, images=images, refs=refs,
    )


def chat_stream(
    store: Store,
    llm: LLM,
    settings: Settings,
    *,
    conversation_id: str | None,
    project_id: str | None,
    message: str,
    meta: dict[str, Any] | None = None,
    runner: SubAgentRunner | None = None,
    images: list[str] | None = None,
    refs: list[dict[str, Any]] | None = None,
    interrupted: Any = None,
):
    """SSE 流式对话：逐条 yield {event, data} 事件。

    事件序列：tool_call / tool_result（工具轨迹）-> token（正文增量）
    -> done（完整结果）。确定性动作（审阅 / 批准）直接返回 done（无 LLM）。
    """
    handled = _run_deterministic_turn(
        store, llm, settings,
        conversation_id=conversation_id, project_id=project_id,
        message=message, meta=meta,
    )
    if handled is not None:
        yield {"event": "done", "data": handled}
        return

    image_refs = _resolve_image_refs(store, images)
    turn_images = [
        {**ref, "data_url": _image_data_url(store, ref["id"])}
        for ref in image_refs
    ]
    collector, loop, messages = _prepare_turn(
        store, llm, runner,
        conversation_id, project_id, message, meta, images=turn_images, refs=refs,
    )
    loop.interrupted = interrupted or (lambda: False)
    # 用户消息在流开始时就落库：生成中途断开（客户端切走/刷新）或出错时、
    # 至少保住用户说过的话——此前只在整轮结束时统一保存，一旦中断整段丢失。
    # 图片快照一并落库（历史回放与后续轮次的上下文重建都靠它）。
    thread = conversation_id or GLOBAL_THREAD
    store.save_chat_message(thread_id=thread, role="user", content=message, payload=[meta or {}], images=image_refs)
    events: list[dict[str, Any]] = []
    final_text = ""
    started = time.monotonic()
    was_interrupted = False

    def _pump(msgs: list[dict[str, Any]]):
        """跑一遍内核并实时 yield 事件；正文增量累积到 holder。"""
        nonlocal final_text, was_interrupted
        text_parts: list[str] = []
        last_complete = ""
        for ev in loop.stream(msgs):
            if ev.type == "_complete":
                last_complete = str(ev.data.get("text") or "")
                continue
            if ev.type == "_truncated":
                continue
            if ev.type == "_interrupted":
                was_interrupted = True
                continue
            if ev.type == "token":
                text_parts.append(str(ev.data.get("delta") or ""))
            elif ev.type in ("tool_call", "tool_result", "model_usage"):
                events.append({"type": ev.type, **ev.data})
            yield {"event": ev.type, "data": ev.data}
        final_text = "".join(text_parts) or last_complete

    try:
        for sse in _pump(messages):
            yield sse
        if not was_interrupted and _claims_unverified(final_text, events):
            # 编造拦截：流式路径同样自动重跑一次（done 事件会用重跑结果覆盖正文）。
            log.warning("对话流式轮检测到未执行的动作报告，自动重跑一次")
            for sse in _pump(list(messages) + [user_message(_CORRECTION_PROMPT)]):
                yield sse
    except GeneratorExit:
        # 客户端断开（切走会话/刷新页面）：把已生成的部分回复落库，避免全部丢失。
        if final_text:
            store.save_chat_message(
                thread_id=thread, role="assistant", content=final_text,
                payload=collector.get("payloads") or [], events=events,
            )
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("对话流式运行失败：%s", e)
        # 与非流式一致：错误文本落 assistant 消息（此前只发 error 事件直接 return，
        # 刷新页面后这轮对话在历史里凭空消失，用户只看到自己说的话）。
        err_text = f"对话运行出错了：{e}"
        if final_text:
            err_text = final_text + "\n\n" + err_text
        store.save_chat_message(
            thread_id=thread, role="assistant", content=err_text,
            payload=collector.get("payloads") or [], events=events,
        )
        yield {"event": "error", "data": {"message": str(e)}}
        return

    if was_interrupted:
        final_text = (final_text + "\n\n" if final_text else "") + "已按引导停止这一轮。"
    result = _finalize_turn(
        store, collector, conversation_id, project_id, message, meta, final_text, events,
        save_user=False, turn_meta=_turn_meta(llm, started), guard_claims=not was_interrupted,
    )
    result["interrupted"] = was_interrupted
    yield {"event": "done", "data": result}
