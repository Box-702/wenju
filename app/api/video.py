# =====================================================================
# video.py —— 视频制作（Provider / 模型偏好 / 视频版本 / 生成任务）
#
# 覆盖三块：
#   - Provider 配置（LLM / 视频 / 图片的 key 与端点，存 DB）
#   - 模型偏好（为某类任务指定默认 provider + model）
#   - 视频版本快照与生成任务（提交 → 轮询 → 状态回调写回 DB）
# =====================================================================

from __future__ import annotations

import difflib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from ..crew.dramaturgy import refresh_prompt_audits

from . import common, deps
from .schemas import (
    ModelPreferenceSet,
    ProviderCreate,
    ProviderUpdate,
    VideoPromptBulkReview,
    VideoPromptReview,
    VideoJobCreate,
    VideoVersionCreate,
)

log = logging.getLogger(__name__)

router = APIRouter()


def _prompt_summary(shots: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总一个视频版本里的 Prompt 审阅状态。"""
    prompts = [
        shot for shot in shots
        if isinstance(shot, dict) and shot.get("video_prompt")
    ]
    statuses = [shot.get("prompt_status") or "needs_review" for shot in prompts]
    approved = sum(status == "approved" for status in statuses)
    needs_revision = sum(status == "needs_revision" for status in statuses)
    pending = len(prompts) - approved
    if not prompts:
        review_status = "empty"
    elif approved == len(prompts):
        review_status = "approved"
    elif approved == 0 and needs_revision == len(prompts):
        review_status = "needs_revision"
    elif approved == 0 and needs_revision == 0:
        review_status = "needs_review"
    else:
        review_status = "mixed"
    return {
        "prompt_count": len(prompts),
        "approved_count": approved,
        "pending_count": pending,
        "needs_revision_count": needs_revision,
        "review_status": review_status,
    }


def _shot_from_version(version: Any, shot_id: str) -> dict[str, Any] | None:
    return next(
        (
            shot for shot in version.shots
            if isinstance(shot, dict) and shot.get("id") == shot_id
        ),
        None,
    )


# ---------- Provider 管理 ----------


def _reset_video_provider_cache() -> None:
    """厂商配置（key/base_url/model 偏好）变更后清掉视频 Provider 实例缓存。

    chat 侧有 deps.reset_llm() 热生效（D-24），video 侧此前没有对等机制：
    get_provider 复用已缓存实例、只在 key 为空时补 key，改过 key 不重启
    就继续拿旧 key 出片。实例是按需重建的、无长连接，清空无副作用。
    """
    try:
        from ..video import get_registry

        get_registry().reset()
    except Exception:  # noqa: BLE001  缓存清理失败不该让配置保存本身失败
        log.warning("视频 Provider 实例缓存清理失败（改 key 后可能要重启才生效）", exc_info=True)


@router.post("/providers")
def create_provider(payload: ProviderCreate) -> dict[str, Any]:
    """添加一个新的 API Provider。"""
    p = deps.store().create_api_provider(
        kind=payload.kind,
        name=payload.name,
        label=payload.label,
        base_url=payload.base_url,
        api_key=payload.api_key,
        config=payload.config,
        enabled=payload.enabled,
    )
    deps.reset_llm()
    _reset_video_provider_cache()
    return {"id": p.id, "name": p.name, "label": p.label, "kind": p.kind}


@router.get("/providers")
def list_providers(kind: str | None = None) -> list[dict[str, Any]]:
    """列出所有 API Providers（不返回 key，只给 configured 标记）。"""
    return [
        {
            "id": r.id,
            "kind": r.kind,
            "name": r.name,
            "label": r.label,
            "base_url": r.base_url,
            "configured": bool(r.api_key),
            "enabled": r.enabled,
            "config": r.config,
            "created_at": r.created_at.isoformat(),
        }
        for r in deps.store().list_api_providers(kind=kind)
    ]


@router.get("/providers/specs")
def provider_specs() -> list[dict[str, Any]]:
    """内置厂商目录（D-42）：设置页的「选厂商 → 填 key → 发现」一步流的数据源。

    必须在 `/providers/{provider_id}` 之前注册——不然 "specs" 会被当成 id 匹配掉。
    只含 OpenAI 兼容协议的对话厂商（cogview 是生图专用、minimax 的对话走
    同一把视频 key 意义不大，都不进目录）。
    """
    from ..llm.providers import get_provider_spec

    catalog = ["deepseek", "zhipu", "qwen", "moonshot", "xiaomi", "doubao",
               "anthropic", "openai"]
    out = []
    for name in catalog:
        spec = get_provider_spec(name)
        if spec is None:
            continue
        out.append({
            "name": spec.name,
            "label": spec.label,
            "base_url": spec.default_base_url,
            "docs": spec.docs,
            "env_key": spec.env_key,
            "chat_models": list(spec.chat_models),
        })
    return out


class ProbeRequest(BaseModel):
    """不建行、直接拿表单里的 base_url + key 问厂商。"""

    base_url: str = Field(min_length=1)
    api_key: str = Field(min_length=1)


@router.post("/providers/probe")
async def probe_provider(payload: ProbeRequest) -> dict[str, Any]:
    """「填 key 就能看有什么模型」：拿未保存的 base_url/key 真打一次 /models。

    这是 D-42 一步流的核心——原来必须先建厂商行才能「发现模型」，
    用户要在两个界面之间来回；现在目录里点厂商、贴 key，模型清单当场出来。
    失败时 error 是人话（_probe 的 401/403 等语义直接透传）。
    """
    ok, detail, models = _probe_openai_compatible(payload.base_url, payload.api_key)
    out: dict[str, Any] = {"ok": ok, "detail": detail}
    if models:
        out["models"] = models
    if not ok:
        out["error"] = detail
    return out


@router.get("/providers/{provider_id}")
def get_provider(provider_id: str) -> dict[str, Any]:
    """获取 Provider 详情。"""
    p = deps.store().get_api_provider(provider_id)
    if not p:
        raise HTTPException(404, "Provider 不存在")
    return {
        "id": p.id,
        "kind": p.kind,
        "name": p.name,
        "label": p.label,
        "base_url": p.base_url,
        "configured": bool(p.api_key),
        "enabled": p.enabled,
        "config": p.config,
        "created_at": p.created_at.isoformat(),
        "updated_at": p.updated_at.isoformat(),
    }


@router.patch("/providers/{provider_id}")
def update_provider(provider_id: str, payload: ProviderUpdate) -> dict[str, Any]:
    """更新 Provider 配置。"""
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    p = deps.store().update_api_provider(provider_id, **fields)
    if not p:
        raise HTTPException(404, "Provider 不存在")
    deps.reset_llm()
    _reset_video_provider_cache()
    return {"id": p.id, "ok": True}


@router.delete("/providers/{provider_id}")
def delete_provider(provider_id: str) -> dict[str, Any]:
    """删除 Provider。"""
    if not deps.store().delete_api_provider(provider_id):
        raise HTTPException(404, "Provider 不存在")
    deps.reset_llm()
    _reset_video_provider_cache()
    return {"ok": True}


def _probe_openai_compatible(base_url: str, api_key: str, model: str = "") -> tuple[bool, str, list[str]]:
    """真的打一次厂商接口（OpenAI 兼容协议）。

    返回 (成功?, 说明, 模型名列表)。失败时说明是人话，直接给用户看。
    """
    import json as _json
    from urllib.error import HTTPError, URLError
    from urllib.request import Request as _Request, urlopen as _urlopen

    base = (base_url or "").rstrip("/")
    if not base:
        return False, "没有填 Base URL", []
    if not api_key:
        return False, "没有配置 API Key", []

    def _get(path: str) -> tuple[int, str]:
        req = _Request(base + path, headers={"Authorization": f"Bearer {api_key}"})
        try:
            with _urlopen(req, timeout=15) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except URLError as e:
            return 0, str(getattr(e, "reason", e))
        except Exception as e:  # noqa: BLE001
            return 0, str(e)

    status, body = _get("/models")
    if status == 200:
        try:
            data = _json.loads(body)
            names = [m.get("id", "") for m in (data.get("data") or []) if m.get("id")]
            # 不截断：BYOK 的本意是「厂商有什么 → 用户勾什么」，只给前 12 个
            # 等于替用户做了他没要求的筛选（厂商清单本来就是按新→旧排的）。
            return True, f"连接成功，厂商返回 {len(names)} 个模型", names
        except Exception:  # noqa: BLE001
            return True, "连接成功", []
    if status in (401, 403):
        return False, "Key 被拒绝（401/403）：key 不对、已过期，或没开通这个模型", []
    if status in (404, 405):
        # 不支持 /models：退一步，用最小的 chat 请求探一次
        payload = _json.dumps({
            "model": model or "gpt-4o-mini",
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
        }).encode("utf-8")
        req = _Request(
            base + "/chat/completions",
            data=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        try:
            with _urlopen(req, timeout=20) as r:
                if r.status == 200:
                    return True, "连接成功（该厂商不支持 /models，用最小请求验证）", []
                return False, f"连接失败：HTTP {r.status}", []
        except HTTPError as e:
            code = e.code
            if code in (401, 403):
                return False, "Key 被拒绝（401/403）：key 不对、已过期，或没开通这个模型", []
            detail = e.read().decode("utf-8", "replace")[:160]
            return False, f"连接失败：HTTP {code} {detail}", []
        except URLError as e:
            return False, f"连不上：{getattr(e, 'reason', e)}", []
        except Exception as e:  # noqa: BLE001
            return False, f"连接失败：{e}", []
    if status == 0:
        return False, f"连不上：{body[:120]}", []
    return False, f"连接失败：HTTP {status} {body[:120]}", []


@router.post("/providers/{provider_id}/test")
async def test_provider(provider_id: str) -> dict[str, Any]:
    """测试 Provider 连接：**真的打一次厂商接口**，不是只看 key 有没有填。"""
    p = deps.store().get_api_provider(provider_id)
    if not p:
        raise HTTPException(404, "Provider 不存在")
    if p.kind == "video":
        from ..video import get_registry

        provider = get_registry().get_provider(p.name, api_key=p.api_key, base_url=p.base_url)
        if not provider:
            return {"ok": False, "error": f"未找到视频 Provider: {p.name}"}
        if not p.api_key:
            return {"ok": False, "error": "未配置 API Key"}
        # MiniMax 没有通用探活接口，只能到这里为止——如实说，别假装测过了。
        return {
            "ok": True,
            "provider": p.name,
            "label": provider.label,
            "detail": "视频厂商没有统一的探活接口，这里只校验了 key 已配置与厂商可解析；"
                      "真实可用性要等出片时才知道",
        }

    model = str((p.config or {}).get("model") or "")
    ok, detail, models = _probe_openai_compatible(p.base_url, p.api_key, model)
    out: dict[str, Any] = {
        "ok": ok,
        "provider": p.name,
        "label": p.label,
        "detail": detail,
    }
    if models:
        out["models"] = models
    if not ok:
        out["error"] = detail
    return out


# ---------- 模型偏好 ----------


@router.get("/models/preferences")
def list_preferences() -> list[dict[str, Any]]:
    """列出所有模型偏好设置。"""
    return [
        {
            "id": p.id,
            "task_type": p.task_type,
            "provider_id": p.provider_id,
            "model_name": p.model_name,
            "params": p.params,
            "is_default": p.is_default,
        }
        for p in deps.store().list_model_preferences()
    ]


@router.put("/models/preferences")
def set_preference(payload: ModelPreferenceSet) -> dict[str, Any]:
    """设置模型偏好。"""
    try:
        pref = deps.store().set_model_preference(
            task_type=payload.task_type,
            provider_id=payload.provider_id,
            model_name=payload.model_name,
            params=payload.params,
            is_default=payload.is_default,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    deps.reset_llm()
    return {"id": pref.id, "task_type": pref.task_type, "ok": True}


@router.delete("/models/preferences/{task_type}")
def clear_preference(task_type: str) -> dict[str, Any]:
    """清除某类任务的模型偏好，回落到 .env 的厂商优先级链。

    存在的理由：模型偏好（界面上选的）优先级高于 `.env`，一旦选过就一直生效。
    用户改了 `.env` 里的模型名却不生效时，没有这个出口只能删库。
    """
    removed = deps.store().clear_model_preference(task_type)
    deps.reset_llm()
    return {"task_type": task_type, "removed": removed, "ok": True}


@router.get("/models/available")
def available_models() -> dict[str, Any]:
    """列出所有可用的模型 Provider（按 kind 分组）。"""
    llm_providers: list[dict[str, Any]] = []
    video_providers: list[dict[str, Any]] = []
    for p in deps.store().list_api_providers():
        info = {
            "id": p.id,
            "name": p.name,
            "label": p.label,
            "configured": bool(p.api_key),
            "enabled": p.enabled,
        }
        if p.kind == "llm":
            llm_providers.append(info)
        elif p.kind == "video":
            video_providers.append(info)
    return {"llm": llm_providers, "video": video_providers}


# ---------- 视频版本 ----------


@router.post("/projects/{project_id}/video-versions")
def create_video_version(project_id: str, payload: VideoVersionCreate) -> dict[str, Any]:
    """创建视频版本快照。"""
    common.get_project(project_id)
    v = deps.store().create_video_version(
        project_id=project_id,
        shots=payload.shots,
        style_guide=payload.style_guide,
        source_type=payload.source_type,
        label=payload.label,
        notes=payload.notes,
        parent_version_id=payload.parent_version_id,
        episode=payload.episode,
    )
    return {"id": v.id, "project_id": project_id, "created_at": v.created_at.isoformat()}


@router.get("/projects/{project_id}/video/history-evidence")
def video_history_evidence(project_id: str, limit: int = Query(50, ge=1, le=100),
                           offset: int = Query(0, ge=0)) -> dict[str, object]:
    common.get_project(project_id)
    return deps.store().video_history_evidence(project_id, limit=limit, offset=offset)


@router.get("/projects/{project_id}/video-versions")
def list_video_versions(project_id: str, all: bool = False) -> list[dict[str, Any]]:
    """列出镜头方案版本：默认只给**当前集**（按集闸门）；all=true 看全历史。"""
    project = common.get_project(project_id)
    store = deps.store()
    active = store.get_active_episode(project_id)
    versions = [] if all else store.list_video_versions(project_id, episode=active)
    if not versions and not all:
        vv = store.latest_video_version(project, episode=active)
        versions = [vv] if vv is not None else []
    return [
        {
            "id": v.id,
            "parent_version_id": v.parent_version_id,
            "source_type": v.source_type,
            "label": v.label,
            "notes": v.notes,
            "milestone": v.milestone,
            "episode": getattr(v, "episode", None),
            "shot_count": len(v.shots),
            "current": v.id == project.current_video_version_id,
            "prompt_summary": _prompt_summary(v.shots),
            "created_at": v.created_at.isoformat(),
        }
        for v in deps.store().list_video_versions(project_id)
    ]


@router.get("/video-versions/{version_id}")
def get_video_version(version_id: str) -> dict[str, Any]:
    """获取视频版本详情（含完整镜头数据）。"""
    v = deps.store().get_video_version(version_id)
    if not v:
        raise HTTPException(404, "视频版本不存在")
    return {
        "id": v.id,
        "project_id": v.project_id,
        "parent_version_id": v.parent_version_id,
        "source_type": v.source_type,
        "label": v.label,
        "notes": v.notes,
        "milestone": v.milestone,
        "shots": v.shots,
        "style_guide": v.style_guide,
        "created_at": v.created_at.isoformat(),
    }


def _normalize_reference_assets(asset_ids: list[str] | None, project_id: str) -> list[str]:
    """校验用户挑的参考素材：必须是本作品的视频素材，且时长/帧率在服务商能收的范围内。

    返回通过校验的素材 id（去重、上限 3 条）。不合格的直接抛 400 —— 与其让用户
    提交后白跑一次生成，不如在保存提示词时就告诉他这段片子为什么不能用。
    """
    from ..media.probe import duration_seconds, video_fps
    from ..video.base import (
        REFERENCE_VIDEO_MAX_FPS,
        REFERENCE_VIDEO_MAX_SEC,
        REFERENCE_VIDEO_MIN_FPS,
        REFERENCE_VIDEO_MIN_SEC,
    )

    store = deps.store()
    cleaned: list[str] = []
    for raw in asset_ids or []:
        asset_id = str(raw or "").strip()
        if not asset_id or asset_id in cleaned:
            continue
        asset = store.get_asset(asset_id)
        if asset is None or asset.project_id != project_id:
            raise HTTPException(404, f"参考素材不存在：{asset_id}")
        if asset.kind != "video":
            raise HTTPException(400, f"参考素材《{asset.name or asset_id}》不是视频")
        data = getattr(asset, "content", None)
        if data:
            seconds = duration_seconds(bytes(data), asset.name or "")
            if seconds is not None and not (REFERENCE_VIDEO_MIN_SEC <= seconds <= REFERENCE_VIDEO_MAX_SEC):
                raise HTTPException(
                    400,
                    f"参考素材《{asset.name or asset_id}》时长 {seconds:.1f} 秒，"
                    f"视频模型只接受 {REFERENCE_VIDEO_MIN_SEC:.0f}–{REFERENCE_VIDEO_MAX_SEC:.0f} 秒的片段",
                )
            fps = video_fps(bytes(data), asset.name or "")
            if fps is not None and not (REFERENCE_VIDEO_MIN_FPS <= fps <= REFERENCE_VIDEO_MAX_FPS):
                raise HTTPException(
                    400,
                    f"参考素材《{asset.name or asset_id}》帧率 {fps:.1f} fps，"
                    f"视频模型只接受 {REFERENCE_VIDEO_MIN_FPS:.1f}–{REFERENCE_VIDEO_MAX_FPS:.0f} fps 的片段",
                )
        cleaned.append(asset_id)
        if len(cleaned) >= 3:
            break
    return cleaned


def _style_context(version: Any) -> str:
    """取版本风格指南里的全片风格段（camera_style）。

    审计「一镜多运镜」时要排除它——风格段描述的是整部片的运镜语法，
    每个镜头都会带一遍，不排除会把所有镜头都误判成一镜多运镜。
    """
    guide = getattr(version, "style_guide", None)
    if guide is None and isinstance(version, dict):
        guide = version.get("style_guide")
    camera_style = getattr(guide, "camera_style", None)
    if camera_style is None and isinstance(guide, dict):
        camera_style = guide.get("camera_style")
    return str(camera_style or "")


@router.put("/projects/{project_id}/video-versions/{version_id}/shots/{shot_id}/prompt")
def review_video_prompt(
    project_id: str,
    version_id: str,
    shot_id: str,
    payload: VideoPromptReview,
) -> dict[str, Any]:
    """保存一个镜头的提示词修改，生成新的可回滚视频版本。"""
    project = common.get_project(project_id)
    current = deps.store().get_video_version(version_id)
    if current is None or current.project_id != project_id:
        raise HTTPException(404, "视频版本不存在")

    shots = [dict(shot) for shot in current.shots if isinstance(shot, dict)]
    target = next((shot for shot in shots if shot.get("id") == shot_id), None)
    if target is None:
        raise HTTPException(404, "镜头不存在")

    # 组头的可提交提示词是折叠后的组提示词（与提交闸门同一口径，
    # app/video/service.py:unit_prompt）。前端展示/编辑的就是这一条，
    # 保存也必须写回同一个字段——写错字段的话，用户改的是 A、系统提交
    # 的是 B，等值校验会直接 409。
    prompt_field = "group_prompt" if target.get("group_prompt") else "video_prompt"
    target[prompt_field] = payload.prompt.strip()
    target["prompt_status"] = (
        "approved" if payload.decision == "approve" else
        "needs_revision" if payload.decision == "needs_revision" else
        "needs_review"
    )
    target["prompt_review_note"] = payload.note.strip()
    if payload.reference_asset_ids is not None:
        target["reference_asset_ids"] = _normalize_reference_assets(payload.reference_asset_ids, project_id)

    # 工作台片段编辑器（2026-11-20）：结构化参数 None=不动，给了就替换。
    # 时长/开口时刻是提交时的权威值（_unit_of 按成员 duration_sec 求和、
    # submit 用显式 > 导演 > 节奏默认），改了就改这份，不必动提示词正文。
    params_changed: list[str] = []
    if payload.duration_sec is not None and float(payload.duration_sec) != float(target.get("duration_sec") or 0):
        target["duration_sec"] = float(payload.duration_sec)
        params_changed.append("duration_sec")
    if payload.shot_type is not None and payload.shot_type != target.get("shot_type"):
        target["shot_type"] = payload.shot_type
        params_changed.append("shot_type")
    if payload.camera is not None:
        cam_dump = payload.camera.model_dump()
        if cam_dump != (target.get("camera") or {}):
            target["camera"] = cam_dump
            params_changed.append("camera")
    if payload.dialogue_at is not None and float(payload.dialogue_at) != float(target.get("dialogue_at") or 0):
        target["dialogue_at"] = float(payload.dialogue_at)
        params_changed.append("dialogue_at")

    # 改了组内任一台机位的时长，组提示词里「镜头N（X秒）」的秒数就过期了
    # （那是 DP 折叠时按成员时长代码算的）。API 层拿不到各机位的锚/正文片段，
    # 无法在这里重折叠——把组头打回待审，让「重新生成提示词」走 DP 重算秒数，
    # 绝不让用户拿着对不上秒数的提示词去批准出片。
    group_refold = ""
    if "duration_sec" in params_changed and target.get("group_id"):
        for s in shots:
            if (isinstance(s, dict) and s.get("group_id") == target.get("group_id")
                    and str(s.get("scene_id") or "") == str(target.get("scene_id") or "")):
                s["prompt_status"] = "needs_review"
        group_refold = (
            "该镜头属于镜头组，改时长后整组提示词的秒数需重新生成（组内机位已打回待审）"
        )

    # 人工改完 prompt 后重跑确定性审计，结论随新版本落库（出厂前双重审计的人工侧）。
    # 传入风格指南的 camera_style，排除「本镜没有的运镜」——风格段每个镜头都带一遍。
    # 传 script 让审计拿真实角色名/地点名校对（越轴、场景锚串场）。
    sv = deps.store().latest_version(project)
    refresh_prompt_audits(shots, style_context=_style_context(current),
                          script=sv.script if sv is not None else None)

    labels = {
        "approve": "修改提示词",
        "needs_revision": "修改提示词",
        "save": "修改提示词",
    }
    label = labels[payload.decision]
    if params_changed:
        label += "·改参数"
    version = deps.store().create_video_version(
        project_id=project_id,
        shots=shots,
        style_guide=current.style_guide,
        source_type="manual",
        label=label,
        notes=payload.note.strip() or None,
        parent_version_id=current.id,
        episode=current.episode,
    )
    approved = sum(1 for shot in shots if shot.get("prompt_status") == "approved")
    needs_review = sum(
        1 for shot in shots
        if shot.get("video_prompt") and shot.get("prompt_status") != "approved"
    )
    return {
        "version_id": version.id,
        "shot_id": shot_id,
        "prompt_field": prompt_field,
        "prompt_status": target["prompt_status"],
        "approved_count": approved,
        "needs_review_count": needs_review,
        "params_changed": params_changed,
        "group_refold_note": group_refold,
    }


@router.post("/projects/{project_id}/video-versions/{version_id}/prompts/review")
def bulk_review_video_prompts(
    project_id: str,
    version_id: str,
    payload: VideoPromptBulkReview,
) -> dict[str, Any]:
    """批量审阅多个镜头的 Prompt，并生成新的可回滚视频版本。"""
    project = common.get_project(project_id)
    current = deps.store().get_video_version(version_id)
    if current is None or current.project_id != project_id:
        raise HTTPException(404, "视频版本不存在")

    requested_ids = list(dict.fromkeys(payload.shot_ids))
    shots = [dict(shot) for shot in current.shots if isinstance(shot, dict)]
    targets = [
        shot for shot in shots
        if shot.get("id") in requested_ids and shot.get("video_prompt")
    ]
    if not targets:
        raise HTTPException(400, "选中的镜头没有可审阅的 Prompt")

    status = "approved" if payload.decision == "approve" else "needs_revision"
    for shot in targets:
        shot["prompt_status"] = status
        shot["prompt_review_note"] = payload.note.strip()
    # 批量决策不改 prompt 内容，但也要把全部镜头的审计结论刷新到同一基线。
    sv = deps.store().latest_version(project)
    refresh_prompt_audits(shots, style_context=_style_context(current),
                          script=sv.script if sv is not None else None)

    labels = {
        "approve": "批量修改提示词",
        "needs_revision": "批量修改提示词",
    }
    version = deps.store().create_video_version(
        project_id=project_id,
        shots=shots,
        style_guide=current.style_guide,
        source_type="manual",
        label=labels[payload.decision],
        notes=payload.note.strip() or None,
        parent_version_id=current.id,
        episode=current.episode,
    )
    summary = _prompt_summary(shots)
    return {
        "version_id": version.id,
        "reviewed_shot_ids": [shot["id"] for shot in targets],
        "reviewed_count": len(targets),
        **summary,
    }


@router.get(
    "/projects/{project_id}/video-versions/{version_id}/shots/{shot_id}/prompt-history"
)
def video_prompt_history(
    project_id: str,
    version_id: str,
    shot_id: str,
) -> dict[str, Any]:
    """沿视频版本父链返回一个镜头的提示词修改历史与逐次差异。"""
    common.get_project(project_id)
    current = deps.store().get_video_version(version_id)
    if current is None or current.project_id != project_id:
        raise HTTPException(404, "视频版本不存在")

    def _history_prompt(s: Any) -> str:
        """与编辑器同口径：组头看折叠后的 group_prompt，单镜看 video_prompt。"""
        if not isinstance(s, dict):
            return ""
        return str(s.get("group_prompt") or s.get("video_prompt") or "")

    history: list[dict[str, Any]] = []
    version = current
    seen: set[str] = set()
    while version and version.id not in seen:
        seen.add(version.id)
        shot = _shot_from_version(version, shot_id)
        shot_prompt = _history_prompt(shot)
        if shot is not None and shot_prompt:
            parent = (
                deps.store().get_video_version(version.parent_version_id)
                if version.parent_version_id
                else None
            )
            previous_shot = _shot_from_version(parent, shot_id) if parent else None
            previous_prompt = _history_prompt(previous_shot)
            diff_lines = list(
                difflib.unified_diff(
                    previous_prompt.splitlines(),
                    shot_prompt.splitlines(),
                    fromfile="上一版本",
                    tofile="当前版本",
                    lineterm="",
                )
            )
            history.append(
                {
                    "version_id": version.id,
                    "parent_version_id": version.parent_version_id,
                    "label": version.label,
                    "source_type": version.source_type,
                    "created_at": version.created_at.isoformat(),
                    "prompt": shot_prompt,
                    "prompt_status": shot.get("prompt_status") or "needs_review",
                    "prompt_review_note": shot.get("prompt_review_note") or "",
                    "previous_prompt": previous_prompt,
                    "prompt_changed": previous_prompt != shot_prompt,
                    "diff": diff_lines,
                }
            )
        version = (
            deps.store().get_video_version(version.parent_version_id)
            if version.parent_version_id
            else None
        )

    if not history:
        raise HTTPException(404, "镜头不存在或没有修改历史")
    return {"shot_id": shot_id, "version_id": version_id, "history": history}


@router.get("/video-versions/{version_id}/export-prompt-pack")
def export_prompt_pack(version_id: str, fmt: str = "md") -> Response:
    """导出提示词包（POSITIONING P0）。

    fmt=md    人读的一份：分镜字段 + 逐字提示词 + 一致性约束 + 首帧图提示词
    fmt=json  工具读的一份（同一个结构的 JSON）
    fmt=jianying  剪映草稿（draft_content.json 的内容 + 素材清单）
    """
    from ..domain import StyleGuide
    from ..pipeline.prompt_pack import (
        build_prompt_pack,
        render_jianying,
        render_json,
        render_markdown,
    )

    store = deps.store()
    v = store.get_video_version(version_id)
    if not v:
        raise HTTPException(404, "视频版本不存在")
    fmt = (fmt or "md").lower()
    if fmt not in ("md", "json", "jianying"):
        raise HTTPException(400, "提示词包只支持 md / json / jianying")

    project = store.get_project(v.project_id)
    style_raw = store.get_video_style(v.project_id) or {}
    guide = StyleGuide.model_validate(style_raw) if style_raw else None
    pack = build_prompt_pack(
        list(v.shots or []), guide,
        project_title=(project.title if project else ""),
        visual_style=str(style_raw.get("visual_style") or ""),
    )

    if fmt == "md":
        data = render_markdown(pack).encode("utf-8")
        ext, mime = ".md", "text/markdown; charset=utf-8"
    elif fmt == "json":
        data = render_json(pack).encode("utf-8")
        ext, mime = ".json", "application/json; charset=utf-8"
    else:
        data = json.dumps(render_jianying(pack), ensure_ascii=False, indent=2).encode("utf-8")
        ext, mime = ".json", "application/json; charset=utf-8"

    base = f"提示词包_{(project.title if project else v.id)}_{version_id}"
    headers = common.content_disposition(base + ext)

    ws = common.workspace()
    if ws.configured and project is not None:
        try:
            ws.save_export(project.title, base, data, ext)
        except Exception:  # noqa: BLE001
            pass
    return Response(content=data, media_type=mime, headers=headers)


@router.post("/video-versions/{version_id}/milestone")
def set_video_milestone(version_id: str, milestone: str | None = None) -> dict[str, Any]:
    """设置视频版本里程碑。"""
    v = deps.store().set_video_version_milestone(version_id, milestone)
    if not v:
        raise HTTPException(404, "视频版本不存在")
    return {"id": v.id, "milestone": v.milestone}


# ---------- 视频生成任务 ----------
#
# 提交 / 幂等 / 意图指纹 / 参考回填 / 批次推进等业务逻辑已下沉到
# app/video/service.py（2026-11-11：修复 video/sweeper、chat/tools 反向
# import api 层的分层违规）。这里按旧名字再导出——路由、既有调用方与
# 测试的引用路径保持不变。

from ..video.service import (  # noqa: E402,F401,F811
    BatchCreateRequest,
    VideoJobCreate,
    _batch_submit,
    _job_params,
    pick_video_provider,
    _resolve_video_provider,
    _same_intent,
    _submit_video_job,
    _video_intent,
    generate_batch,
    submit_video_job,
)
from ..video import service as _video_service  # noqa: E402


def _job_usage(params: dict[str, Any]) -> dict[str, Any]:
    """任务用量摘要（D-53）：界面不显示费用——只显示「生成多少秒 / 参考」。
    新任务用提交时落库的 usage；老任务没有就退回只计数（不编时长）。"""
    usage = params.get("usage")
    if isinstance(usage, dict) and usage:
        return usage
    # usage 是子模块，不是 service 模块的属性；旧任务没有 usage 时回退计数。
    from ..video.usage import fallback_usage

    return fallback_usage(params)


# ---------------------------------------------------------------------
# 出片队列/进度可见性（用户要求：调用视频接口后不能是黑盒）
#
# 任务状态本身落在 video_jobs；厂商进度（progress）和最近心跳（updated_at）
# 只在 VideoJobManager 的内存态里。这里把两边拼成给前端轮询的只读视图：
#   - 当前片段走到哪个阶段（提交中/服务商排队中/生成中…）
#   - 当前片段已等待多久、批次已完成几个
#   - 超过保守阈值标记 stuck，提示可能卡住（阈值远低于 20 分钟轮询窗口，
#     避免厂商正常排队时误报，又能让长时间无进展的队列有出口）
# ---------------------------------------------------------------------

_ACTIVE_JOB_STATUSES = (
    "pending", "submitting", "queued", "generating", "submission_unknown",
)
_JOB_STAGE_LABELS = {
    "pending": "等待提交",
    "submitting": "提交给服务商",
    "queued": "服务商排队中",
    "generating": "生成中",
    "submission_unknown": "提交结果待核对",
    "succeeded": "已出片",
    "failed": "生成失败",
    "cancelled": "已取消",
}
# 超过这个等待秒数仍停在原状态 → 提示可能卡住/排队较久。
_JOB_STUCK_AFTER = {
    "pending": 120,
    "submitting": 120,
    "submission_unknown": 120,
    # 厂商正常生成也可能几分钟到十来分钟；10 分钟才提示，不误报。
    "queued": 600,
    "generating": 600,
}


def _as_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _seconds_between(start: Any, end: Any = None) -> int | None:
    a = _as_utc(start)
    b = _as_utc(end) if end is not None else datetime.now(UTC)
    if a is None or b is None:
        return None
    return max(0, int((b - a).total_seconds()))


def _live_job(job_id: str) -> dict[str, Any] | None:
    try:
        return deps.video_manager().snapshot(job_id)
    except Exception:  # noqa: BLE001
        return None


def _job_state(j: Any, live: dict[str, Any] | None = None) -> dict[str, Any]:
    """一个视频任务的阶段/耗时/进度/卡住判定（给任务列表与批次进度共用）。"""
    status = str(getattr(j, "status", "") or "pending")
    stage_label = _JOB_STAGE_LABELS.get(status, status)
    if status in _ACTIVE_JOB_STATUSES:
        elapsed = _seconds_between(getattr(j, "created_at", None))
    elif getattr(j, "finished_at", None):
        elapsed = _seconds_between(getattr(j, "created_at", None), j.finished_at)
    else:
        elapsed = None

    progress: float | None = None
    if status in _ACTIVE_JOB_STATUSES and live is not None:
        raw_progress = live.get("progress")
        try:
            progress = max(0.0, min(1.0, float(raw_progress)))
        except (TypeError, ValueError):
            progress = None

    threshold = _JOB_STUCK_AFTER.get(status)
    stuck = bool(
        threshold is not None
        and elapsed is not None
        and elapsed >= threshold
    )
    stuck_reason = ""
    if stuck and elapsed is not None:
        mins = max(1, round(elapsed / 60))
        if status == "submission_unknown":
            stuck_reason = (
                f"提交结果待核对已 {mins} 分钟：请先核对服务商任务号，避免重复提交。"
            )
        elif status in ("queued", "generating"):
            stuck_reason = (
                f"「{stage_label}」已持续 {mins} 分钟，可能是服务商排队较久，"
                "也可能已卡住；可继续等待，或终止批次后重试本片段。"
            )
        else:
            stuck_reason = (
                f"「{stage_label}」已卡在提交前 {mins} 分钟，"
                "可能网络或本地队列异常；可终止批次后重试本片段。"
            )
    return {
        "stage_label": stage_label,
        "elapsed_sec": elapsed,
        "progress": round(progress, 3) if progress is not None else None,
        "stuck": stuck,
        "stuck_reason": stuck_reason,
        "updated_at": (live or {}).get("updated_at"),
    }


def _job_brief(j: Any, live: dict[str, Any] | None = None) -> dict[str, Any]:
    """批次/队列面板需要的任务摘要（不含提示词正文）。"""
    state = _job_state(j, live)
    return {
        "id": j.id,
        "shot_id": j.shot_id,
        "status": j.status,
        "error_message": j.error_message,
        "created_at": j.created_at.isoformat() if j.created_at else None,
        "finished_at": j.finished_at.isoformat() if j.finished_at else None,
        **state,
    }


def _job_dict(j: Any) -> dict[str, Any]:
    live = _live_job(j.id)
    state = _job_state(j, live)
    return {
        "id": j.id,
        "shot_id": j.shot_id,
        "provider": j.provider,
        "model": j.model,
        "prompt": j.prompt,
        "status": j.status,
        "video_url": j.video_url,
        "error_message": j.error_message,
        "usage": _job_usage(dict(j.params or {})),
        "params": j.params or {},
        "created_at": j.created_at.isoformat(),
        "finished_at": j.finished_at.isoformat() if j.finished_at else None,
        **state,
    }


def _batch_payload(batch: Any) -> dict[str, Any]:
    """批次进度 + 当前任务实时阶段，前端队列面板与顶栏徽标共用。"""
    data = batch.to_dict()
    store = deps.store()
    job = store.get_video_job(batch.job_id) if batch.job_id else None
    live = _live_job(job.id) if job is not None else None
    current = _job_brief(job, live) if job is not None else None
    total = len(batch.shot_ids)
    completed = len(batch.results)

    if batch.status == "done":
        stage_label = "已完成"
    elif batch.status == "failed":
        stage_label = "出片中断"
    elif batch.status == "aborted":
        stage_label = "已终止"
    elif batch.status == "awaiting_approval":
        stage_label = "等待确认"
    elif current is not None:
        stage_label = current["stage_label"]
    else:
        stage_label = "准备下一片段"

    if total <= 0:
        progress = 0.0
    elif batch.status == "done":
        progress = 1.0
    elif batch.status in ("running", "awaiting_approval"):
        current_progress = float(current.get("progress") or 0.0) if current else 0.0
        base = float(completed) + (current_progress if batch.status == "running" else 0.0)
        progress = max(0.0, min(1.0, base / total))
    else:
        progress = max(0.0, min(1.0, completed / total))

    active = batch.status in ("running", "awaiting_approval")
    data.update({
        "completed": completed,
        "remaining": max(0, total - batch.current_index - 1) if active else 0,
        "elapsed_sec": _seconds_between(batch.created_at),
        "current_job": current,
        "stage_label": stage_label,
        "progress": round(progress, 3),
        "stuck": bool(current and current.get("stuck")),
        "stuck_reason": current.get("stuck_reason", "") if current else "",
        "recovered": False,
    })
    return data


def _recovered_batch_payload(project_id: str, active_jobs: list[Any]) -> dict[str, Any]:
    """进程重启后内存批次没了，按 DB 里仍在途的任务重建只读进度（不能下命令）。"""
    jobs = sorted(
        active_jobs,
        key=lambda j: (_as_utc(getattr(j, "created_at", None)) or datetime.min.replace(tzinfo=UTC)),
    )
    first = jobs[0]
    briefs = [_job_brief(j, _live_job(j.id)) for j in jobs]
    current = briefs[0]
    total = len(jobs)
    progress = 0.0
    if total:
        progress = max(0.0, min(1.0, float(current.get("progress") or 0.0) / total))
    return {
        "id": None,
        "project_id": project_id,
        "mode": "active",
        "status": "running",
        "current_index": 0,
        "total": total,
        "current_shot_id": first.shot_id,
        "shot_ids": [j.shot_id for j in jobs],
        "results": {},
        "job_id": first.id,
        "error": None,
        "created_at": first.created_at.isoformat() if first.created_at else None,
        "completed": 0,
        "remaining": max(0, total - 1),
        "elapsed_sec": _seconds_between(first.created_at),
        "current_job": current,
        "active_jobs": briefs,
        "stage_label": current.get("stage_label") or "生成中",
        "progress": round(progress, 3),
        "stuck": bool(current.get("stuck")),
        "stuck_reason": current.get("stuck_reason", ""),
        "recovered": True,
    }


def _manual_reference_videos(project_id: str, shot: dict[str, Any]) -> list[str]:
    """已下沉到 app/video/service.py；此处仅保留转发（测试引用路径不破）。"""
    return _video_service._manual_reference_videos(project_id, shot)


def _auto_references(project_id: str, shot_id: str | None, version_id: str | None, stored_params: dict[str, Any]) -> None:
    """已下沉到 app/video/service.py；此处仅保留转发（测试引用路径不破）。"""
    return _video_service._auto_references(project_id, shot_id, version_id, stored_params)


@router.post("/projects/{project_id}/video/generate")
def create_video_job(project_id: str, payload: VideoJobCreate) -> dict[str, Any]:
    """提交视频生成任务：落库后立刻投递到异步队列（提交 → 轮询 → 回调写回状态）。

    幂等：同一镜头已有在途任务时返回那个任务（`reused=True`），不新建、不重复计费。
    """
    common.get_project(project_id)
    # 用户手动点出片：审批是 Agent 权限护栏，不挡用户直接使用当前提示词。
    job, created = submit_video_job(project_id, payload, human=True)
    return {
        "id": job.id,
        "status": "submitted" if created else job.status,
        "provider": job.provider,
        "model": job.model,
        "usage": _job_usage(dict(job.params or {})),
        "reused": not created,
    }


def _video_download_filename(raw: str | None, project_title: str) -> str:
    """下载文件名清洗：只留 basename、去控制字符、限制长度；强制视频扩展名。"""
    fallback = f"{(project_title or '问剧').strip() or '问剧'}·片段.mp4"
    if not raw:
        return fallback
    name = Path(str(raw).replace("\\", "/")).name
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f").strip(" .")
    if not name:
        return fallback
    suffix = Path(name).suffix.lower()
    if suffix in (".mp4", ".mov", ".webm", ".m4v"):
        stem = Path(name).stem
    else:
        stem, suffix = name, ".mp4"
    stem = stem.strip(" .")[:100] or "视频"
    return f"{stem}{suffix}"


def _remote_video_download(url: str, filename: str) -> StreamingResponse:
    """代理服务商视频为附件下载：浏览器直链会被跨域忽略 download，且链接会过期。"""
    if not url.startswith(("http://", "https://")):
        raise HTTPException(404, "视频文件不可下载")
    import httpx

    client = httpx.Client(
        timeout=httpx.Timeout(180.0, connect=20.0),
        follow_redirects=True,
        trust_env=False,
    )
    try:
        req = client.build_request("GET", url, headers={"User-Agent": "wenju-download/1.0"})
        resp = client.send(req, stream=True)
    except Exception as e:  # noqa: BLE001
        client.close()
        raise HTTPException(502, f"下载视频失败：{str(e)[:120]}") from e
    if resp.status_code >= 400:
        status = resp.status_code
        resp.close()
        client.close()
        raise HTTPException(502, f"下载视频失败（服务商返回 {status}，链接可能已过期）")

    headers = common.content_disposition(filename, inline=False)
    content_length = resp.headers.get("content-length")
    if content_length:
        headers["Content-Length"] = content_length

    def _stream():
        try:
            for chunk in resp.iter_bytes(1024 * 1024):
                if chunk:
                    yield chunk
        finally:
            resp.close()
            client.close()

    return StreamingResponse(
        _stream(),
        media_type=resp.headers.get("content-type") or "video/mp4",
        headers=headers,
    )


@router.get("/projects/{project_id}/video/jobs")
def list_video_jobs(project_id: str) -> list[dict[str, Any]]:
    """列出项目的所有视频生成任务。"""
    common.get_project(project_id)
    return [_job_dict(j) for j in deps.store().list_video_jobs(project_id)]
@router.get("/video/jobs/{job_id}")
def get_video_job(job_id: str) -> dict[str, Any]:
    """查询视频生成任务状态。"""
    j = deps.store().get_video_job(job_id)
    if not j:
        raise HTTPException(404, "任务不存在")
    return {"project_id": j.project_id, **_job_dict(j)}


@router.get("/projects/{project_id}/video/jobs/{job_id}/download")
def download_video_job(
    project_id: str,
    job_id: str,
    name: str | None = Query(default=None, max_length=160),
) -> Response:
    """下载单个片段的任务成片（附件）。

    - 本服务素材（/api/assets/file/...）直接按本地内容返回；
    - 服务商临时链接由服务端代理成附件流式下载——浏览器对跨域 URL 会忽略
      `download` 属性，且厂商链接会过期；下载文件名由前端按片段序号/标题传入。
    """
    project = common.get_project(project_id)
    job = deps.store().get_video_job(job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(404, "任务不存在")
    if job.status != "succeeded" or not job.video_url:
        raise HTTPException(409, "这个片段还没有可下载的视频")
    filename = _video_download_filename(name, project.title)
    url = str(job.video_url)
    if url.startswith("/api/assets/file/"):
        asset_id = url.split("?", 1)[0].rsplit("/", 1)[-1]
        asset = deps.store().get_asset(asset_id)
        if asset is not None:
            from .assets import asset_download_response

            return asset_download_response(asset, filename=filename)
    if url.startswith("/"):
        raise HTTPException(404, "视频文件不可下载")
    return _remote_video_download(url, filename)


@router.post("/video/jobs/{job_id}/cancel")
def cancel_video_job(job_id: str) -> dict[str, Any]:
    """取消视频生成任务（业务体在 app/video/service.py）。"""
    return _video_service.cancel_video_job(job_id)


class RecoverVideoJobRequest(BaseModel):
    external_task_id: str


@router.post("/video/jobs/{job_id}/recover")
def recover_video_job(job_id: str, payload: RecoverVideoJobRequest) -> dict[str, Any]:
    return _video_service.recover_unknown_video_job(job_id, payload.external_task_id)


@router.post("/video/jobs/{job_id}/release-unknown")
def release_unknown_video_job(job_id: str) -> dict[str, Any]:
    return _video_service.release_unknown_video_job(job_id)


@router.post("/video/jobs/{job_id}/retry")
def retry_video_job(job_id: str) -> dict[str, Any]:
    """重试失败的视频生成任务（业务体在 app/video/service.py）。"""
    return _video_service.retry_video_job(job_id, human=True)


@router.post("/projects/{project_id}/video/shots/{shot_id}/reroll")
def reroll_shot(project_id: str, shot_id: str, version_id: str | None = None) -> dict[str, Any]:
    """单镜重出片：工作台「重新生成」按钮与修复工具链的后端入口。

    与任务级 retry 的区别：retry 只救失败/取消的任务；reroll 是对**已成功
    但不满意**的镜头合法重出一版（走 submit_video_job 全流程，幂等由 claim
    表与在途同意图复用兜住，绝不双份钱）。组内任何机位都能发起——提交单位
    是整段片段（组头），返回里 unit_shot_id 说明实际重出的是哪条。
    """
    common.get_project(project_id)
    return _video_service.reroll_shot(project_id, shot_id, version_id=version_id, human=True)


# ---------- 批量生成（自动 / 审批模式） ----------
# 业务体（_pick_video_provider / _batch_submit / BatchCreateRequest / generate_batch）
# 已下沉到 app/video/service.py，顶部统一再导出。


@router.post("/projects/{project_id}/video/generate-batch")
def generate_batch(project_id: str, payload: BatchCreateRequest) -> dict[str, Any]:
    """按最新视频版本的镜头计划批量生成（业务体在 app/video/service.py）。"""
    result = _video_service.generate_batch(project_id, payload, human=True)
    batch = deps.batch_manager().get(result.get("id") or "") if isinstance(result, dict) else None
    return _batch_payload(batch) if batch is not None else result


@router.get("/projects/{project_id}/video/batch")
def get_latest_batch(project_id: str) -> dict[str, Any]:
    """查询项目最新批次的实时进度（前端轮询用）。

    批次状态在内存；进程重启后内存批次作废，但数据库里可能仍有在途任务
    （巡检会接管）。此时用任务表重建只读进度，队列面板仍有东西可看，
    不至于显示「无任务」而让用户以为卡死。
    """
    common.get_project(project_id)
    batch = deps.batch_manager().latest_for_project(project_id)
    if batch is not None:
        return _batch_payload(batch)
    active = [
        j for j in deps.store().list_video_jobs(project_id)
        if j.status in _ACTIVE_JOB_STATUSES
    ]
    if not active:
        return {"id": None, "status": "none"}
    return _recovered_batch_payload(project_id, active)


class BatchCommandRequest(BaseModel):
    command: str = Field(pattern=r"^(approve|reroll|abort)$")


@router.post("/video/batches/{batch_id}/command")
def batch_command(batch_id: str, payload: BatchCommandRequest) -> dict[str, Any]:
    """向批次下达命令：approve 放行下一镜 / reroll 重跑当前镜 / abort 终止。"""
    mgr = deps.batch_manager()
    batch = mgr.get(batch_id)
    if batch is None:
        raise HTTPException(404, "批次不存在")

    # 在状态变更前捕获当前任务与最新版本：approve/reroll 沿用原 provider/model。
    prev = deps.store().get_video_job(batch.job_id) if batch.job_id else None
    provider = prev.provider if prev else pick_video_provider()[0]
    model = prev.model if prev else "default"
    prev_resolution = ((prev.params or {}).get("resolution") if prev else None) or None
    prev_aspect = ((prev.params or {}).get("aspect_ratio") if prev else None) or None
    versions = sorted(deps.store().list_video_versions(batch.project_id), key=lambda v: v.created_at)
    version_id = versions[-1].id if versions else None

    def _resubmit(shot_id: str) -> str | None:
        return _batch_submit(batch.project_id, provider, model, version_id,
                             prev_resolution, prev_aspect, human=True)(shot_id)

    try:
        if payload.command == "approve":
            batch = mgr.approve(batch_id, _resubmit)
        elif payload.command == "reroll":
            batch = mgr.reroll(batch_id, _resubmit)
        else:
            batch = mgr.abort(batch_id)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return _batch_payload(batch)


# ---- 成片合成（拼装 + 可选配音/字幕） ----


class FinalizeCreate(BaseModel):
    """成片合成请求。version_id 缺省用项目当前视频版本。

    subtitles：台词字幕烧录（默认关，D-88；用户要才传 true）；audio_mode：
    声音模式——native（默认，视频模型原生音轨，台词随提示词音画同生）/
    dub（TTS 配音混入）/ silent（静片，字幕承担台词）。
    """

    version_id: str | None = None
    subtitles: bool = False
    audio_mode: str = "native"


@router.post("/projects/{project_id}/video/finalize")
def finalize_film(project_id: str, payload: FinalizeCreate) -> dict[str, Any]:
    """把已生成的镜头合成为完整成片。后台执行，返回任务 id 供轮询。"""
    common.get_project(project_id)
    if payload.version_id:
        version = deps.store().get_video_version(payload.version_id)
        if version is None:
            raise HTTPException(404, "视频版本不存在")
    rec = deps.finalize_manager().start(
        project_id, version_id=payload.version_id,
        subtitles=payload.subtitles, audio_mode=payload.audio_mode,
    )
    return rec


@router.get("/video/finalizes/{finalize_id}")
def get_finalize(finalize_id: str) -> dict[str, Any]:
    """查询合成任务进度与结果（前端轮询用）。"""
    rec = deps.finalize_manager().get(finalize_id)
    if rec is None:
        raise HTTPException(404, "合成任务不存在（重启后历史任务作废，产物已在素材里）")
    return rec


@router.get("/projects/{project_id}/video/finalize/latest")
def get_latest_finalize(project_id: str) -> dict[str, Any]:
    """查询项目最近一次合成任务（刷新页面后恢复状态用）。"""
    common.get_project(project_id)
    rec = deps.finalize_manager().latest_for_project(project_id)
    if rec is None:
        return {"id": None, "status": "none"}
    return rec


# ---------- 按集推进（D-99） ----------


@router.get("/projects/{project_id}/episodes")
def list_episodes(project_id: str) -> dict[str, Any]:
    """分集视频父页：每集的场/镜/单元/批准/出片状态。"""
    project = common.get_project(project_id)
    from ..video.episode_gate import episode_statuses

    return episode_statuses(deps.store(), project)


@router.get("/projects/{project_id}/episode")
def get_active_episode(project_id: str) -> dict[str, Any]:
    """当前推进到第几集、这一集卡在哪一步。"""
    project = common.get_project(project_id)
    from ..video.episode_gate import active_episode_status

    return active_episode_status(deps.store(), project)


@router.post("/projects/{project_id}/episode/next")
def go_next_episode(project_id: str) -> dict[str, Any]:
    """进入下一集（当前集提示词全部批准且全部出片成功才放行）。"""
    project = common.get_project(project_id)
    from ..video.episode_gate import advance_episode

    ok, msg, status = advance_episode(deps.store(), project)
    if not ok:
        raise HTTPException(400, msg)
    return {"message": msg, **status}


@router.post("/projects/{project_id}/episode/switch")
def go_episode(project_id: str, episode: int) -> dict[str, Any]:
    """回看已完成的集；前进只允许 +1 且当前集完成。"""
    project = common.get_project(project_id)
    from ..video.episode_gate import switch_episode

    ok, msg, status = switch_episode(deps.store(), project, int(episode))
    if not ok:
        raise HTTPException(400, msg)
    return {"message": msg, **status}
