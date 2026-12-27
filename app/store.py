# =====================================================================
# store.py —— 业务数据持久化（SQLAlchemy + Postgres，可回退 SQLite）
#
# 保存三类对象：
#   Project       作品（标题、类型、语言、原始文本、指向当前版本）
#   ScriptVersion 剧本快照（内容为 JSON，支持父子版本链）
#   AgentRun      Agent 运行记录（计划、patch、状态、审阅决定）
#
# 这个「应用层存储」与 LangGraph 的 checkpointer 是两层不同的东西：
#   - 本文件：保存「业务数据」——项目 / 版本 / Agent 运行记录本身（默认 Postgres）；
#   - checkpointer：保存「图执行到哪一步」的状态，用于中断后恢复（见 graph.py）。
# 两者配合才能实现「页面刷新后审阅建议还在、接受后生成新版本」。
#
# 驱动选择：通过 DATABASE_URL 前缀自动判断。
#   - postgresql+psycopg://...  -> Postgres（生产 / Docker 默认）
#   - sqlite:///...             -> SQLite（本地开发 / 自动测试，无需外部服务）
# 这保证了在没起 Postgres 的机器上也能单测核心逻辑。
# =====================================================================

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, UTC
from pathlib import Path
from typing import Any

from sqlalchemy import ForeignKey, Index, LargeBinary, create_engine, desc
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .domain import Script

log = logging.getLogger(__name__)

#: Postgres 连接超时（秒）。libpq 默认「一直等」，数据库没起来时请求会永久挂住，
#: 所以必须给一个上限：宁可 5 秒后报错，也不要让界面无限转圈。
_DB_CONNECT_TIMEOUT_SEC: int = int(os.getenv("DB_CONNECT_TIMEOUT", "5"))


def gen_id(prefix: str) -> str:
    """生成带前缀的短 id（如 ``run_xxx``）。"""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _json_load(raw: str | None, default: Any = None) -> Any:
    """安全解析 JSON 字符串, 失败返回 default。"""
    if not raw:
        return default if default is not None else []
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else []


def _now() -> datetime:
    return datetime.now(UTC)


def _utcnow_naive() -> datetime:
    """不带时区的 UTC 时刻——用于和时间列做减法。

    `created_at` 存的是 UTC 字段值，但 SQLAlchemy 的 DateTime（无 timezone）
    读回来是 **naive** datetime；直接拿 aware 的 `_now()` 去减会 TypeError。
    比较/算年龄一律用这个。
    """
    return datetime.now(UTC).replace(tzinfo=None)


def _as_datetime(value: Any) -> datetime | None:
    """把 datetime 或 ISO 字符串统一成 datetime；解析不了返回 None。

    SubAgentTask.to_dict() 输出的是 ISO 字符串，落库时要还原成 datetime
    才能写进 DateTime 列（否则会被静默丢弃）。
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _ensure_sqlite_dir(database_url: str) -> None:
    """SQLite 文件库需要父目录存在，否则建表会失败。"""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        return
    path_text = database_url[len(prefix) :]
    if not path_text or path_text == ":memory:":
        return
    Path(path_text).parent.mkdir(parents=True, exist_ok=True)


def connect_args_for(database_url: str) -> dict[str, Any]:
    """按驱动给出 create_engine 的 connect_args。

    - SQLite：关掉单线程检查（FastAPI 线程池会跨线程用同一连接）；
    - Postgres：给 connect_timeout。libpq 默认「一直等」，数据库没起来时
      每个请求都会永久挂住——前端只能看到转圈，连报错都拿不到。
    """
    if database_url.startswith("sqlite"):
        return {"check_same_thread": False}
    if database_url.startswith(("postgresql", "postgres")):
        return {"connect_timeout": _DB_CONNECT_TIMEOUT_SEC}
    return {}


class Base(DeclarativeBase):
    """ORM 基类。"""


class Project(Base):
    """作品。"""

    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(primary_key=True)
    title: Mapped[str]
    adaptation_type: Mapped[str] = mapped_column(default="short_drama")
    language: Mapped[str] = mapped_column(default="zh-CN")
    raw_text: Mapped[str] = mapped_column(default="")
    notes: Mapped[str] = mapped_column(default="")  # 编剧圣经 / 设定备忘（自由文本）
    status: Mapped[str] = mapped_column(default="ready")
    current_version_id: Mapped[str | None] = mapped_column(default=None)
    # ---- v3.0 视频制作 ----
    current_video_version_id: Mapped[str | None] = mapped_column(default=None)
    video_style_json: Mapped[str] = mapped_column(default="{}")
    # ---- 长篇改编 ----
    # 章节地图：{"chapters":[{index,title,summary,characters,chars}],"total_chars","pseudo"}
    novel_map_json: Mapped[str] = mapped_column(default="{}")
    # 连载进度锚：已改编到的章号（0 = 还没按章选段生成过）
    adapted_until: Mapped[int] = mapped_column(default=0)
    # ---- 故事规划（D-71 扩写流）----
    # 理解卡 + 分集提案：{"understanding":{...},"episodes":[...],"status":"proposed|confirmed"}
    story_plan_json: Mapped[str] = mapped_column(default="{}")
    # 当前推进到第几集（1 起）：Agent/批次/合成只处理这一集，用户确认后才前进。
    active_episode: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)

    versions: Mapped[list[ScriptVersion]] = relationship(back_populates="project")
    agent_runs: Mapped[list[AgentRun]] = relationship(back_populates="project")
    conversations: Mapped[list[Conversation]] = relationship(back_populates="project")
    video_versions: Mapped[list[VideoVersion]] = relationship(back_populates="project")
    video_jobs: Mapped[list[VideoJob]] = relationship(back_populates="project")

    @property
    def novel_map(self) -> dict[str, Any]:
        return _json_load(self.novel_map_json, {})

    @property
    def story_plan(self) -> dict[str, Any]:
        return _json_load(self.story_plan_json, {})


class ScriptVersion(Base):
    """剧本快照。内容以 JSON 存储，可追溯版本链。"""

    __tablename__ = "script_versions"

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    parent_version_id: Mapped[str | None] = mapped_column(default=None)
    source_type: Mapped[str] = mapped_column(default="generation")  # generation|agent_adaptation|import|manual_edit
    label: Mapped[str | None] = mapped_column(default=None)
    notes: Mapped[str | None] = mapped_column(default=None)
    milestone: Mapped[str | None] = mapped_column(default=None)  # draft|candidate|final
    content_json: Mapped[str] = mapped_column(default="{}")
    # ---- v3.0 场景拆解 ----
    breakdown_json: Mapped[str] = mapped_column(default="{}")
    created_at: Mapped[datetime] = mapped_column(default=_now)

    project: Mapped[Project] = relationship(back_populates="versions")

    @property
    def content(self) -> dict[str, Any]:
        """解析后的剧本字典。"""
        return json.loads(self.content_json or "{}")

    @property
    def script(self) -> Script:
        """通过领域模型访问剧本。"""
        return Script.model_validate(self.content)


class AgentRun(Base):
    """一次 Agent 改编运行记录。"""

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    base_version_id: Mapped[str]
    result_version_id: Mapped[str | None] = mapped_column(default=None)
    user_prompt: Mapped[str] = mapped_column(default="")
    scene_ids_json: Mapped[str] = mapped_column(default="[]")
    plan_json: Mapped[str] = mapped_column(default="[]")
    patch_json: Mapped[str] = mapped_column(default="[]")
    steps_json: Mapped[str] = mapped_column(default="[]")
    status: Mapped[str] = mapped_column(default="pending")  # pending|reviewing|accepted|rejected|applied
    decision_json: Mapped[str] = mapped_column(default="null")
    model: Mapped[str | None] = mapped_column(default=None)
    error_message: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)

    project: Mapped[Project] = relationship(back_populates="agent_runs")

    # ---- 便捷存取序列化字段 ----
    @property
    def scene_ids(self) -> list[str]:
        return _json_load(self.scene_ids_json, [])

    @property
    def plan(self) -> list[str]:
        return _json_load(self.plan_json, [])

    @property
    def patch(self) -> list[dict[str, Any]]:
        return _json_load(self.patch_json, [])

    @property
    def steps(self) -> list[str]:
        return _json_load(self.steps_json, [])

    @property
    def decision(self) -> dict[str, Any] | None:
        return _json_load(self.decision_json, None)


class Conversation(Base):
    """对话（会话线程）。

    可以属于某个项目，也可以是全局独立对话（project_id 为 null）。
    每个对话独立保存消息历史。
    """

    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), index=True, default=None)
    title: Mapped[str] = mapped_column(default="新对话")
    # 滚动摘要（JSON）：{"summary": 文本, "covered_count": 已压缩进摘要的消息条数}。
    # 长对话只把摘要 + 最近消息喂给模型，避免掐头丢事实。
    summary_json: Mapped[str] = mapped_column(default="{}")
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)
    project: Mapped[Project | None] = relationship(back_populates="conversations")

    @property
    def summary(self) -> dict[str, Any]:
        return _json_load(self.summary_json, {})


class MediaAsset(Base):
    """项目媒体素材（参考视频等）。

    source=upload / finalize：文件本体存数据库（content bytea），url 为本服务回放
    地址，本地不落盘；历史记录可能仍带 file_path（相对 workspace_root 的磁盘文件，
    回放端点向下兼容）。

    素材只有「上传」一条入库通道：公网直链那条路已拆掉（见 D-37）。
    """

    __tablename__ = "media_assets"

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(default="video")          # video | image | audio
    name: Mapped[str] = mapped_column(default="")
    source: Mapped[str] = mapped_column(default="upload")        # upload | finalize
    url: Mapped[str] = mapped_column(default="")
    file_path: Mapped[str | None] = mapped_column(default=None)  # 兼容历史：相对 workspace_root
    content: Mapped[bytes | None] = mapped_column(LargeBinary, default=None)  # 文件本体（DB 存储）
    # 入库时量出来的媒体属性：选参考素材时要当场告诉用户「这段 21 秒，用不了」。
    duration_sec: Mapped[float | None] = mapped_column(default=None)
    width: Mapped[int | None] = mapped_column(default=None)
    height: Mapped[int | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class ChatMessage(Base):
    """对话式 Agent 的消息记录。

    ``thread_id`` 是这条消息所属会话的 id（等于 Conversation.id），
    一个项目下的多个对话彼此隔离；还没有项目的全局对话用 ``global``。
    ``payload`` / ``events`` 保存该条助手消息附带的结构化数据
    （审阅卡片、工具轨迹等），供前端渲染。
    """

    __tablename__ = "chat_messages"
    __table_args__ = (Index("ix_chat_messages_thread_created", "thread_id", "created_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    thread_id: Mapped[str] = mapped_column(index=True)
    role: Mapped[str] = mapped_column(default="user")  # user | assistant
    content: Mapped[str] = mapped_column(default="")
    payload_json: Mapped[str] = mapped_column(default="[]")
    events_json: Mapped[str] = mapped_column(default="[]")
    # 本条消息附带的图片（[{id,url,mime,name}]）——历史回放与 LLM 上下文都靠它重建。
    images_json: Mapped[str] = mapped_column(default="[]")
    created_at: Mapped[datetime] = mapped_column(default=_now)

    @property
    def payload(self) -> list[dict[str, Any]]:
        return _json_load(self.payload_json, [])

    @property
    def events(self) -> list[dict[str, Any]]:
        return _json_load(self.events_json, [])

    @property
    def images(self) -> list[dict[str, Any]]:
        return _json_load(self.images_json, [])


class ChatImage(Base):
    """对话中上传的图片（字节入库，本地不落盘）。

    与消息解耦存表：前端先传图拿 id，发消息时带上 id 列表；消息落库时把
    {id,url} 快照写进 ChatMessage.images_json。这样多轮对话重建上下文时
    能随时取回原图字节（转 base64 data URL 喂给多模态模型），图片不会
    「聊两句就忘」。
    """

    __tablename__ = "chat_images"

    id: Mapped[str] = mapped_column(primary_key=True)
    thread_id: Mapped[str] = mapped_column(index=True, default="")
    mime: Mapped[str] = mapped_column(default="image/png")
    name: Mapped[str] = mapped_column(default="")
    content: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class PendingApproval(Base):
    """待用户确认的提示词批准请求（D-43 服务端硬闸门）。

    为什么需要这张表：`approve_video_prompts` 原本是普通工具——模型可以
    同一轮先批准再出片，「不替用户做最终决定」只是提示词级约束，服务端
    无法区分「用户说批准」和「模型自批」。现在工具只能**发起请求**（落这里），
    真正写 approved 状态只有两条确定性路径：

      1. 用户点对话里的确认卡片（meta.intent=approve_prompts，来自浏览器）；
      2. 用户下一条消息被确定性确认检测命中（消息来自 API 请求体，模型伪造不了）。

    生命周期：pending → confirmed / cancelled / expired（新请求替换旧请求；
    镜头方案在确认前又出了新版本，旧请求作废）。
    """

    __tablename__ = "pending_approvals"

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(index=True)
    conversation_id: Mapped[str] = mapped_column(default="")
    version_id: Mapped[str] = mapped_column(default="")
    shot_ids_json: Mapped[str] = mapped_column(default="[]")  # [] = 当时全部待批
    note: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="pending")  # pending|confirmed|cancelled|expired
    created_at: Mapped[datetime] = mapped_column(default=_now)
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)

    @property
    def shot_ids(self) -> list[str]:
        return _json_load(self.shot_ids_json, [])


class PendingChoice(Base):
    """待用户拍板的流程分叉确认卡（D-76，对标即梦「每一步都选项确认」）。

    ask_user_choice 工具只**发起**分叉请求（落这里），真正的选择只有一条
    确定性路径：用户在对话卡片上点选 + 确认（meta.intent=confirm_options，
    来自浏览器，模型伪造不了）。模型不能自己替用户选——这是 D-43「模型只
    发起、用户决定」在流程分叉上的推广。

    questions_json 结构：[{"question": str, "multi": bool,
                           "options": [{"id": str, "label": str, "desc": str}]}]
    生命周期与 PendingApproval 相同：pending → confirmed / cancelled / expired
    （同一会话出新卡自动作废旧卡）。
    """

    __tablename__ = "pending_choices"

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(index=True)
    conversation_id: Mapped[str] = mapped_column(default="")
    title: Mapped[str] = mapped_column(default="")
    questions_json: Mapped[str] = mapped_column(default="[]")
    status: Mapped[str] = mapped_column(default="pending")  # pending|confirmed|cancelled|expired
    created_at: Mapped[datetime] = mapped_column(default=_now)
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)

    @property
    def questions(self) -> list[dict]:
        return _json_load(self.questions_json, [])


class Memory(Base):
    """用户级三层记忆（替代 RAG 的结构化记忆）。

    kind 决定活多久：preference（长期偏好）> decision（项目内决定）> feedback（对话内反馈）；
    scope 决定谁能看到：global > project > conversation。注入系统提示时按
    全局 → 项目 → 对话的顺序合并，具体决定天然覆盖一般偏好。
    """

    __tablename__ = "memories"

    id: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(default="preference")  # preference | decision | feedback
    scope: Mapped[str] = mapped_column(default="global")  # global | project | conversation
    project_id: Mapped[str | None] = mapped_column(index=True, default=None)
    conversation_id: Mapped[str | None] = mapped_column(index=True, default=None)
    content: Mapped[str] = mapped_column(default="")
    source: Mapped[str] = mapped_column(default="user")  # user | auto（审阅/确认卡决定；例行批准不落记忆）
    # 来源引用（JSON）：agent_run_id / choice_id 等，供审计与后续整理回溯原始动作。
    source_ref_json: Mapped[str] = mapped_column(default="{}")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)

    @property
    def source_ref(self) -> dict[str, Any]:
        data = _json_load(self.source_ref_json, {})
        return data if isinstance(data, dict) else {}


# =====================================================================
# v3.0 视频制作相关表
# =====================================================================


class ApiProvider(Base):
    """API Provider 配置（LLM / 视频 / 图片 / TTS）。"""

    __tablename__ = "api_providers"

    id: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(default="llm")  # llm | video | image | tts
    name: Mapped[str] = mapped_column(default="")  # runway / kling / openai 等
    label: Mapped[str] = mapped_column(default="")  # 显示名
    base_url: Mapped[str] = mapped_column(default="")
    api_key: Mapped[str] = mapped_column(default="")
    config_json: Mapped[str] = mapped_column(default="{}")
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)

    @property
    def config(self) -> dict[str, Any]:
        return _json_load(self.config_json, {})


class UserVoice(Base):
    """用户克隆出来的专属音色。

    内置音色是厂商的固定池（voice_id + 中文名）；克隆出来的音色是我们自己
    生成的 voice_id，需要自己记下它属于哪个角色、叫什么。
    """

    __tablename__ = "user_voices"

    id: Mapped[str] = mapped_column(primary_key=True)
    voice_id: Mapped[str] = mapped_column(index=True, unique=True)
    name: Mapped[str] = mapped_column(default="")
    project_id: Mapped[str | None] = mapped_column(index=True, default=None)
    character_id: Mapped[str | None] = mapped_column(default=None)
    sample_name: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=_now)


class VoicePool(Base):
    """从厂商发现出来的系统音色全集 + 用户勾选启用的开关。

    BYOK：音色是「这把 key 所属账号」的属性，不是某个作品的——所以这张表是
    全局的（不像 user_voices 那样按项目）。发现时 upsert 全量（默认不启用），
    用户勾选哪几个，下游自动选角与音色下拉就只从 enabled 的那批里取。
    gender 从 voice_id 前缀判（厂商不给性别）：male/female/other，
    other 只能手动指定给角色，不参与自动选角的男/女分池。
    """

    __tablename__ = "voice_pool"

    voice_id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(default="")
    gender: Mapped[str] = mapped_column(default="other")     # male | female | other
    source: Mapped[str] = mapped_column(default="system")    # system（发现）| clone（克隆）
    enabled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class CastProfile(Base):
    """演员库条目：作品外稳定的角色身份（D-64）。

    为什么需要它：角色 id（char_001）是**作品内序号**——同一个演员在两部
    剧里必然撞号（D-34 早就把这个限制记下了）。演员库给角色一个作品外的
    稳定身份：外貌锚 + 音色 + 定妆照，跨作品复用。

    「资产是项目的属性」那条决策（D-22）在这里**故意不开例外**：定妆图本体
    仍然属于项目（media_assets.project_id 是必填），演员库只存**指向它的
    引用**——跨作品复用时按引用再落一份到目标项目。
    """

    __tablename__ = "cast_profiles"

    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(index=True)           # 演员名
    gender: Mapped[str] = mapped_column(default="unknown")   # male|female|other|unknown
    appearance: Mapped[str] = mapped_column(default="")      # 外貌锚（逐字复用的那段文字）
    voice_id: Mapped[str] = mapped_column(default="")        # 音色 id（voice_pool 的 id）
    image_asset_id: Mapped[str] = mapped_column(default="")  # 定妆图素材 id（media_assets.id）
    notes: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now)


class UserSkill(Base):
    """用户导入的技能（一份带 frontmatter 的 Markdown）。

    内置技能在 app/skills/*/SKILL.md（代码的一部分，跟版本走）；
    用户导入的存这里（用户数据，按 D-23 全存数据库）。
    """

    __tablename__ = "user_skills"

    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(index=True, unique=True)
    description: Mapped[str] = mapped_column(default="")
    when_to_use: Mapped[str] = mapped_column(default="")
    audience: Mapped[str] = mapped_column(default="main")
    content: Mapped[str] = mapped_column(default="")  # 原始 Markdown（含 frontmatter）
    created_at: Mapped[datetime] = mapped_column(default=_now)


class ModelPreference(Base):
    """用户模型偏好：为每种任务类型指定默认 provider + model。"""

    __tablename__ = "model_preferences"

    id: Mapped[str] = mapped_column(primary_key=True)
    task_type: Mapped[str] = mapped_column(default="")  # screenplay | shot_design | video_gen | image_gen | tts
    provider_id: Mapped[str | None] = mapped_column(ForeignKey("api_providers.id"), default=None)
    model_name: Mapped[str] = mapped_column(default="")
    params_json: Mapped[str] = mapped_column(default="{}")
    is_default: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=_now)

    @property
    def params(self) -> dict[str, Any]:
        return _json_load(self.params_json, {})


#: 防重复提交使用的未终结状态。结果未知也要保留占位，但不应反复交给巡检。
ACTIVE_VIDEO_JOB_STATUSES = ("pending", "submitting", "queued", "generating", "submission_unknown")

#: 到了这些状态，这一轮出片意图就结束了——claim 随之释放，同一镜头可再提新意图。
VIDEO_JOB_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")


class VideoJobClaim(Base):
    """一次出片意图的在途登记（幂等 claim）。

    为什么要单独一张表而不是只看 video_jobs：`create_video_job` 落库与
    `manager.submit` 投递之间有窗口——进程死在这个缝里，库里会留一条永远
    `pending` 且没有 external_task_id 的僵尸任务（sweeper 只能判它失败），
    用户重提还得再等一轮巡检。claim 表把「占位」提到建任务之前：
    同一镜头 + 同一意图的并发/崩溃后重放，第二次直接命中既有 claim，
    要么拿到已建好的任务复用，要么明确报「上一轮在提交中死掉了」——
    绝不把同一个意图投出去两次（= 重复计费）。

    生命周期：占位(claimed) → 建任务(task_id) → 终态时释放。
    崩溃遗留的 claim 由 sweeper 超时释放，不挡用户重提。
    """

    __tablename__ = "video_job_claims"

    key: Mapped[str] = mapped_column(primary_key=True)  # sha256(项目/镜头/意图)
    project_id: Mapped[str] = mapped_column(index=True)
    shot_id: Mapped[str] = mapped_column(default="")
    task_id: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class VideoJob(Base):
    """视频生成任务。"""

    __tablename__ = "video_jobs"
    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    version_id: Mapped[str | None] = mapped_column(default=None)
    shot_id: Mapped[str] = mapped_column(default="")
    provider: Mapped[str] = mapped_column(default="")
    model: Mapped[str] = mapped_column(default="")
    prompt: Mapped[str] = mapped_column(default="")
    params_json: Mapped[str] = mapped_column(default="{}")
    status: Mapped[str] = mapped_column(default="pending")  # 包含 submission_unknown，见 ACTIVE_VIDEO_JOB_STATUSES
    external_task_id: Mapped[str | None] = mapped_column(default=None)
    video_url: Mapped[str | None] = mapped_column(default=None)
    error_message: Mapped[str | None] = mapped_column(default=None)
    cost_estimate: Mapped[float | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)

    project: Mapped[Project] = relationship(back_populates="video_jobs")

    @property
    def params(self) -> dict[str, Any]:
        return _json_load(self.params_json, {})


class VideoVersion(Base):
    """视频版本快照：记录某次完整的分镜/镜头状态。"""

    __tablename__ = "video_versions"

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    parent_version_id: Mapped[str | None] = mapped_column(default=None)
    source_type: Mapped[str] = mapped_column(default="agent")  # agent | manual | generation
    label: Mapped[str | None] = mapped_column(default=None)
    notes: Mapped[str | None] = mapped_column(default=None)
    milestone: Mapped[str | None] = mapped_column(default=None)  # draft | candidate | final
    # 这一版属于第几集；None = 旧版整片版本（多集混在一个 version 里）。
    episode: Mapped[int | None] = mapped_column(default=None)
    shots_json: Mapped[str] = mapped_column(default="[]")
    style_guide_json: Mapped[str] = mapped_column(default="{}")
    created_at: Mapped[datetime] = mapped_column(default=_now)

    project: Mapped[Project] = relationship(back_populates="video_versions")

    @property
    def shots(self) -> list[dict[str, Any]]:
        return _json_load(self.shots_json, [])

    @property
    def style_guide(self) -> dict[str, Any]:
        return _json_load(self.style_guide_json, {})


class SubAgentTaskRow(Base):
    """后台任务的落库快照。

    剧组任务在线程里跑，内存态随进程消失；这里保存「启动」与「结束」两个时刻的
    快照，使已完成的任务历史在重启后仍可查询（进行中的任务本身已随线程终止，
    不假装它还活着）。
    """

    __tablename__ = "subagent_tasks"

    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="pending")  # pending|running|done|failed
    project_id: Mapped[str] = mapped_column(default="", index=True)
    steps_json: Mapped[str] = mapped_column(default="[]")
    result: Mapped[str | None] = mapped_column(default=None)
    artifacts_json: Mapped[str] = mapped_column(default="{}")
    created_at: Mapped[datetime] = mapped_column(default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)


# ---------- 会话 / 初始化 ----------


class Store:
    """封装 SQLAlchemy 会话的访问对象。"""

    def __init__(self, database_url: str) -> None:
        # 判断驱动：SQLite 需要单线程检查关闭，且父目录要存在；
        # Postgres 需要连接超时（见 connect_args_for）。
        is_sqlite = database_url.startswith("sqlite")
        connect_args = connect_args_for(database_url)
        if is_sqlite:
            _ensure_sqlite_dir(database_url)
        # pool_pre_ping：连接前探活，避免数据库重启后拿到失效连接。
        self.engine = create_engine(
            database_url,
            connect_args=connect_args,
            pool_pre_ping=True,
        )
        if is_sqlite:
            # 多线程共享 engine 时（FastAPI 线程池），SQLite 需要 WAL + busy_timeout，
            # 否则并发写极易报 "database is locked"。
            from sqlalchemy import event

            @event.listens_for(self.engine, "connect")
            def _sqlite_pragma(dbapi_conn: Any, _record: Any) -> None:
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.close()

        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        Base.metadata.create_all(self.engine)
        self._ensure_columns()
        # create_all 不会为已存在的表补新索引；老库也必须避免全量消息临时排序。
        from sqlalchemy import inspect, text
        from sqlalchemy.exc import OperationalError
        indexes = inspect(self.engine).get_indexes("chat_messages")
        if not any(index["name"] == "ix_chat_messages_thread_created" for index in indexes):
            try:
                with self.engine.begin() as conn:
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_messages_thread_created "
                                      "ON chat_messages (thread_id, created_at)"))
            except OperationalError as exc:
                # 只读旧库仍须可读；有写权限时下次启动再补索引。
                message = str(exc).lower()
                if "readonly" not in message and "read-only" not in message:
                    raise
                log.warning("只读数据库无法补历史索引，继续使用原索引")

    def _ensure_columns(self) -> None:
        """轻量迁移：给已存在的表补缺失列（如 milestone / notes / video 字段）。

        新库由 create_all 直接建出含新列的表；老库（如已有 dev.db）不会自动加列，
        这里用 ALTER TABLE 补齐，避免启动后查询这些列报错。
        """
        try:
            from sqlalchemy import inspect, text

            insp = inspect(self.engine)
            tables = set(insp.get_table_names())

            # ---- projects 表 ----
            cols_proj = {c["name"] for c in insp.get_columns("projects")} if "projects" in tables else set()
            with self.engine.begin() as conn:
                if "notes" not in cols_proj:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN notes VARCHAR"))
                if "current_video_version_id" not in cols_proj:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN current_video_version_id VARCHAR"))
                if "video_style_json" not in cols_proj:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN video_style_json VARCHAR DEFAULT '{}'"))
                if "novel_map_json" not in cols_proj:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN novel_map_json VARCHAR DEFAULT '{}'"))
                if "adapted_until" not in cols_proj:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN adapted_until INTEGER DEFAULT 0"))
                if "story_plan_json" not in cols_proj:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN story_plan_json VARCHAR DEFAULT '{}'"))
                if "active_episode" not in cols_proj:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN active_episode INTEGER DEFAULT 1"))

            # ---- script_versions 表 ----
            cols_ver = {c["name"] for c in insp.get_columns("script_versions")} if "script_versions" in tables else set()
            with self.engine.begin() as conn:
                if "milestone" not in cols_ver:
                    conn.execute(text("ALTER TABLE script_versions ADD COLUMN milestone VARCHAR"))
                if "breakdown_json" not in cols_ver:
                    conn.execute(text("ALTER TABLE script_versions ADD COLUMN breakdown_json VARCHAR DEFAULT '{}'"))

            # ---- video_versions 表：按集版本 ----
            if "video_versions" in tables:
                cols_vv = {c["name"] for c in insp.get_columns("video_versions")}
                if "episode" not in cols_vv:
                    with self.engine.begin() as conn:
                        conn.execute(text("ALTER TABLE video_versions ADD COLUMN episode INTEGER"))

            # ---- media_assets 表：content bytea（文件本体入库）+ 媒体属性 ----
            if "media_assets" in tables:
                cols_asset = {c["name"] for c in insp.get_columns("media_assets")}
                with self.engine.begin() as conn:
                    if "content" not in cols_asset:
                        conn.execute(text("ALTER TABLE media_assets ADD COLUMN content BYTEA"))
                    if "duration_sec" not in cols_asset:
                        conn.execute(text("ALTER TABLE media_assets ADD COLUMN duration_sec FLOAT"))
                    if "width" not in cols_asset:
                        conn.execute(text("ALTER TABLE media_assets ADD COLUMN width INTEGER"))
                    if "height" not in cols_asset:
                        conn.execute(text("ALTER TABLE media_assets ADD COLUMN height INTEGER"))

            # ---- conversations 表：滚动摘要列（老库补列）----
            if "conversations" in tables:
                cols_conv = {c["name"] for c in insp.get_columns("conversations")}
                if "summary_json" not in cols_conv:
                    with self.engine.begin() as conn:
                        conn.execute(text("ALTER TABLE conversations ADD COLUMN summary_json VARCHAR DEFAULT '{}'"))

            # ---- subagent_tasks 表：任务归属项目列（老库补列，2026-11-11 审计）----
            if "subagent_tasks" in tables:
                cols_task = {c["name"] for c in insp.get_columns("subagent_tasks")}
                if "project_id" not in cols_task:
                    with self.engine.begin() as conn:
                        conn.execute(text("ALTER TABLE subagent_tasks ADD COLUMN project_id VARCHAR DEFAULT ''"))
                if "artifacts_json" not in cols_task:
                    with self.engine.begin() as conn:
                        conn.execute(text(
                            "ALTER TABLE subagent_tasks ADD COLUMN artifacts_json VARCHAR DEFAULT '{}'"))

            # ---- chat_messages 表：消息附带图片列（老库补列）----
            if "chat_messages" in tables:
                cols_msg = {c["name"] for c in insp.get_columns("chat_messages")}
                if "images_json" not in cols_msg:
                    with self.engine.begin() as conn:
                        conn.execute(text("ALTER TABLE chat_messages ADD COLUMN images_json VARCHAR DEFAULT '[]'"))

            # ---- memories 表：来源引用与更新时间（老库补列，2026-12-22）----
            if "memories" in tables:
                cols_mem = {c["name"] for c in insp.get_columns("memories")}
                with self.engine.begin() as conn:
                    if "source_ref_json" not in cols_mem:
                        conn.execute(text(
                            "ALTER TABLE memories ADD COLUMN source_ref_json VARCHAR DEFAULT '{}'"))
                    if "updated_at" not in cols_mem:
                        conn.execute(text("ALTER TABLE memories ADD COLUMN updated_at TIMESTAMP"))
                        conn.execute(text(
                            "UPDATE memories SET updated_at = created_at WHERE updated_at IS NULL"))

            # ---- conversations 表：project_id 需可空（全局对话）----
            # 「聊天与项目解耦」只在新库里生效；老 Postgres 库的列仍是 NOT NULL，
            # 导致建全局对话必撞 NotNullViolation。SQLite 不支持 DROP NOT NULL，
            # 但 SQLite 库都是模型改版后新建的（create_all 即 nullable），无需处理。
            if "conversations" in tables and not self.engine.url.get_backend_name().startswith("sqlite"):
                cols_conv = {c["name"]: c for c in insp.get_columns("conversations")}
                if cols_conv.get("project_id") and not cols_conv["project_id"].get("nullable"):
                    with self.engine.begin() as conn:
                        conn.execute(text("ALTER TABLE conversations ALTER COLUMN project_id DROP NOT NULL"))

        except Exception as e:  # noqa: BLE001
            # 表不存在或已是最新：迁移失败不阻塞启动，但必须可观测——
            # 静默失败会让老库缺列的报错延后到业务查询时才出现，难以排查。
            import logging

            logging.getLogger(__name__).warning("轻量迁移未完成（可能表结构已最新）：%s", e)

    def session(self):
        return self.session_factory()


    # ---- Project ----
    def create_project(self, *, title: str, adaptation_type: str, language: str, raw_text: str) -> Project:
        with self.session() as s:
            p = Project(
                id=gen_id("proj"),
                title=title,
                adaptation_type=adaptation_type,
                language=language,
                raw_text=raw_text,
            )
            s.add(p)
            s.commit()
            s.refresh(p)
            return p

    def get_project(self, project_id: str) -> Project | None:
        with self.session() as s:
            return s.get(Project, project_id)

    def get_active_episode(self, project_id: str) -> int:
        """当前推进到第几集（1 起）；老库/未设置时默认 1。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            return max(1, int(getattr(p, "active_episode", 1) or 1)) if p else 1

    def set_active_episode(self, project_id: str, episode: int) -> int:
        with self.session() as s:
            p = s.get(Project, project_id)
            if p is None:
                raise ValueError(f"项目不存在：{project_id}")
            p.active_episode = max(1, int(episode))
            p.updated_at = _now()
            s.commit()
            return p.active_episode

    def delete_project(self, project_id: str) -> None:
        """删除项目及其所有关联数据（对话、消息、版本、运行记录、媒体素材、视频任务）。"""
        with self.session() as s:
            # 批量删除对话消息（先查出对话 id，再按 thread_id 批量删）
            conv_ids = [
                c.id for c in s.query(Conversation.id).filter_by(project_id=project_id).all()
            ]
            if conv_ids:
                s.query(ChatMessage).filter(ChatMessage.thread_id.in_(conv_ids)).delete()
                # 对话上传的图片本体一并清理。
                s.query(ChatImage).filter(ChatImage.thread_id.in_(conv_ids)).delete()
            # 删除对话
            s.query(Conversation).filter_by(project_id=project_id).delete()
            # 删除版本
            s.query(ScriptVersion).filter_by(project_id=project_id).delete()
            # 删除运行记录
            s.query(AgentRun).filter_by(project_id=project_id).delete()
            # 删除媒体素材（含入库的文件本体）
            s.query(MediaAsset).filter_by(project_id=project_id).delete()
            # 删除视频任务和版本
            s.query(VideoJob).filter_by(project_id=project_id).delete()
            s.query(VideoVersion).filter_by(project_id=project_id).delete()
            # 删除项目
            s.query(Project).filter_by(id=project_id).delete()
            s.commit()

    def list_projects(self) -> list[Project]:
        with self.session() as s:
            return s.query(Project).order_by(desc(Project.created_at)).all()

    def list_project_summaries(self) -> list[dict[str, Any]]:
        """批量查询项目摘要（版本数 / 运行数 / 最新运行），避免 N+1。"""
        from sqlalchemy import func

        with self.session() as s:
            projects = s.query(Project).order_by(desc(Project.created_at)).all()
            if not projects:
                return []
            pids = [p.id for p in projects]

            # 版本计数
            ver_counts: dict[str, int] = {}
            for pid, cnt in (
                s.query(ScriptVersion.project_id, func.count())
                .filter(ScriptVersion.project_id.in_(pids))
                .group_by(ScriptVersion.project_id)
                .all()
            ):
                ver_counts[pid] = cnt

            # 运行计数 + 最新运行
            run_counts: dict[str, int] = {}
            latest_runs: dict[str, AgentRun] = {}
            all_runs = (
                s.query(AgentRun)
                .filter(AgentRun.project_id.in_(pids))
                .order_by(AgentRun.created_at.desc())
                .all()
            )
            seen: set[str] = set()
            for r in all_runs:
                run_counts[r.project_id] = run_counts.get(r.project_id, 0) + 1
                if r.project_id not in seen:
                    latest_runs[r.project_id] = r
                    seen.add(r.project_id)

            # ---- 「最近使用」信号 ----
            # 首页的作品栏按最近使用排序。不用单独的 last_opened 字段：
            # 最近一次**对话 / 运行 / 出版本**三者里最新的那次，就是这部作品
            # 最近被用过的时间——既反映真实使用，又不用改表结构。
            last_used: dict[str, Any] = {}
            for r in all_runs:
                ts = r.created_at
                if r.project_id not in last_used or ts > last_used[r.project_id]:
                    last_used[r.project_id] = ts
            ver_rows = (
                s.query(ScriptVersion.project_id, func.max(ScriptVersion.created_at))
                .filter(ScriptVersion.project_id.in_(pids))
                .group_by(ScriptVersion.project_id)
                .all()
            )
            for pid, ts in ver_rows:
                if pid not in last_used or ts > last_used[pid]:
                    last_used[pid] = ts
            conv_owner = {
                c.id: c.project_id
                for c in s.query(Conversation).filter(Conversation.project_id.in_(pids)).all()
            }
            if conv_owner:
                msg_rows = (
                    s.query(ChatMessage.thread_id, func.max(ChatMessage.created_at))
                    .filter(ChatMessage.thread_id.in_(list(conv_owner)))
                    .group_by(ChatMessage.thread_id)
                    .all()
                )
                for thread_id, ts in msg_rows:
                    pid = conv_owner.get(thread_id)
                    if pid and (pid not in last_used or ts > last_used[pid]):
                        last_used[pid] = ts

            return [
                {
                    "id": p.id,
                    "title": p.title,
                    "adaptation_type": p.adaptation_type,
                    "language": p.language,
                    "status": p.status,
                    "current_version_id": p.current_version_id,
                    "created_at": p.created_at.isoformat(),
                    "version_count": ver_counts.get(p.id, 0),
                    "run_count": run_counts.get(p.id, 0),
                    # 最近使用时间（对话/运行/出版本里最新的一次）
                    "last_used_at": (
                        last_used[p.id].isoformat() if p.id in last_used else p.created_at.isoformat()
                    ),
                    "latest_run": {
                        "status": latest_runs[p.id].status,
                        "updated_at": latest_runs[p.id].updated_at.isoformat(),
                    }
                    if p.id in latest_runs
                    else None,
                }
                for p in projects
            ]

    def get_project_notes(self, project_id: str) -> str:
        p = self.get_project(project_id)
        return p.notes if p else ""

    def set_project_notes(self, project_id: str, notes: str) -> Project | None:
        """保存项目的编剧圣经 / 设定备忘（自由文本）。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            if not p:
                return None
            p.notes = notes
            p.updated_at = _now()
            s.commit()
            s.refresh(p)
            return p

    def set_novel_map(self, project_id: str, novel_map: dict[str, Any]) -> Project | None:
        """保存章节地图（长篇选段改编的依据）。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            if not p:
                return None
            p.novel_map_json = json.dumps(novel_map, ensure_ascii=False)
            p.updated_at = _now()
            s.commit()
            s.refresh(p)
            return p

    def set_adapted_until(self, project_id: str, chapter_index: int) -> Project | None:
        """推进连载进度锚（已改编到第几章）。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            if not p:
                return None
            p.adapted_until = int(chapter_index)
            p.updated_at = _now()
            s.commit()
            s.refresh(p)
            return p

    def set_story_plan(self, project_id: str, story_plan: dict[str, Any]) -> Project | None:
        """保存故事规划（理解卡 + 分集提案，D-71 扩写流）。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            if not p:
                return None
            p.story_plan_json = json.dumps(story_plan, ensure_ascii=False)
            p.updated_at = _now()
            s.commit()
            s.refresh(p)
            return p

    # ---- 视觉风格指南（StyleGuide：随项目持久化，含参考资产注册表）----

    def get_video_style(self, project_id: str) -> dict[str, Any]:
        """读取项目的视觉风格指南；未生成时返回空 dict。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            if not p:
                return {}
            return _json_load(p.video_style_json, {}) or {}

    def set_video_style(self, project_id: str, style: dict[str, Any]) -> dict[str, Any]:
        """整体覆盖写入视觉风格指南，返回写入后的内容。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            if not p:
                return {}
            p.video_style_json = json.dumps(style, ensure_ascii=False)
            p.updated_at = _now()
            s.commit()
            return dict(style)

    def merge_video_style(self, project_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """局部合并（例如仅回填 reference_images），保留已有字段。"""
        with self.session() as s:
            p = s.get(Project, project_id)
            if not p:
                return {}
            merged = {**(_json_load(p.video_style_json, {}) or {}), **patch}
            p.video_style_json = json.dumps(merged, ensure_ascii=False)
            p.updated_at = _now()
            s.commit()
            return merged

    # ---- ScriptVersion ----
    def create_version(
        self,
        project: Project,
        script: Script,
        *,
        source_type: str,
        label: str | None = None,
        notes: str | None = None,
        parent_version_id: str | None = None,
        set_current: bool = True,
        milestone: str | None = None,
    ) -> ScriptVersion:
        with self.session() as s:
            v = ScriptVersion(
                id=gen_id("ver"),
                project_id=project.id,
                parent_version_id=parent_version_id,
                source_type=source_type,
                label=label,
                notes=notes,
                milestone=milestone,
                content_json=script.model_dump_json(exclude_none=True),
            )
            s.add(v)
            if set_current:
                db_project = s.query(Project).filter_by(id=project.id).first()
                if db_project:
                    db_project.current_version_id = v.id
                    db_project.updated_at = _now()
            s.commit()
            s.refresh(v)
            return v

    def get_version(self, version_id: str) -> ScriptVersion | None:
        with self.session() as s:
            return s.get(ScriptVersion, version_id)

    def list_versions(self, project_id: str) -> list[ScriptVersion]:
        with self.session() as s:
            return (
                s.query(ScriptVersion)
                .filter_by(project_id=project_id)
                .order_by(desc(ScriptVersion.created_at))
                .all()
            )

    def latest_version(self, project: Project) -> ScriptVersion | None:
        """取项目当前版本；没有则取最近一条版本。"""
        with self.session() as s:
            if project.current_version_id:
                v = s.get(ScriptVersion, project.current_version_id)
                if v:
                    return v
            return (
                s.query(ScriptVersion)
                .filter_by(project_id=project.id)
                .order_by(desc(ScriptVersion.created_at))
                .first()
            )

    def set_version_milestone(self, version_id: str, milestone: str | None) -> ScriptVersion | None:
        """给某版本打里程碑标记（draft/candidate/final）。传 None 清除。"""
        with self.session() as s:
            v = s.get(ScriptVersion, version_id)
            if not v:
                return None
            v.milestone = milestone
            s.commit()
            s.refresh(v)
            return v

    def get_version_breakdown(self, version_id: str) -> list[dict[str, Any]]:
        """读取某版本的分镜方案（导演 Agent 的产出）；没有则返回空列表。"""
        with self.session() as s:
            v = s.get(ScriptVersion, version_id)
            if not v:
                return []
            data = _json_load(v.breakdown_json, [])
            return data if isinstance(data, list) else []

    def set_version_breakdown(self, version_id: str, breakdown: list[dict[str, Any]]) -> bool:
        """保存分镜方案到版本上（与剧本文本一起随版本走）。"""
        with self.session() as s:
            v = s.get(ScriptVersion, version_id)
            if not v:
                return False
            v.breakdown_json = json.dumps(breakdown, ensure_ascii=False)
            s.commit()
            return True

    # ---- AgentRun ----
    def create_agent_run(
        self,
        *,
        run_id: str | None = None,
        project_id: str,
        base_version_id: str,
        user_prompt: str,
        scene_ids: list[str],
        plan: list[str] | None = None,
        patch: list[dict[str, Any]] | None = None,
        steps: list[str] | None = None,
        status: str = "pending",
        decision: dict[str, Any] | None = None,
        model: str | None = None,
        error_message: str | None = None,
    ) -> AgentRun:
        with self.session() as s:
            r = AgentRun(
                id=run_id or gen_id("run"),
                project_id=project_id,
                base_version_id=base_version_id,
                user_prompt=user_prompt,
                scene_ids_json=json.dumps(scene_ids),
                plan_json=json.dumps(plan or []),
                patch_json=json.dumps(patch or []),
                steps_json=json.dumps(steps or []),
                status=status,
                decision_json=json.dumps(decision) if decision is not None else "null",
                model=model,
                error_message=error_message,
            )
            s.add(r)
            s.commit()
            s.refresh(r)
            return r

    def get_agent_run(self, run_id: str) -> AgentRun | None:
        with self.session() as s:
            return s.get(AgentRun, run_id)

    def update_agent_run(self, run_id: str, **fields: Any) -> AgentRun | None:
        with self.session() as s:
            r = s.get(AgentRun, run_id)
            if not r:
                return None
            for key, value in fields.items():
                if not hasattr(r, key):
                    continue
                if key in {"scene_ids", "plan", "patch", "steps"}:
                    setattr(r, f"{key}_json", json.dumps(value))
                elif key == "decision":
                    r.decision_json = json.dumps(value) if value is not None else "null"
                else:
                    setattr(r, key, value)
            s.commit()
            s.refresh(r)
            return r

    def list_agent_runs(self, project_id: str) -> list[AgentRun]:
        with self.session() as s:
            return (
                s.query(AgentRun)
                .filter_by(project_id=project_id)
                .order_by(desc(AgentRun.created_at))
                .all()
            )

    # ---- ChatMessage（对话式 Agent）----

    def save_chat_message(
        self,
        *,
        thread_id: str,
        role: str,
        content: str,
        payload: list[dict[str, Any]] | None = None,
        events: list[dict[str, Any]] | None = None,
        images: list[dict[str, Any]] | None = None,
    ) -> ChatMessage:
        with self.session() as s:
            m = ChatMessage(
                id=gen_id("msg"),
                thread_id=thread_id,
                role=role,
                content=content,
                payload_json=json.dumps(payload or [], ensure_ascii=False),
                events_json=json.dumps(events or [], ensure_ascii=False),
                images_json=json.dumps(images or [], ensure_ascii=False),
            )
            s.add(m)
            s.commit()
            s.refresh(m)
            return m

    def move_chat_messages(self, from_thread_id: str, to_thread_id: str) -> int:
        """把一个会话线程的消息整体迁到另一个线程（按时间正序接在后面）。

        用途：在首页（全局线程）开聊、Agent 中途建了作品——这一整段「把它聊出来」
        的对话应该属于那部作品，迁进它的默认对话。迁完作品里能看到完整来路，
        全局线程也干净（不留孤儿历史）。
        """
        if not from_thread_id or not to_thread_id or from_thread_id == to_thread_id:
            return 0
        with self.session() as s:
            n = (
                s.query(ChatMessage)
                .filter(ChatMessage.thread_id == from_thread_id)
                .update({ChatMessage.thread_id: to_thread_id}, synchronize_session=False)
            )
            s.commit()
            return int(n or 0)

    def list_chat_messages(self, thread_id: str, limit: int | None = 200) -> list[ChatMessage]:
        with self.session() as s:
            # 取「最新 limit 条」再按时间正序返回：长对话要保留的是最近上下文，
            # 而不是开头几条。
            rows = (
                s.query(ChatMessage)
                .filter_by(thread_id=thread_id)
                .order_by(ChatMessage.created_at.desc())
                .limit(limit)
                .all()
            )
            return list(reversed(rows))

    def get_chat_message(self, thread_id: str, message_id: str) -> ChatMessage | None:
        """按会话和消息 ID 同时限定，避免跨会话读取。"""
        with self.session() as s:
            return s.query(ChatMessage).filter_by(thread_id=thread_id, id=message_id).first()

    # ---- ChatImage（对话上传的图片，字节入库）----

    def save_chat_image(
        self, *, thread_id: str, mime: str, name: str, content: bytes,
    ) -> ChatImage:
        with self.session() as s:
            img = ChatImage(
                id=gen_id("cimg"), thread_id=thread_id or "",
                mime=mime or "image/png", name=name or "",
                content=content,
            )
            s.add(img)
            s.commit()
            s.refresh(img)
            return img

    def get_chat_image(self, image_id: str) -> ChatImage | None:
        with self.session() as s:
            return s.get(ChatImage, image_id)

    # ---- Conversation（项目下的对话线程）----

    # ---- Media assets ----
    def add_asset(self, project_id: str, *, kind: str, name: str, source: str,
                  url: str, file_path: str | None = None, id: str | None = None,
                  content: bytes | None = None, duration_sec: float | None = None,
                  width: int | None = None, height: int | None = None) -> MediaAsset:
        with self.session() as s:
            a = MediaAsset(id=id or gen_id("asset"), project_id=project_id, kind=kind,
                           name=name, source=source, url=url, file_path=file_path,
                           content=content, duration_sec=duration_sec,
                           width=width, height=height)
            s.add(a)
            s.commit()
            s.refresh(a)
            return a

    def list_assets(self, project_id: str, kind: str | None = None) -> list[Any]:
        """素材列表（**不加载文件本体**，返回轻量属性对象）。

        content 是几十 MB 的 BLOB：整列加载 + created_at 排序会让 SQLite
        把行溢出到临时文件再打开失败——2026-11-20 实测 4 条成片 video
        （20MB×4）`select * ... order by` 直接 503「unable to open database
        file」。列表页只需要元数据 + 大小，本体走 get_asset 单条取。
        返回 SimpleNamespace（保持 .id/.kind/.url 属性访问不破），多带一个
        content_size（字节，SQL 层 length() 算好）；**没有 content**。
        """
        from types import SimpleNamespace

        from sqlalchemy import func

        with self.session() as s:
            q = s.query(
                MediaAsset.id, MediaAsset.project_id, MediaAsset.kind,
                MediaAsset.name, MediaAsset.source, MediaAsset.url,
                MediaAsset.file_path,
                func.length(MediaAsset.content).label("content_size"),
                MediaAsset.duration_sec, MediaAsset.width, MediaAsset.height,
                MediaAsset.created_at,
            ).filter(MediaAsset.project_id == project_id)
            if kind:
                q = q.filter(MediaAsset.kind == kind)
            rows = q.order_by(MediaAsset.created_at.desc()).all()
            return [SimpleNamespace(**dict(r._mapping)) for r in rows]

    def get_asset(self, asset_id: str) -> MediaAsset | None:
        with self.session() as s:
            return s.get(MediaAsset, asset_id)

    def delete_asset(self, asset_id: str) -> MediaAsset | None:
        with self.session() as s:
            a = s.get(MediaAsset, asset_id)
            if not a:
                return None
            s.delete(a)
            s.commit()
            return a

    def create_conversation(self, project_id: str | None = None, title: str = "新对话") -> Conversation:
        with self.session() as s:
            c = Conversation(id=gen_id("conv"), project_id=project_id, title=title)
            s.add(c)
            s.commit()
            s.refresh(c)
            return c

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        with self.session() as s:
            return s.get(Conversation, conversation_id)

    def list_conversations(self, project_id: str) -> list[Conversation]:
        with self.session() as s:
            return (
                s.query(Conversation)
                .filter_by(project_id=project_id)
                .order_by(Conversation.updated_at.desc())
                .all()
            )

    def list_global_conversations(self) -> list[Conversation]:
        """列出全局对话（不属于任何项目）。"""
        with self.session() as s:
            return (
                s.query(Conversation)
                .filter(Conversation.project_id.is_(None))
                .order_by(Conversation.updated_at.desc())
                .all()
            )

    def count_user_messages(self, conversation_id: str) -> int:
        """统计对话中用户消息的数量（用于判断对话是否为空白）。"""
        with self.session() as s:
            return (
                s.query(ChatMessage)
                .filter_by(thread_id=conversation_id, role="user")
                .count()
            )

    def rename_conversation(self, conversation_id: str, title: str) -> Conversation | None:
        with self.session() as s:
            c = s.get(Conversation, conversation_id)
            if not c:
                return None
            c.title = title
            c.updated_at = _now()
            s.commit()
            s.refresh(c)
            return c

    def move_conversation_to_project(self, conversation_id: str, project_id: str) -> Conversation | None:
        """把会话改挂到另一部作品下（会话 id 不变，只换归属）。

        用于「在对话里换作品」：这段对话连同历史一起转到目标作品，
        界面不跳、消息流连续。作品是容器，会话只有一个归属——
        改挂后原作品下就不再有这个会话（不变式「每部作品一个对话」仍成立）。
        """
        with self.session() as s:
            c = s.get(Conversation, conversation_id)
            if c is None:
                return None
            if s.get(Project, project_id) is None:
                raise ValueError(f"作品不存在：{project_id}")
            c.project_id = project_id
            c.updated_at = _now()
            s.commit()
            s.refresh(c)
            return c

    def delete_conversation(self, conversation_id: str) -> bool:
        with self.session() as s:
            c = s.get(Conversation, conversation_id)
            if not c:
                return False
            s.query(ChatMessage).filter_by(thread_id=conversation_id).delete()
            # 对话上传的图片本体随对话一起清理（bytes 会在 SQLite 里越攒越大）。
            s.query(ChatImage).filter_by(thread_id=conversation_id).delete()
            s.delete(c)
            s.commit()
            return True

    def set_conversation_summary(self, conversation_id: str, summary: dict[str, Any]) -> None:
        """保存滚动摘要（压缩历史时更新）。对话不存在时静默跳过。"""
        with self.session() as s:
            c = s.get(Conversation, conversation_id)
            if not c:
                return
            c.summary_json = json.dumps(summary, ensure_ascii=False)
            s.commit()

    # ---- PendingApproval（提示词批准硬闸门，D-43）----

    def create_pending_approval(
        self,
        *,
        project_id: str,
        conversation_id: str,
        version_id: str,
        shot_ids: list[str],
        note: str = "",
    ) -> PendingApproval:
        """登记一条待用户确认的批准请求。

        同一（作品, 会话）同时只保留一条 pending：新请求把旧请求置 expired——
        提示词可能又出了新版本，用户只需要确认最新那一条，避免旧卡片误批。
        """
        with self.session() as s:
            s.query(PendingApproval).filter(
                PendingApproval.project_id == project_id,
                PendingApproval.conversation_id == (conversation_id or ""),
                PendingApproval.status == "pending",
            ).update({PendingApproval.status: "expired", PendingApproval.resolved_at: _now()},
                     synchronize_session=False)
            row = PendingApproval(
                id=gen_id("appr"),
                project_id=project_id,
                conversation_id=conversation_id or "",
                version_id=version_id,
                shot_ids_json=json.dumps(list(shot_ids or []), ensure_ascii=False),
                note=note,
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row

    def get_pending_approval(self, approval_id: str) -> PendingApproval | None:
        with self.session() as s:
            return s.get(PendingApproval, approval_id)

    def latest_pending_approval(
        self, *, project_id: str, conversation_id: str,
    ) -> PendingApproval | None:
        """本会话最新的待确认请求（没有返回 None）。"""
        with self.session() as s:
            return (
                s.query(PendingApproval)
                .filter(
                    PendingApproval.project_id == project_id,
                    PendingApproval.conversation_id == (conversation_id or ""),
                    PendingApproval.status == "pending",
                )
                .order_by(PendingApproval.created_at.desc())
                .first()
            )

    def resolve_pending_approval(self, approval_id: str, status: str) -> PendingApproval | None:
        """把一条请求置为 confirmed / cancelled。非 pending 的不再改（幂等）。"""
        with self.session() as s:
            row = s.get(PendingApproval, approval_id)
            if row is None or row.status != "pending":
                return row
            row.status = status
            row.resolved_at = _now()
            s.commit()
            s.refresh(row)
            return row

    # ---- PendingChoice（流程分叉确认卡，D-76）----

    def create_pending_choice(
        self,
        *,
        project_id: str,
        conversation_id: str,
        title: str,
        questions: list[dict],
    ) -> PendingChoice:
        """登记一条待用户拍板的分叉请求。同一（作品, 会话）同时只留一条
        pending：新一轮分叉出现说明旧分叉已过时，旧卡置 expired 防误点。"""
        with self.session() as s:
            s.query(PendingChoice).filter(
                PendingChoice.project_id == project_id,
                PendingChoice.conversation_id == (conversation_id or ""),
                PendingChoice.status == "pending",
            ).update({PendingChoice.status: "expired", PendingChoice.resolved_at: _now()},
                     synchronize_session=False)
            row = PendingChoice(
                id=gen_id("chc"),
                project_id=project_id,
                conversation_id=conversation_id or "",
                title=title or "",
                questions_json=json.dumps(list(questions or []), ensure_ascii=False),
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row

    def get_pending_choice(self, choice_id: str) -> PendingChoice | None:
        with self.session() as s:
            return s.get(PendingChoice, choice_id)

    def resolve_pending_choice(self, choice_id: str, status: str,
                               selected: dict[str, list[str]] | None = None) -> PendingChoice | None:
        """置 confirmed / cancelled。非 pending 不再改（幂等，防双击重复提交）。"""
        with self.session() as s:
            row = s.get(PendingChoice, choice_id)
            if row is None or row.status != "pending":
                return row
            if selected:
                questions = row.questions
                for question in questions:
                    ids = selected.get(question.get("question") or "", [])
                    for option in question.get("options") or []:
                        option["selected"] = option.get("id") in ids
                row.questions_json = json.dumps(questions, ensure_ascii=False)
            row.status = status
            row.resolved_at = _now()
            s.commit()
            s.refresh(row)
            return row

    def has_pending_choice(self, project_id: str | None, conversation_id: str | None = None) -> bool:
        """该会话是否还有没拍板的确认卡（拍板前排队消息不得进入下一轮）。"""
        with self.session() as s:
            q = s.query(PendingChoice.id).filter(
                PendingChoice.status == "pending",
                PendingChoice.conversation_id == (conversation_id or ""),
            )
            if project_id:
                q = q.filter(PendingChoice.project_id == project_id)
            return q.first() is not None

    def take_confirmed_model_choice(self, project_id: str, conversation_id: str,
                                    kind: str) -> tuple[str, str] | None:
        """Consume one confirmed model card for the next generation in this chat."""
        title = "选择图片模型" if kind == "image" else "选择视频模型"
        with self.session() as s:
            row = (s.query(PendingChoice)
                   .filter_by(project_id=project_id, conversation_id=conversation_id or "",
                              title=title)
                   .order_by(PendingChoice.created_at.desc()).first())
            if not row or row.status != "confirmed":
                return None
            options = (row.questions[0].get("options") or []) if row.questions else []
            picked = next((o for o in options if o.get("selected")), None)
            if not picked:
                return None
            row.status = "used"
            s.commit()
            return str(picked.get("provider_id") or ""), str(picked.get("model_name") or "")

    def has_pending_model_choice(self, project_id: str, conversation_id: str,
                                 kind: str) -> bool:
        title = "选择图片模型" if kind == "image" else "选择视频模型"
        with self.session() as s:
            return (s.query(PendingChoice.id)
                    .filter_by(project_id=project_id, conversation_id=conversation_id or "",
                               title=title, status="pending").first() is not None)

    # ---- Memory（三层用户记忆）----

    def add_memory(
        self,
        *,
        kind: str,
        scope: str,
        content: str,
        project_id: str | None = None,
        conversation_id: str | None = None,
        source: str = "user",
        source_ref: dict[str, Any] | None = None,
    ) -> Memory:
        with self.session() as s:
            if source == "auto":
                # 自动沉淀只做确定性精确去重：同一作用域下相同内容不再重复写入；
                # 用户停用过的同内容自动记忆也不复活（尊重用户关掉的决定）。
                existing = (s.query(Memory)
                            .filter_by(kind=kind, scope=scope, project_id=project_id,
                                       conversation_id=conversation_id, content=content,
                                       source="auto")
                            .first())
                if existing is not None:
                    return existing
            m = Memory(
                id=gen_id("mem"),
                kind=kind,
                scope=scope,
                project_id=project_id,
                conversation_id=conversation_id,
                content=content,
                source=source,
                source_ref_json=json.dumps(source_ref or {}, ensure_ascii=False),
            )
            s.add(m)
            s.commit()
            s.refresh(m)
            return m

    def list_memories(
        self,
        *,
        project_id: str | None = None,
        conversation_id: str | None = None,
        kinds: list[str] | None = None,
        include_inactive: bool = False,
    ) -> list[Memory]:
        """列出对当前上下文可见的记忆：全局全给；项目/对话记忆按归属过滤。

        顺序（注入提示词时的优先级）：global → project → conversation，
        同层内新的在前。include_inactive=True 时连停用的一起给——界面上的
        记忆管理要能看见「停用过什么」，注入提示词时不看停用的。
        """
        with self.session() as s:
            q = s.query(Memory)
            if not include_inactive:
                q = q.filter(Memory.active.is_(True))
            if kinds:
                q = q.filter(Memory.kind.in_(kinds))
            rows = q.order_by(Memory.created_at.desc()).all()
            scope_order = {"global": 0, "project": 1, "conversation": 2}
            visible = [
                m for m in rows
                if m.scope == "global"
                or (m.scope == "project" and m.project_id and m.project_id == project_id)
                or (m.scope == "conversation" and m.conversation_id and m.conversation_id == conversation_id)
            ]
            return sorted(visible, key=lambda m: (scope_order[m.scope], m.created_at), reverse=False)

    # ---- 演员库（跨项目角色身份，D-64）----

    def list_cast_profiles(self) -> list[CastProfile]:
        """列出演员库（按名字排序）。"""
        with self.session() as s:
            rows = s.query(CastProfile).order_by(CastProfile.name).all()
            return list(rows)

    def get_cast_profile(self, profile_id: str) -> CastProfile | None:
        with self.session() as s:
            return s.get(CastProfile, profile_id)

    def save_cast_profile(
        self,
        *,
        name: str,
        gender: str = "unknown",
        appearance: str = "",
        voice_id: str = "",
        image_asset_id: str = "",
        notes: str = "",
        profile_id: str | None = None,
    ) -> CastProfile:
        """新建或更新一条演员库条目（按 id 更新；不给 id 就新建）。"""
        with self.session() as s:
            row = s.get(CastProfile, profile_id) if profile_id else None
            if row is None:
                row = CastProfile(id=gen_id("cast"), name=name)
                s.add(row)
            row.name = name
            row.gender = gender or "unknown"
            row.appearance = appearance or ""
            row.voice_id = voice_id or ""
            row.image_asset_id = image_asset_id or ""
            row.notes = notes or ""
            row.updated_at = _now()
            s.commit()
            s.refresh(row)
            return row

    def delete_cast_profile(self, profile_id: str) -> bool:
        with self.session() as s:
            row = s.get(CastProfile, profile_id)
            if row is None:
                return False
            s.delete(row)
            s.commit()
            return True

    def delete_memory(self, memory_id: str) -> bool:
        with self.session() as s:
            m = s.get(Memory, memory_id)
            if not m:
                return False
            s.delete(m)
            s.commit()
            return True

    def set_memory_active(self, memory_id: str, active: bool) -> Memory | None:
        """启用 / 停用一条记忆。停用后不再注入提示词，但留着可回查。"""
        with self.session() as s:
            m = s.get(Memory, memory_id)
            if not m:
                return None
            m.active = bool(active)
            s.commit()
            s.refresh(m)
            return m

    def update_memory_content(self, memory_id: str, content: str) -> Memory | None:
        with self.session() as s:
            m = s.get(Memory, memory_id)
            if not m:
                return None
            m.content = content
            s.commit()
            s.refresh(m)
            return m

    # =====================================================================
    # v3.0 视频制作相关 CRUD
    # =====================================================================

    # ---- ApiProvider ----

    def create_api_provider(
        self,
        *,
        kind: str,
        name: str,
        label: str,
        base_url: str = "",
        api_key: str = "",
        config: dict[str, Any] | None = None,
        enabled: bool = True,
    ) -> ApiProvider:
        with self.session() as s:
            p = ApiProvider(
                id=gen_id("prov"),
                kind=kind,
                name=name,
                label=label,
                base_url=base_url,
                api_key=api_key,
                config_json=json.dumps(config or {}, ensure_ascii=False),
                enabled=enabled,
            )
            s.add(p)
            s.commit()
            s.refresh(p)
            return p

    def get_api_provider(self, provider_id: str) -> ApiProvider | None:
        with self.session() as s:
            return s.get(ApiProvider, provider_id)

    def list_api_providers(self, kind: str | None = None) -> list[ApiProvider]:
        with self.session() as s:
            q = s.query(ApiProvider)
            if kind:
                q = q.filter_by(kind=kind)
            return q.order_by(ApiProvider.created_at.desc()).all()

    def update_api_provider(self, provider_id: str, **fields: Any) -> ApiProvider | None:
        with self.session() as s:
            p = s.get(ApiProvider, provider_id)
            if not p:
                return None
            for key, value in fields.items():
                if key == "config":
                    p.config_json = json.dumps(value, ensure_ascii=False)
                elif hasattr(p, key):
                    setattr(p, key, value)
            p.updated_at = _now()
            s.commit()
            s.refresh(p)
            return p

    def delete_api_provider(self, provider_id: str) -> bool:
        with self.session() as s:
            p = s.get(ApiProvider, provider_id)
            if not p:
                return False
            # 先解除模型偏好对该 provider 的引用（FK 约束 + 语义上偏好随之失效）
            s.query(ModelPreference).filter_by(provider_id=provider_id).delete()
            s.delete(p)
            s.commit()
            return True

    # ---- ModelPreference ----

    # ---- UserSkill ----

    def save_user_voice(
        self,
        *,
        voice_id: str,
        name: str,
        project_id: str | None = None,
        character_id: str | None = None,
        sample_name: str = "",
    ) -> UserVoice:
        """保存（或覆盖）一个克隆出来的音色。"""
        with self.session() as s:
            row = s.query(UserVoice).filter_by(voice_id=voice_id).first()
            if row is None:
                row = UserVoice(id=gen_id("uvoice"), voice_id=voice_id)
                s.add(row)
            row.name = name
            row.project_id = project_id
            row.character_id = character_id
            row.sample_name = sample_name
            s.commit()
            s.refresh(row)
            return row

    def list_user_voices(self, project_id: str | None = None) -> list[UserVoice]:
        with self.session() as s:
            q = s.query(UserVoice)
            if project_id:
                q = q.filter_by(project_id=project_id)
            return q.order_by(UserVoice.created_at.desc()).all()

    # ---- VoicePool（BYOK 发现的系统音色 + 勾选启用）----

    def upsert_voice_pool(self, rows: list[dict[str, Any]]) -> int:
        """把发现到的系统音色写入池（按 voice_id upsert）。

        只补 name/gender，**不动 enabled**——重新发现不该把用户已勾选的音色关掉，
        也不该擅自启用新的。返回写入条数。
        """
        if not rows:
            return 0
        with self.session() as s:
            n = 0
            for r in rows:
                vid = str(r.get("voice_id") or "").strip()
                if not vid:
                    continue
                row = s.get(VoicePool, vid)
                if row is None:
                    row = VoicePool(voice_id=vid, enabled=False)
                    s.add(row)
                row.name = str(r.get("name") or vid)
                row.gender = str(r.get("gender") or "other")
                row.source = str(r.get("source") or "system")
                n += 1
            s.commit()
            return n

    def list_voice_pool(self, *, enabled_only: bool = False) -> list[VoicePool]:
        with self.session() as s:
            q = s.query(VoicePool)
            if enabled_only:
                q = q.filter(VoicePool.enabled.is_(True))
            return q.order_by(VoicePool.gender, VoicePool.name).all()

    def enabled_voice_pool(self) -> list[dict[str, str]]:
        """下游真正用的启用音色：[{voice_id, name, gender}]（勾选过的那批）。

        给 casting / library 的 voice_pool 参数用；空列表表示「没勾选过任何发现的
        音色」，调用方据此回退内置硬编码池（保持老项目与测试行为不变）。
        """
        return [
            {"voice_id": v.voice_id, "name": v.name, "gender": v.gender}
            for v in self.list_voice_pool(enabled_only=True)
        ]

    def set_voice_pool_enabled(self, voice_ids: list[str]) -> int:
        """整批设为启用集：列表里的 enabled=True，其余系统音色全部 False。

        克隆音色（source=clone）不受这次批量开关影响——它们的启用走 user_voices，
        不该被一次「保存系统音色勾选」误关。返回启用条数。
        """
        wanted = {str(v or "").strip() for v in voice_ids if str(v or "").strip()}
        with self.session() as s:
            count = 0
            for row in s.query(VoicePool).filter(VoicePool.source == "system").all():
                row.enabled = row.voice_id in wanted
                if row.enabled:
                    count += 1
            s.commit()
            return count

    def save_user_skill(
        self,
        *,
        name: str,
        description: str,
        when_to_use: str,
        audience: str,
        content: str,
    ) -> UserSkill:
        """保存（或覆盖）一个用户导入的技能。"""
        with self.session() as s:
            row = s.query(UserSkill).filter_by(name=name).first()
            if row is None:
                row = UserSkill(id=gen_id("uskill"), name=name)
                s.add(row)
            row.description = description
            row.when_to_use = when_to_use
            row.audience = audience
            row.content = content
            s.commit()
            s.refresh(row)
            return row

    def list_user_skills(self) -> list[dict[str, Any]]:
        """列出用户导入的技能（按名字排序）。"""
        with self.session() as s:
            rows = s.query(UserSkill).order_by(UserSkill.name).all()
            return [
                {
                    "name": r.name,
                    "description": r.description,
                    "when_to_use": r.when_to_use,
                    "audience": r.audience,
                    "content": r.content,
                }
                for r in rows
            ]

    def delete_user_skill(self, name: str) -> bool:
        """删除一个用户导入的技能。"""
        with self.session() as s:
            row = s.query(UserSkill).filter_by(name=name).first()
            if row is None:
                return False
            s.delete(row)
            s.commit()
            return True

    def get_model_preference(self, task_type: str) -> ModelPreference | None:
        with self.session() as s:
            return s.query(ModelPreference).filter_by(task_type=task_type, is_default=True).first()

    def list_model_preferences(self) -> list[ModelPreference]:
        """列出全部偏好。

        排序要保证「当前默认」排在同类里的第一位：前端按「第一个匹配的
        行」取当前偏好（历史上就是这么写的），如果默认行不在前面，界面会
        一直显示第一次选的厂商——用户点了「设为默认」看着毫无变化，
        以为切换不了（2026-11-22 实测踩过）。
        """
        with self.session() as s:
            return (
                s.query(ModelPreference)
                .order_by(
                    ModelPreference.task_type,
                    ModelPreference.is_default.desc(),
                    ModelPreference.created_at.desc(),
                )
                .all()
            )

    def clear_model_preference(self, task_type: str) -> int:
        """清除某类任务的模型偏好，返回删掉的行数。

        偏好一旦写入就一直压过 `.env`（UI 选择优先）。没有清除入口的话，
        用户改了 `.env` 的模型名却怎么都不生效、也看不出原因——所以必须留这个出口。
        清空后该任务回落到 `.env` 的厂商优先级链。
        """
        with self.session() as s:
            deleted = (
                s.query(ModelPreference)
                .filter_by(task_type=task_type)
                .delete(synchronize_session=False)
            )
            s.commit()
            return int(deleted)

    def set_model_preference(
        self,
        *,
        task_type: str,
        provider_id: str | None,
        model_name: str,
        params: dict[str, Any] | None = None,
        is_default: bool = True,
    ) -> ModelPreference:
        with self.session() as s:
            # 偏好不能指向不存在的厂商：否则它会变成「默认对话模型」，
            # 而真正生效的其实回落到 .env —— 界面上看着像选了、其实没选。
            if provider_id and s.get(ApiProvider, provider_id) is None:
                raise ValueError(f"厂商不存在：{provider_id}")
            # 先清除同类型的旧默认
            if is_default:
                s.query(ModelPreference).filter_by(task_type=task_type, is_default=True).update({"is_default": False})
            # 同一家厂商已经有偏好行就改那一行，别每次切换都插一条新行：
            # 行一多，「取第一条」的读法就永远拿不到真正的默认值（2026-11-22 实测）。
            same = (
                s.query(ModelPreference)
                .filter_by(task_type=task_type, provider_id=provider_id)
                .order_by(ModelPreference.created_at.desc())
                .first()
            )
            if same is not None:
                same.model_name = model_name
                same.params_json = json.dumps(params or {}, ensure_ascii=False)
                same.is_default = is_default
                s.commit()
                s.refresh(same)
                return same
            pref = ModelPreference(
                id=gen_id("pref"),
                task_type=task_type,
                provider_id=provider_id,
                model_name=model_name,
                params_json=json.dumps(params or {}, ensure_ascii=False),
                is_default=is_default,
            )
            s.add(pref)
            s.commit()
            s.refresh(pref)
            return pref

    # ---- VideoJob ----

    def create_video_job(
        self,
        *,
        project_id: str,
        shot_id: str,
        provider: str,
        model: str,
        prompt: str,
        params: dict[str, Any] | None = None,
        version_id: str | None = None,
        cost_estimate: float | None = None,
    ) -> VideoJob:
        with self.session() as s:
            j = VideoJob(
                id=gen_id("vjob"),
                project_id=project_id,
                version_id=version_id,
                shot_id=shot_id,
                provider=provider,
                model=model,
                prompt=prompt,
                params_json=json.dumps(params or {}, ensure_ascii=False),
                cost_estimate=cost_estimate,
            )
            s.add(j)
            s.commit()
            s.refresh(j)
            return j

    def get_video_job(self, job_id: str) -> VideoJob | None:
        with self.session() as s:
            return s.get(VideoJob, job_id)

    def list_video_jobs(self, project_id: str) -> list[VideoJob]:
        with self.session() as s:
            return (
                s.query(VideoJob)
                .filter_by(project_id=project_id)
                .order_by(VideoJob.created_at.desc())
                .all()
            )

    def video_history_evidence(self, project_id: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """列出现存记录；空记录或本地任务均不能证明历史上未发生远端提交。"""
        limit = max(1, min(limit, 100))
        offset = max(0, offset)
        def timestamp(value: datetime) -> str:
            return value.isoformat() if value.tzinfo is not None else value.isoformat() + "Z"
        with self.session() as session:
            approvals = (session.query(PendingApproval).filter_by(project_id=project_id)
                         .order_by(PendingApproval.created_at.desc(), PendingApproval.id.desc()).offset(offset).limit(limit + 1).all())
            versions = (session.query(VideoVersion).filter_by(project_id=project_id)
                        .order_by(VideoVersion.created_at.desc(), VideoVersion.id.desc()).offset(offset).limit(limit + 1).all())
            jobs = (session.query(VideoJob).filter_by(project_id=project_id)
                    .order_by(VideoJob.created_at.desc(), VideoJob.id.desc()).offset(offset).limit(limit + 1).all())
            return {
                "history_complete": False,
                "offset": offset, "limit": limit,
                "next_offset": offset + limit if any(len(rows) > limit for rows in (approvals, versions, jobs)) else None,
                "approvals": [{"id": row.id, "status": row.status,
                    "kind": "production" if row.note == "production" and not row.version_id
                            else "prompt" if row.version_id else "unknown",
                    "version_id": row.version_id or None, "created_at": timestamp(row.created_at)}
                    for row in approvals[:limit]],
                "versions": [{"id": row.id, "episode": row.episode,
                    "approved_shots": sum(1 for shot in (row.shots or []) if isinstance(shot, dict)
                                          and shot.get("prompt_status") == "approved"),
                    "created_at": timestamp(row.created_at)} for row in versions[:limit]],
                "jobs": [{"id": row.id, "status": row.status, "version_id": row.version_id,
                    "submission_evidence": "provider_id_recorded" if row.external_task_id
                        else "submission_unknown" if row.status == "submission_unknown"
                        else "local_record_only", "created_at": timestamp(row.created_at)}
                    for row in jobs[:limit]],
                "truncated": {"approvals": len(approvals) > limit,
                              "versions": len(versions) > limit, "jobs": len(jobs) > limit},
            }

    def recover_unknown_video_job(self, job_id: str, external_task_id: str) -> bool:
        """仅一次绑定用户核对的厂商任务号；并发恢复不能覆盖彼此。"""
        with self.session() as s:
            updated = (s.query(VideoJob)
                       .filter(VideoJob.id == job_id, VideoJob.status == "submission_unknown")
                       .update({"external_task_id": external_task_id, "status": "queued",
                                "error_message": None}, synchronize_session=False))
            s.commit()
            return updated == 1

    def release_unknown_video_job(self, job_id: str) -> bool:
        """用户核对后解除占位；状态与 claim 在同一事务中修改。"""
        with self.session() as s:
            updated = (s.query(VideoJob)
                       .filter(VideoJob.id == job_id, VideoJob.status == "submission_unknown")
                       .update({"status": "failed", "error_message": "用户已核对并解除占位"},
                               synchronize_session=False))
            if updated:
                s.query(VideoJobClaim).filter_by(task_id=job_id).delete(synchronize_session=False)
            s.commit()
            return updated == 1

    def list_unfinished_video_jobs(self, limit: int = 200) -> list[VideoJob]:
        """还没到终态的任务（供启动时接管孤儿任务，见 app/video/sweeper.py）。

        这些状态在数据库里都表示「还在跑」，但进程一旦重启，内存里的轮询线程
        就没了——数据库会永远停在 `generating`，用户看到的是「卡住了」。
        """
        with self.session() as s:
            return (
                s.query(VideoJob)
                .filter(VideoJob.status.in_(("pending", "submitting", "queued", "generating")))
                .order_by(VideoJob.created_at.asc())
                .limit(limit)
                .all()
            )

    def find_active_video_job(self, project_id: str, shot_id: str) -> VideoJob | None:
        """同一镜头当前还在途中的任务（提交幂等用）。

        重复提交同一个镜头会重复计费——模型工具重试、用户连点两下、批次重跑都会撞上。
        提交前先查这个：命中就复用既有任务，不再新建。

        只看「在途」不看历史：上一版已经出片的镜头再次提交是合法的「重出片」
        （`rerun_video` 走这条），不能被这里挡住。
        """
        if not project_id or not shot_id:
            return None
        with self.session() as s:
            return (
                s.query(VideoJob)
                .filter(
                    VideoJob.project_id == project_id,
                    VideoJob.shot_id == shot_id,
                    VideoJob.status.in_(ACTIVE_VIDEO_JOB_STATUSES),
                )
                .order_by(VideoJob.created_at.desc())
                .first()
            )

    # ---- 出片意图 claim（幂等占位，见 VideoJobClaim）----

    @staticmethod
    def video_claim_key(project_id: str, shot_id: str, intent: dict[str, Any]) -> str:
        """对「同一镜头的同一意图」算稳定 key。

        intent 里只放**影响产出**的字段（prompt / provider / model / 时长、分辨率、
        画幅、首尾帧、参考图/音频）。不放自动接力的 reference_videos——那部分
        随上一镜出片进度变化，不是用户意图。

        params 里的空值（None / 空串 / 空表）一律按「没提」处理——
        「没传」和「传了空」是同一件事，归一化放在这里，所有调用方共用一条规则。
        """
        norm = dict(intent)
        params = norm.get("params")
        if isinstance(params, dict):
            norm["params"] = {
                k: v for k, v in params.items()
                if not (v is None or v == "" or v == [] or v == {})
            }
        payload = json.dumps(norm, sort_keys=True, ensure_ascii=False, default=str)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
        return f"{project_id}:{shot_id}:{digest}"

    def claim_video_job(self, key: str, *, project_id: str, shot_id: str) -> tuple[str, str | None]:
        """原子占位（compare-and-swap）。返回 (结果, task_id)：

        - ``("claimed", None)``   —— 占到锁。调用方负责建任务，然后
          `finish_video_claim(key, task_id)` 落定。
        - ``("replay", task_id)`` —— 同意图已有在途 claim：
          * task_id 非空 → 任务已建好且仍在途，直接复用它（不新建、不重投）；
          * task_id 为空 → 上一轮死在「claim 了但还没建任务」的缝里（10 分钟内），
            或此刻正有并发请求在建档。**报错停止**——宁可让用户明确重提，
            也不能把同一意图投两次（= 重复计费）。

        两种「claim 已失效」的情况在本方法内就地清理并按 `claimed` 重新占位，
        调用方不需要区分崩溃轮/正常轮：
        - claim 指向的任务已到终态（释放钩子没跑成的残留）；
        - claim 无任务且超过 10 分钟（进程死在缝里，不会再有回调来释放）。

        为什么这样切：`create_video_job` 与队列投递之间有窗口，进程死在缝里会留下
        永远 pending 的僵尸任务。claim 把占位提到建任务之前，配合 update_video_job
        的终态释放钩子，正常轮、崩溃轮、并发轮都有唯一出口。
        """
        stale_after = 600.0
        with self.session() as s:
            existing = s.get(VideoJobClaim, key)
            if existing is not None:
                if existing.task_id:
                    job = s.get(VideoJob, existing.task_id)
                    if job is not None and job.status in ACTIVE_VIDEO_JOB_STATUSES:
                        return ("replay", existing.task_id)
                    s.delete(existing)  # 残留：任务已终态或被删
                    s.commit()
                elif (_utcnow_naive() - existing.created_at).total_seconds() < stale_after:
                    return ("replay", None)  # 缝里/并发窗口，拒绝重放
                else:
                    s.delete(existing)  # 崩溃遗留的空 claim
                    s.commit()
            s.add(VideoJobClaim(key=key, project_id=project_id, shot_id=shot_id))
            try:
                s.commit()
            except IntegrityError:
                # 并发下别人先占到了：回滚后读对方的，按 replay 处理。
                s.rollback()
                other = s.get(VideoJobClaim, key)
                if other is None:
                    raise
                return ("replay", other.task_id)
            return ("claimed", None)

    def finish_video_claim(self, key: str, task_id: str) -> None:
        """claim 落定：记上任务 id，之后的同意图重放直接复用这个任务。"""
        with self.session() as s:
            c = s.get(VideoJobClaim, key)
            if c is not None:
                c.task_id = task_id
                s.commit()

    def release_video_claim(self, key: str) -> None:
        """释放占位：同一镜头的下一轮出片意图不再被挡住。"""
        with self.session() as s:
            c = s.get(VideoJobClaim, key)
            if c is not None:
                s.delete(c)
                s.commit()

    def find_video_claim(self, key: str) -> VideoJobClaim | None:
        with self.session() as s:
            return s.get(VideoJobClaim, key)

    def update_video_job(self, job_id: str, **fields: Any) -> VideoJob | None:
        """更新任务字段；**任务进入终态时自动释放对应的出片 claim**。

        释放放在这里而不是各个调用点（队列回写 / 取消 / 巡检判失败 / 质检），
        是因为 claim 泄漏的后果不对称：不释放 = 同一意图永远被挡住，
        用户重提只会拿到「还在跑」；而这里一处收口，所有终态路径全覆盖。
        """
        with self.session() as s:
            j = s.get(VideoJob, job_id)
            if not j:
                return None
            prev_status = j.status
            for key, value in fields.items():
                if key == "params":
                    j.params_json = json.dumps(value, ensure_ascii=False)
                elif hasattr(j, key):
                    setattr(j, key, value)
            s.commit()
            s.refresh(j)
            new_status = j.status
            if new_status != prev_status and new_status in VIDEO_JOB_TERMINAL_STATUSES:
                c = s.query(VideoJobClaim).filter_by(task_id=job_id).first()
                if c is not None:
                    s.delete(c)
                    s.commit()
            return j

    # ---- VideoVersion ----

    def create_video_version(
        self,
        *,
        project_id: str,
        shots: list[dict[str, Any]],
        style_guide: dict[str, Any] | None = None,
        source_type: str = "agent",
        label: str | None = None,
        notes: str | None = None,
        parent_version_id: str | None = None,
        set_current: bool = True,
        episode: int | None = None,
    ) -> VideoVersion:
        with self.session() as s:
            v = VideoVersion(
                id=gen_id("vver"),
                project_id=project_id,
                parent_version_id=parent_version_id,
                source_type=source_type,
                label=label,
                notes=notes,
                episode=episode,
                shots_json=json.dumps(shots, ensure_ascii=False),
                style_guide_json=json.dumps(style_guide or {}, ensure_ascii=False),
            )
            s.add(v)
            if set_current:
                db_proj = s.query(Project).filter_by(id=project_id).first()
                if db_proj:
                    db_proj.current_video_version_id = v.id
                    db_proj.updated_at = _now()
            s.commit()
            s.refresh(v)
            return v

    def get_video_version(self, version_id: str) -> VideoVersion | None:
        with self.session() as s:
            return s.get(VideoVersion, version_id)

    def list_video_versions(self, project_id: str, episode: int | None = None) -> list[VideoVersion]:
        with self.session() as s:
            q = s.query(VideoVersion).filter_by(project_id=project_id)
            if episode is not None:
                q = q.filter(VideoVersion.episode == episode)
            return q.order_by(VideoVersion.created_at.desc()).all()

    def latest_video_version(self, project: Project, episode: int | None = None) -> VideoVersion | None:
        """取最新镜头方案：指定集时只认该集版本；没有该集版本才退回旧的整片版本。"""
        versions = sorted(self.list_video_versions(project.id), key=lambda v: v.created_at)
        if episode is not None:
            exact = [v for v in versions if getattr(v, "episode", None) == episode]
            if exact:
                return exact[-1]
            if any(getattr(v, "episode", None) is not None for v in versions):
                return None
        return versions[-1] if versions else None

    def set_video_version_milestone(self, version_id: str, milestone: str | None) -> VideoVersion | None:
        with self.session() as s:
            v = s.get(VideoVersion, version_id)
            if not v:
                return None
            v.milestone = milestone
            s.commit()
            s.refresh(v)
            return v

    def ensure_default_conversation(self, project_id: str) -> Conversation:
        """项目没有对话时自动建一个「默认对话」，保证任何项目都能直接开聊。"""
        with self.session() as s:
            existing = (
                s.query(Conversation)
                .filter_by(project_id=project_id)
                .order_by(Conversation.created_at.asc())
                .first()
            )
            if existing:
                return existing
        return self.create_conversation(project_id, title="默认对话")

    # ---- SubAgentTask ----

    def save_subagent_task(self, task: dict[str, Any]) -> None:
        """按 task_id upsert 一条后台任务快照（由 SubAgentRunner 在起止时刻调用）。"""
        with self.session() as s:
            row = s.get(SubAgentTaskRow, task["id"])
            if row is None:
                row = SubAgentTaskRow(id=task["id"])
                s.add(row)
            row.name = task.get("name", "")
            row.status = task.get("status", "pending")
            row.project_id = task.get("project_id", "")
            row.steps_json = json.dumps(task.get("steps") or [], ensure_ascii=False)
            row.result = task.get("result")
            row.artifacts_json = json.dumps(task.get("artifacts") or {}, ensure_ascii=False)
            created = _as_datetime(task.get("created_at"))
            if created is not None:
                row.created_at = created
            row.finished_at = _as_datetime(task.get("finished_at"))
            s.commit()

    def get_subagent_task(self, task_id: str) -> dict[str, Any] | None:
        with self.session() as s:
            row = s.get(SubAgentTaskRow, task_id)
            return _subagent_task_dict(row) if row else None

    def list_subagent_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        """按创建时间倒序返回历史任务（含进行中的快照）。"""
        with self.session() as s:
            rows = (
                s.query(SubAgentTaskRow)
                .order_by(desc(SubAgentTaskRow.created_at))
                .limit(limit)
                .all()
            )
            return [_subagent_task_dict(r) for r in rows]


def _subagent_task_dict(row: SubAgentTaskRow) -> dict[str, Any]:
    """把落库的任务行还原成 API / 前端使用的形状。"""
    return {
        "id": row.id,
        "name": row.name,
        "status": row.status,
        "project_id": row.project_id or "",
        "steps": _json_load(row.steps_json, []),
        "result": row.result,
        "artifacts": _json_load(row.artifacts_json, {}),
        "created_at": row.created_at.isoformat(),
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }
