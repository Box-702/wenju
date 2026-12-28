# =====================================================================
# action_director.py —— 动作指导 Agent（动作编排 + 空间/朝向连续性）
#
# 并列于导演（director）、美术指导（art_director）、摄影指导（dp）的剧组
# 角色。职责：在摄影指导写视频提示词之前，只对动作场次生成「动作设计单」，
# 把动作过载的分镜收敛成一镜一个可拍的动作节拍，并锁死人物与场景的位置、
# 运动方向、面朝方向与兵器/道具状态，减少穿帮。
#
# 设计约束：
#   - 不改镜头数量/顺序/时长/机位类型，只改 action / spatial /
#     background_action / final_frame 四个已有字段（不新增 domain 字段）；
#   - 只在动作场次触发；非动作场次原样返回（零模型调用）；
#   - 无模型/模型失败时退化为确定性清理（人物编号规整等），不阻断流水线。
# =====================================================================

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from ..domain import Scene, SceneBreakdown, Script, Shot, StyleGuide
from ..llm import LLM
from ..skills import render_skill
from .base import CrewAgent, CrewTaskResult

log = logging.getLogger(__name__)

# 一次动作指导调用最多带几个动作场次（与导演/DP 的场景分批复用同口径）。
MAX_ACTION_SCENES_PER_CALL = 2

# 动作场次判定：显式打斗词，或 ≥3 个不同强动作动词（普通对话/举手/走路不触发）。
_FIGHT_TERM_RE = re.compile(
    r"打斗|战斗|厮杀|交手|交锋|开打|混战|追打|围攻|围剿|迎战|大战|血战|搏斗"
)
_ACTION_VERB_RE = re.compile(
    r"冲上|冲向|扑向|扑来|纵身|跃起|腾空|翻身|翻越|横扫|扫飞|扫向|"
    r"劈向|劈下|砍向|刺向|格挡|招架|踢翻|踢向|踹|侧踢|拳击|掌击|"
    r"砸向|撞向|撞开|击飞|击退|夺过|夺下|挥棒|挥枪|举枪|举起|"
    r"翻滚|倒翻|滚落|落地|断成|断裂|脱手|掀翻|掀开"
)

# 通用群体角色：多编号（天兵1号/天兵2号）可能用于区分多个同类个体，保留；
# 单个编号仍规整成不带号的名字。
_GENERIC_ROLES = (
    "天兵", "士兵", "侍卫", "侍从", "仙官", "天将", "守卫", "路人",
    "众人", "妖怪", "小妖", "敌兵", "官兵", "打手", "弟子", "随从",
)

# 环境锚里的静态陈设状态词 vs 正文里的破坏/翻倒状态词（用于消除“案已翻倒
# 但锚还写长案陈列玉盘”这种同镜两套场景状态）。
_STATIC_STATE_RE = re.compile(r"陈列|摆满|摆着|放着|整齐|完好")
_DESTRUCTIVE_VERBS = r"(?:翻倒|掀翻|打翻|踢翻|倒翻|倾倒|砸碎|打碎|碎裂|散落|滚落|倒伏|歪斜)"


def action_system(language: str = "zh") -> str:
    """动作指导系统提示词（内容在 app/skills/action-director/SKILL.md）。"""
    lang_note = (
        "所有 action/spatial/background_action/final_frame 用简体中文写（与视频提示词语言一致）"
        if str(language or "").lower().startswith("zh")
        else "Write all action/spatial/background_action/final_frame fields in English"
    )
    return render_skill("action-director", lang_note=lang_note)


def _character_names(script: Script) -> list[str]:
    return [str(c.name).strip() for c in getattr(script, "characters", []) if str(c.name).strip()]


def is_action_scene(breakdown: SceneBreakdown, scene: Scene | None = None) -> bool:
    """动作场次判定：显式打斗词，或镜头/动作节拍里命中 ≥3 个不同强动作动词。"""
    bits: list[str] = []
    for shot in breakdown.shots:
        bits.extend([
            str(shot.subject or ""), str(shot.action or ""),
            str(shot.spatial or ""), str(shot.final_frame or ""),
        ])
    if scene is not None:
        bits.extend([str(scene.purpose or ""), str(scene.conflict or "")])
        bits.extend(str(b.text or "") for b in scene.beats if b.type == "action")
    text = " ".join(bits)
    if _FIGHT_TERM_RE.search(text):
        return True
    return len(set(_ACTION_VERB_RE.findall(text))) >= 3


def strip_redundant_subject_numbers(text: str, names: list[str] | tuple[str, ...] | None = None) -> str:
    """清理冗余人物编号（孙悟空1号→孙悟空；单一天兵1号→天兵）。

    规则：
      - 非通用群体角色（孙悟空/玉帝/观音等具名角色）只要带「N号」就说明
        提示词把同一人拆成了编号个体，直接去掉编号后缀；
      - 通用群体（天兵/士兵等）只有出现 ≥2 个不同编号时才保留（天兵1号/
        天兵2号需要区分），只出现一个编号时同样去掉，避免模型以为要画多个。
    """
    if not text:
        return text
    tokens = {str(n).strip() for n in (names or []) if str(n).strip()} | set(_GENERIC_ROLES)
    if not tokens:
        return text
    pat = "|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True))
    # 先把「天兵1号、2号」展开成「天兵1号、天兵2号」；也修复历史已经
    # 被错误清成「天兵、2号」的残留，再统计每个 base 出现了几个编号。
    text = re.sub(
        rf"({pat})[、,，]\s*([0-9０-９]+)号",
        lambda m: f"{m.group(1)}{m.group(2)}号",
        text,
    )
    text = re.sub(
        rf"({pat})([0-9０-９]+)号((?:[、,，与和]\s*[0-9０-９]+号)+)",
        lambda m: m.group(1) + m.group(2) + "号" + re.sub(
            rf"([、,，与和]\s*)([0-9０-９]+号)",
            lambda mm: mm.group(1) + m.group(1) + mm.group(2),
            m.group(3),
        ),
        text,
    )
    rx = re.compile(rf"({pat})([0-9０-９]+)号")
    nums_by_base: dict[str, set[str]] = {}
    for m in rx.finditer(text):
        nums_by_base.setdefault(m.group(1), set()).add(m.group(2))
    if not nums_by_base:
        return text

    def _strip(match: re.Match[str]) -> str:
        base = match.group(1)
        nums = nums_by_base.get(base, set())
        if base in _GENERIC_ROLES and len(nums) >= 2:
            return match.group(0)
        return base

    return rx.sub(_strip, text)


def clean_breakdown_numbers(
    breakdowns: list[SceneBreakdown],
    script: Script | None = None,
    names: list[str] | tuple[str, ...] | None = None,
) -> int:
    """就地清理镜头方案里的冗余人物编号，返回被改写的字段数。"""
    known = list(names or []) + (_character_names(script) if script is not None else [])
    changed = 0
    for bd in breakdowns:
        for shot in bd.shots:
            for field in ("subject", "action", "spatial", "background_action", "final_frame"):
                raw = str(getattr(shot, field, "") or "")
                cleaned = strip_redundant_subject_numbers(raw, known)
                if cleaned != raw:
                    setattr(shot, field, cleaned)
                    changed += 1
    return changed


#: 视频模型最容易画成身体穿模/盔甲融化的“分离物理”短语：装配层直接替换成整体动作。
_RISKY_PHYSICS_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"甲胄沿坡滚落的连续磕碰"), "身体滚落的闷响"),
    (re.compile(r"甲胄沿坡滚落"), "身体滚落"),
    (re.compile(r"甲胄从身上脱落[，,]?\s*滚落山石"), "身体砸向山石"),
    (re.compile(r"甲胄滚落山石的金属碰撞声"), "身体撞地的闷响"),
    (re.compile(r"甲胄滚落山石的连续磕碰"), "身体倒地的闷响"),
    (re.compile(r"甲胄滚落山石"), "身体砸向山石"),
    (re.compile(r"甲胄滚落"), "身体倒地"),
    (re.compile(r"(?:甲胄|盔甲)[^，。；;]{0,8}(?:脱落|脱开|滚落)"), "身体倒地"),
    (re.compile(r"(?:甲胄|盔甲)从身上脱落"), "身体倒地"),
    (re.compile(r"(?:甲胄|盔甲)脱落"), "身体倒地"),
    (re.compile(r"(?:脱|滚)落的甲胄"), "倒地天兵"),
    (re.compile(r"(?:脱|滚)落的盔甲"), "倒地天兵"),
)


def sanitize_risky_physics(text: str) -> str:
    """把甲胄脱落/滚落等分离物理改写成整体身体动作（模型/手动都可能写回）。"""
    out = str(text or "")
    if not out:
        return out
    for pattern, repl in _RISKY_PHYSICS_REPLACEMENTS:
        out = pattern.sub(repl, out)
    return out


def strip_conflicting_anchor_clauses(env: str, body: str) -> str:
    """去掉环境锚里与正文当前状态矛盾的静态陈设子句。

    2026-12-27 实测：`@蟠桃会` 锚写「长案陈列玉盘与烛台」，同镜正文却写
    「长案翻倒在前景」——模型同时收到两套桌子状态，容易让陈设闪烁/凭空复原。
    只在正文明确写了某物体被翻倒/砸碎/散落时，移除锚里含该物体且含静态陈设
    词的子句；未冲突时原样返回，避免无谓改写。
    """
    env_text = str(env or "")
    body_text = str(body or "")
    if not env_text or not body_text:
        return env_text
    clauses = [c for c in re.split(r"([，,；;。])", env_text) if c]
    kept: list[str] = []
    dropped = False
    for i, part in enumerate(clauses):
        if i % 2 == 0 and _STATIC_STATE_RE.search(part):
            # 从句子里静态状态词前的名词找候选物（长案陈列… → 长案），
            # 只有正文明确写了该物体被翻倒/砸碎/散落时才删这一子句。
            conflicted = False
            for cand in re.findall(
                r"([\u4e00-\u9fff]{1,4}?)(?:陈列|摆满|摆着|放着|整齐|完好)", part
            ):
                cand = re.sub(r"^[把将被将的]+", "", cand).strip()
                if len(cand) < 2:
                    continue
                hit = re.search(
                    rf"{re.escape(cand)}.{{0,6}}{_DESTRUCTIVE_VERBS}"
                    rf"|{_DESTRUCTIVE_VERBS}.{{0,3}}{re.escape(cand)}",
                    body_text,
                )
                if hit:
                    conflicted = True
                    break
            if conflicted:
                dropped = True
                continue
        kept.append(part)
    if not dropped:
        return env_text
    out = "".join(kept).strip("，,；;")
    if not out:
        return env_text
    return out if out.endswith(("。", "！", "？")) else out + "。"


def _normalize_raw_shots(raw: Any) -> list[dict[str, Any]]:
    """把模型返回的 scenes/shots 统一摊平成 shot 字典列表。"""
    scenes = raw.get("scenes") if isinstance(raw, dict) else raw
    if isinstance(scenes, dict):
        scenes = [scenes]
    out: list[dict[str, Any]] = []
    if not isinstance(scenes, list):
        return out
    for scene in scenes:
        if not isinstance(scene, dict):
            continue
        shots = scene.get("shots")
        if isinstance(shots, list):
            for sh in shots:
                if isinstance(sh, dict) and sh.get("id"):
                    out.append(sh)
    return out


_OVERLOAD_VERB_RE = re.compile(
    r"冲上|冲向|扑向|扑来|纵身|跃起|腾空|翻身|翻越|横扫|扫飞|扫向|"
    r"劈向|劈下|砍向|刺向|格挡|招架|踢翻|踢向|踹|侧踢|拳击|掌击|"
    r"砸向|撞向|撞开|击飞|击退|击断|断成|断裂|夺过|夺下|挥棒|挥枪|"
    r"举枪|举起|翻滚|倒翻|滚落|落地|脱手|掀翻|掀开|包抄|点地|撑地|倒地"
)
_HIGH_PLACE_RE = re.compile(r"顶端|最高处|离地约?[三四五六七八九]米")


def _collect_action_defects(
    breakdowns: list[SceneBreakdown],
) -> list[dict[str, Any]]:
    """找出动作指导初稿里仍过载/缺跨镜承接/含高危物理的镜头（供一次定向修复）。"""
    defects: list[dict[str, Any]] = []
    for bd in breakdowns:
        prev: Shot | None = None
        for shot in sorted(bd.shots, key=lambda s: s.order):
            reasons: list[str] = []
            action = str(shot.action or "")
            spatial = str(shot.spatial or "")
            action_hits = _OVERLOAD_VERB_RE.findall(action)
            spatial_hits = _OVERLOAD_VERB_RE.findall(spatial)
            # action 允许“一个主招式 + 一个结果”（约 2–4 个动词，例如跃起/横扫/
            # 击退/倒翻）；5 个以上才是多招式叠加。spatial 只该写起止位置与一条
            # 移动路径，动词过多说明把打斗链复述进来了。
            if len(action_hits) >= 4 or len(action) > 45:
                reasons.append(
                    f"action 动作过载（{len(action_hits)} 个强动作词）：只保留一个主招式 + "
                    "一个结果（≤45字），敌方起手放到 spatial 起始状态"
                )
            impact_in_spatial = re.search(
                r"击中|断成|断裂|滚落|倒翻|踢翻|击退|击飞|倒出|撞飞|脱手|砸向", spatial
            )
            if impact_in_spatial or len(spatial_hits) >= 4 or len(spatial) > 140:
                reasons.append(
                    f"spatial 复述动作链/结果（命中「{impact_in_spatial.group(0) if impact_in_spatial else len(spatial_hits)}」）："
                    "spatial 只写起始位置/面朝方向/相对距离/结束位置，攻击与结果只写进 action"
                )
            physics = f"{action} {shot.spatial or ''} {shot.background_action or ''} {shot.final_frame or ''}"
            if re.search(r"甲胄.{0,8}(?:脱落|脱开|滚落)|(?:脱|滚)落的?甲胄", physics):
                reasons.append("出现甲胄脱落/滚落等分离物理：改成天兵整体倒地或后退")
            if prev is not None:
                prev_end = str(prev.final_frame or "")
                start_txt = f"{action} {spatial}"
                if (
                    re.search(r"落地|坡下|地面", prev_end)
                    and _HIGH_PLACE_RE.search(str(shot.spatial or ""))
                    and not re.search(r"跃上|跳上|攀上|纵身|从山石|已站|站起|登上", start_txt)
                ):
                    reasons.append(
                        f"位置不承接：上一镜 {prev.id} 结束在「{prev_end[:18]}」，"
                        "本镜直接到高处/山石顶端，没有写出移动/跃上过程"
                    )
            if reasons:
                defects.append({"bd": bd, "shot": shot, "prev": prev, "reasons": reasons})
            prev = shot
    return defects


class ActionDirectorAgent(CrewAgent):
    """动作指导 Agent：动作场次的动作/调度改写（单次结构化调用/批）。"""

    name = "action_director"
    label = "动作指导"
    emoji = "🥋"

    def run(
        self,
        script: Script,
        *,
        breakdowns: list[SceneBreakdown],
        style_guide: StyleGuide | None = None,
        language: str = "zh",
        on_progress: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> CrewTaskResult:
        original = [bd.model_copy(deep=True) for bd in breakdowns]
        updated = [bd.model_copy(deep=True) for bd in breakdowns]
        names = _character_names(script)
        clean_breakdown_numbers(updated, names=names)

        scene_map = {sc.id: sc for sc in script.scenes}
        targets = [
            bd for bd in updated
            if is_action_scene(bd, scene_map.get(bd.scene_id))
        ]
        metadata: dict[str, Any] = {
            "action_scenes": len(targets),
            "llm_called": False,
            "rewritten_shots": 0,
            "changed": False,
        }
        if not targets:
            changed = _count_changed(original, updated)
            metadata["changed"] = changed > 0
            summary = "没有动作场次，跳过动作指导" + (f"（编号清理 {changed} 处）" if changed else "")
            return CrewTaskResult(data=updated, summary=summary, metadata=metadata)

        def report(msg: str) -> None:
            if on_progress:
                try:
                    on_progress(msg)
                except Exception:  # noqa: BLE001
                    log.debug("动作指导进度上报失败", exc_info=True)

        rewritten = 0
        repaired = 0
        errors: list[str] = []
        llm_available = bool(getattr(self.llm, "available", False))
        if not llm_available:
            log.info("动作指导：未配置对话模型，退化为确定性清理")
        else:
            for start in range(0, len(targets), MAX_ACTION_SCENES_PER_CALL):
                chunk = targets[start:start + MAX_ACTION_SCENES_PER_CALL]
                report(f"编排动作与空间调度（{start + 1}–{start + len(chunk)}/{len(targets)} 场）")
                try:
                    raw = self._invoke_json(
                        action_system(language),
                        self._build_prompt(script, chunk, style_guide=style_guide),
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("动作指导模型调用失败（保留原方案并清理编号）：%s", e)
                    errors.append(str(e))
                    continue
                metadata["llm_called"] = True
                rewritten += self._merge(raw, chunk)
                # 模型可能又写回编号，合并后再清一次
                clean_breakdown_numbers(chunk, names=names)

            # 有界一次定向修复：初稿仍动作过载 / 位置不承接 / 含甲胄分离
            # 等硬伤时，只把这些镜头回炉一次（不无限循环）。
            defects = _collect_action_defects(targets)
            if defects:
                report(f"收敛过载动作与位置承接（{len(defects)} 个镜头）")
                try:
                    raw_fix = self._invoke_json(
                        action_system(language),
                        self._build_repair_prompt(script, defects),
                    )
                    metadata["repair_called"] = True
                    repaired = self._merge(raw_fix, targets)
                    clean_breakdown_numbers(targets, names=names)
                except Exception as e:  # noqa: BLE001
                    log.warning("动作指导定向修复失败（保留初稿）：%s", e)
                    errors.append(f"repair: {e}")

        clean_breakdown_numbers(updated, names=names)
        for bd in updated:
            for shot in bd.shots:
                for field in ("action", "spatial", "background_action", "final_frame"):
                    raw = str(getattr(shot, field, "") or "")
                    cleaned = sanitize_risky_physics(raw)
                    if cleaned != raw:
                        setattr(shot, field, cleaned)
        changed = _count_changed(original, updated)
        metadata["changed"] = changed > 0
        metadata["rewritten_shots"] = rewritten
        metadata["repaired_shots"] = repaired
        if errors:
            metadata["errors"] = errors
        prefix = "（无模型回退）" if not llm_available else ""
        summary = (
            f"{prefix}动作指导：{len(targets)} 个动作场次，改写 {rewritten} 个镜头"
            + (f"，定向修复 {repaired} 个过载/承接镜头" if llm_available and repaired else "")
            + (f"；{len(errors)} 批调用失败已保留原方案" if errors else "")
        )
        return CrewTaskResult(data=updated, summary=summary, metadata=metadata)

    def _build_prompt(
        self,
        script: Script,
        targets: list[SceneBreakdown],
        *,
        style_guide: StyleGuide | None = None,
    ) -> str:
        char_map = {c.id: c.name for c in script.characters}
        loc_map = {loc.id: loc.name for loc in script.locations}
        scene_map = {sc.id: sc for sc in script.scenes}
        parts = [f"剧本：《{script.title}》", f"梗概：{script.logline}", ""]
        parts.append(
            "任务：只改写下面这些动作场次的镜头字段（action/spatial/background_action/final_frame），"
            "让动作一镜一拍、位置/朝向/兵器状态能跨镜接上。不要改镜头 id、顺序、时长、机位。"
        )
        parts.append("")
        for bd in targets:
            sc = scene_map.get(bd.scene_id)
            parts.append(f"===== 动作场次 {bd.scene_id} =====")
            if sc is not None:
                parts.append(f"标题：{sc.title}")
                parts.append(f"地点：{loc_map.get(sc.location_id, sc.location_id)}")
                parts.append(f"戏剧目标：{sc.purpose}")
                parts.append(f"冲突：{sc.conflict}")
                names = "、".join(char_map.get(cid, cid) for cid in sc.characters)
                parts.append(f"在场人物：{names}")
                beat_lines = []
                for b in sc.beats[:20]:
                    if b.type == "dialogue":
                        beat_lines.append(f"  [对白] {char_map.get(b.speaker or '', b.speaker or '?')}：{b.line}")
                    elif b.type == "action":
                        beat_lines.append(f"  [动作] {b.text}")
                if beat_lines:
                    parts.append("本场节拍：")
                    parts.extend(beat_lines)
            if style_guide is not None and style_guide.spatial_anchors:
                anchors = {
                    k: v for k, v in style_guide.spatial_anchors.items()
                    if str(k).startswith(f"{bd.scene_id}::") and str(v).strip()
                }
                if anchors:
                    parts.append("已有空间锚（白模施工单，位置关系优先对齐）：")
                    for key, val in list(anchors.items())[:6]:
                        parts.append(f"  {key}：{val}")
            parts.append("当前镜头方案（按 order）：")
            for shot in sorted(bd.shots, key=lambda s: s.order):
                cam = shot.camera
                cam_txt = f"{cam.type}" + (f"/{cam.direction}" if cam.direction else "") + f"/{cam.speed}"
                parts.append(
                    f"  - id={shot.id} | order={shot.order} | 时长={shot.duration_sec:.1f}s | "
                    f"景别={shot.shot_type} | 机位={cam_txt}"
                )
                parts.append(f"      主体：{shot.subject}")
                parts.append(f"      动作：{shot.action}")
                parts.append(f"      空间关系：{shot.spatial}")
                if shot.background_action:
                    parts.append(f"      背景人物：{shot.background_action}")
                if shot.final_frame:
                    parts.append(f"      最终画面：{shot.final_frame}")
            parts.append("")
        parts.append(
            "请按 action-director 技能输出 JSON：{scenes:[{scene_id, blocking_axis, shots:[{id, action, "
            "spatial, background_action, final_frame}]}]}；只返回这些镜头，不要额外解释。"
        )
        return "\n".join(parts)

    def _build_repair_prompt(
        self, script: Script, defects: list[dict[str, Any]]
    ) -> str:
        parts = [
            "以下动作镜头初稿仍有动作过载 / 位置不承接 / 甲胄分离问题。只改写这些镜头，其余镜头不要返回。",
            "硬要求：每个 action 只允许一个主招式 + 一个结果（≤45 字，例如「悟空跃起横扫金箍棒，前排天兵被击退倒地」，"
            "不要再写枪戟断裂、多人倒翻）；spatial 只写起始位置/面朝方向/相对距离/结束位置（最多一条移动路径），"
            "不得写击中、断裂、滚落、踢翻、倒出等攻击结果；上一镜结束在低处时，本镜必须在 action 或 spatial 写清跃上/登上/"
            "走近的移动过程；禁止甲胄脱落/滚落等分离描述。",
            "返回 JSON：{\"scenes\":[{\"scene_id\":\"scene_xxx\",\"blocking_axis\":\"...\","
            "\"shots\":[{\"id\":\"shot_xxx\",\"action\":\"...\",\"spatial\":\"...\","
            "\"background_action\":\"...\",\"final_frame\":\"...\"}]}]}；不要解释。",
            "",
        ]
        for i, item in enumerate(defects, start=1):
            bd = item["bd"]
            shot: Shot = item["shot"]
            prev: Shot | None = item["prev"]
            parts.append(f"### {i}. {bd.scene_id} / {shot.id}（order {shot.order}）")
            if prev is not None:
                parts.append(f"上一镜 {prev.id} 结束画面：{prev.final_frame}")
            parts.append(f"当前 action：{shot.action}")
            parts.append(f"当前 spatial：{shot.spatial}")
            parts.append(f"当前 background_action：{shot.background_action}")
            parts.append(f"当前 final_frame：{shot.final_frame}")
            parts.append("问题：" + "；".join(item["reasons"]))
            parts.append("")
        return "\n".join(parts)

    def _merge(self, raw: Any, chunk: list[SceneBreakdown]) -> int:
        """把模型返回的字段合并到 chunk 的 Shot 上，返回实际改写镜头数。"""
        by_id: dict[str, Shot] = {}
        for bd in chunk:
            for shot in bd.shots:
                by_id[shot.id] = shot
        rewritten = 0
        for item in _normalize_raw_shots(raw):
            sid = str(item.get("id") or "").strip()
            shot = by_id.get(sid)
            if shot is None:
                continue
            touched = False
            for field in ("action", "spatial", "background_action", "final_frame"):
                if field not in item:
                    continue
                value = str(item.get(field) or "").strip()
                if field == "background_action":
                    # 允许清空背景人物（简化画面）；其余字段不接受空值覆盖。
                    if getattr(shot, field, "") != value:
                        setattr(shot, field, value)
                        touched = True
                    continue
                if not value:
                    continue
                if len(value) > 320:
                    value = value[:320].rstrip("，,；; ")
                if getattr(shot, field, "") != value:
                    setattr(shot, field, value)
                    touched = True
            if touched:
                rewritten += 1
        return rewritten


def _count_changed(original: list[SceneBreakdown], updated: list[SceneBreakdown]) -> int:
    """统计四个可改写字段的实际变化数（用于 changed 标记 / 持久化判断）。"""
    changed = 0
    orig_by_id = {
        shot.id: shot
        for bd in original for shot in bd.shots
    }
    for bd in updated:
        for shot in bd.shots:
            old = orig_by_id.get(shot.id)
            if old is None:
                continue
            for field in ("action", "spatial", "background_action", "final_frame"):
                if str(getattr(old, field, "") or "") != str(getattr(shot, field, "") or ""):
                    changed += 1
    return changed


def run_action_director(
    llm: LLM,
    script: Script,
    *,
    breakdowns: list[SceneBreakdown],
    style_guide: StyleGuide | None = None,
    language: str = "zh",
    on_progress: Callable[[str], None] | None = None,
) -> CrewTaskResult:
    """动作指导入口：只处理动作场次；异常时退化为确定性编号清理，不阻断出提示词。"""
    agent = ActionDirectorAgent(llm)
    try:
        return agent.run(
            script, breakdowns=breakdowns, style_guide=style_guide,
            language=language, on_progress=on_progress,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("动作指导失败（降级为编号清理）：%s", e)
        cleaned = [bd.model_copy(deep=True) for bd in breakdowns]
        changed = clean_breakdown_numbers(cleaned, script)
        return CrewTaskResult(
            data=cleaned,
            summary=f"动作指导失败，已降级为编号清理（{changed} 处）：{e}",
            metadata={"action_scenes": 0, "llm_called": False, "changed": changed > 0, "errors": [str(e)]},
        )
