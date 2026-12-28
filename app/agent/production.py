# =====================================================================
# production.py —— 小说 → 提示词 的生产工作流（LangGraph 状态图）
#
# 定位：这是**外部对话 Agent 的一个工具**，不是另一层编排。用户说
# 「开始制作 / 一键出提示词」时由对话工具（或 REST）启动，在后台线程里
# 按固定顺序跑完五个阶段，产出「待审提示词」就停下——出不出视频永远
# 由用户决定（批准 → 提交出片是既有门禁，这里不碰）。
#
# 五个阶段（每个节点 = 一个阶段，产物全部落库，幂等可重跑）：
#   script   初始化剧本：没有初稿就跑生成流水线，有就直接复用；
#   director 导演拆解：剧本 → 镜头方案（breakdown + video_version）；
#   style    美术风格指南：视觉锚唯一来源（merge，不冲掉人工选角）；
#   refs     资产库：人物白模图 + 场景图（生成 → 质检 → 注册）；
#   prompts  视频提示词：锚逐字复用，特殊对象带资产库映射编号。
#
# 为什么用 LangGraph 而不是普通函数串行：阶段会继续加（对白配音预演、
# 分集…），状态图让「从某个阶段重跑」「插一个审批关卡」有现成落点；
# 且状态可序列化，与改编图的 interrupt/resume 模式一致。
# =====================================================================

from __future__ import annotations

import logging
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from ..config import Settings
from ..llm import LLM
from ..store import Store

log = logging.getLogger(__name__)


def _voice_blocks_for_dp(store, project, script, style_data) -> dict[str, str]:
    """提示词阶段用的固定音色块（D-120 描述驱动音画同生）。失败不阻断提示词。"""
    try:
        from ..crew.dp import language_for
        from ..media.audio_design import build_voice_blocks
        from ..media.casting import cast_and_persist

        target_provider = ""
        try:
            rows = [r for r in store.list_api_providers(kind="video") if r.enabled]
            if rows:
                target_provider = rows[0].name
        except Exception:  # noqa: BLE001
            pass
        language = language_for(target_provider, getattr(script, "language", ""))
        cast = cast_and_persist(store, project.id, script)
        return build_voice_blocks(script, style_data or {}, cast=cast, language=language)
    except Exception as exc:  # noqa: BLE001
        log.warning("音色块生成失败（忽略，提示词仍按纯描述生成）：%s", exc)
        return {}

# 阶段名（状态机与进度上报共用，顺序即执行顺序）。
STAGES = ("script", "director", "style", "refs", "prompts")

STAGE_LABELS = {
    "script": "初始化剧本",
    "director": "导演拆解",
    "style": "视觉风格指南",
    "refs": "资产库（人物白模 + 场景图）",
    "prompts": "视频提示词",
}


class ProductionState(TypedDict, total=False):
    """生产工作流状态：只存 id 与计数，重活都在节点里落库。"""

    project_id: str
    limit: int                     # 只拆前 N 场戏（0 = 全部）
    stage: str                     # 当前完成的阶段
    error: str | None
    script_version_id: str | None
    breakdown_count: int
    refs_count: int
    prompt_version_id: str | None
    notes: list[str]               # 各阶段的简报（最终汇总给用户）


def build_production_graph(
    store: Store,
    llm: LLM,
    settings: Settings,
    on_progress: Callable[[str, str], None] | None = None,
):
    """构建生产工作流图。on_progress(stage, message) 供任务面板实时上报。"""

    def _report(stage: str, message: str) -> None:
        if on_progress:
            try:
                on_progress(stage, message)
            except Exception:  # noqa: BLE001
                pass

    def _project(state: ProductionState):
        p = store.get_project(state["project_id"])
        if p is None:
            raise ValueError(f"项目不存在：{state['project_id']}")
        return p

    # ---- 阶段 1：初始化剧本 ----

    def script_node(state: ProductionState) -> dict[str, Any]:
        _report("script", "初始化剧本…")
        p = _project(state)
        version = store.latest_version(p)
        if version is not None:
            _report("script", f"已有剧本版本 {version.id}，直接复用")
            return {
                "stage": "script", "script_version_id": version.id,
                "notes": [f"剧本：复用现有版本 {version.id}"],
            }
        from ..pipeline.generation import generate_script as run_generation

        script, artifacts = run_generation(
            llm, settings,
            title=p.title, raw_text=p.raw_text,
            adaptation_type=p.adaptation_type, language=p.language,
        )
        version = store.create_version(
            p, script, source_type="generation", label="初始生成",
            notes=f"生成模式：{artifacts.get('mode', 'n/a')}", set_current=True,
        )
        _report("script", f"剧本初稿完成：{len(script.scenes)} 场（版本 {version.id}）")
        return {
            "stage": "script", "script_version_id": version.id,
            "notes": [f"剧本：新初稿 {version.id}，{len(script.scenes)} 场"],
        }

    # ---- 阶段 2：导演拆解 ----

    def director_node(state: ProductionState) -> dict[str, Any]:
        _report("director", "导演拆解镜头…")
        p = _project(state)
        version = store.latest_version(p)
        if version is None:  # 状态图内不该发生（script 先行），防御一下
            raise ValueError("没有剧本版本，无法拆解")
        script = version.script
        from ..video.episode_gate import episode_scene_ids

        active = store.get_active_episode(p.id)
        scene_ids_for_episode = set(episode_scene_ids(script, active))
        if not scene_ids_for_episode:
            raise ValueError(f"第 {active} 集没有剧本场次，不能拆镜")
        # 分集作品：把提案的集数/每集目标补进导演预算（D-90），
        # 否则导演按内容量估，超提案预算还会多拆集。
        from ..pipeline.story_plan import ensure_plan_budget

        ensure_plan_budget(p, script)
        all_breakdowns = store.get_version_breakdown(version.id) or []
        limit = int(state.get("limit") or 0)
        scene_ids = [s.id for s in script.scenes if s.id in scene_ids_for_episode]
        if limit > 0:
            scene_ids = scene_ids[:limit]
        completed = {b.get("scene_id") for b in all_breakdowns if b.get("shots")}
        missing_scene_ids = [sid for sid in scene_ids if sid not in completed]
        if not missing_scene_ids:
            existing = [b for b in all_breakdowns if b.get("scene_id") in scene_ids]
            _report("director", f"已有镜头方案（{len(existing)} 场），直接复用")
            return {
                "stage": "director", "breakdown_count": len(existing),
                "notes": state.get("notes", []) + [f"拆解：复用现有 {len(existing)} 场方案"],
            }
        from ..crew.director import run_director

        style = store.get_video_style(p.id) or {}
        # 限场续跑：只拆前 N 场（对齐 N2D --shot-limit）
        sub_script = script.model_copy(deep=True)
        sub_script.scenes = [s for s in sub_script.scenes if s.id in missing_scene_ids]
        if getattr(script, "adaptation_plan", None) is not None:
            from ..domain import AdaptationPlan

            plan = script.adaptation_plan
            target = sum(float(plan.scene_targets.get(sid, 0) or 0) for sid in missing_scene_ids) or 75.0
            sub_script.adaptation_plan = AdaptationPlan(
                segments=[], target_sec=max(55.0, min(95.0, target)), episode_count=1,
                scene_targets={sid: float(plan.scene_targets.get(sid, 0) or 0) for sid in missing_scene_ids},
                hook=plan.hook, rationale=plan.rationale,
            )
        result = run_director(
            llm, sub_script, scene_ids=missing_scene_ids,
            adaptation_type=p.adaptation_type,
            visual_style=style.get("visual_style"),
            on_progress=lambda msg: _report("director", msg),
        )
        if not result.success:
            raise ValueError(f"导演拆解失败：{result.summary}")
        shots_data = [shot.model_dump() for bd in result.data for shot in bd.shots]
        store.create_video_version(
            project_id=p.id, shots=shots_data,
            source_type="agent", label=f"导演拆解·第{active}集", notes=result.summary,
            episode=active,
        )
        retained = [b for b in all_breakdowns if b.get("scene_id") not in missing_scene_ids]
        store.set_version_breakdown(version.id, retained + [bd.model_dump() for bd in result.data])
        _report("director", f"拆解完成：{len(shots_data)} 个镜头")
        return {
            "stage": "director", "breakdown_count": len(shots_data),
            "notes": state.get("notes", []) + [f"拆解：{len(shots_data)} 个镜头"],
        }

    # ---- 阶段 3：美术风格指南 ----

    def style_node(state: ProductionState) -> dict[str, Any]:
        _report("style", "生成视觉风格指南…")
        p = _project(state)
        version = store.latest_version(p)
        script = version.script
        style_now = store.get_video_style(p.id) or {}
        has_anchors = bool(style_now.get("character_appearances")) and bool(
            style_now.get("environment_descriptions")
        )
        if has_anchors:
            _report("style", "已有风格锚（人物/环境），直接复用")
            return {
                "stage": "style",
                "notes": state.get("notes", []) + ["风格：复用现有视觉锚"],
            }
        from ..crew.art_director import run_art_director
        from ..crew.dp import language_for
        from ..crew.lighting import lighting_notes_for_art, reconcile_director_lighting
        from ..domain import SceneBreakdown

        # 视觉锚语言与下游提示词一致：从已启用的视频 provider 推断。
        lang = "zh"
        try:
            rows = [r for r in store.list_api_providers(kind="video") if r.enabled]
            if rows:
                lang = language_for(rows[0].name, script.language)
        except Exception:  # noqa: BLE001
            pass
        bd_raw = store.get_version_breakdown(version.id) or []
        bds = [SceneBreakdown.model_validate(b) for b in bd_raw if isinstance(b, dict)]
        result = run_art_director(
            llm, script, director_notes=lighting_notes_for_art(bds), language=lang,
            visual_style=style_now.get("visual_style"),
            on_progress=lambda msg: _report("style", msg),
        )
        if not result.success:
            raise ValueError(f"风格指南生成失败：{result.summary}")
        # merge 而不是覆盖：人工改过的音色（voice_casting）不能被冲掉。
        # 美术指导不生产定妆图注册表，model_dump 永远带空 reference_images——
        # 浅合并会清空资产库已注册的定妆照（2026-11-11 审计，同 chat/tools/crew.py）。
        patch = result.data.model_dump()
        patch.pop("reference_images", None)
        patch.pop("character_looks", None)
        patch.pop("character_identity_anchors", None)
        store.merge_video_style(p.id, patch)
        if bds:
            fixed = reconcile_director_lighting(bds, result.data)
            if fixed:
                store.set_version_breakdown(version.id, [bd.model_dump() for bd in bds])
                _report("style", f"光源对账：{fixed} 个镜头的光源已跟风格指南统一")
        _report("style", f"风格指南完成：{len(result.data.character_appearances)} 人物锚 / "
                         f"{len(result.data.environment_descriptions)} 环境锚")
        return {
            "stage": "style",
            "notes": state.get("notes", []) + ["风格：新建视觉锚"],
        }

    # ---- 阶段 4：资产库（人物白模 + 场景图）----

    def refs_node(state: ProductionState) -> dict[str, Any]:
        _report("refs", "生成资产库（人物白模 + 场景图）…")
        p = _project(state)
        version = store.latest_version(p)
        script = version.script
        style_raw = store.get_video_style(p.id)
        from ..domain import StyleGuide

        guide = StyleGuide.model_validate(style_raw) if style_raw else None
        existing = (style_raw or {}).get("reference_images") or {}
        from ..video.episode_gate import episode_scene_ids

        active = store.get_active_episode(p.id)
        episode_ids = set(episode_scene_ids(script, active))
        scenes = [s for s in script.scenes if s.id in episode_ids]
        needed = {s.location_id for s in scenes if s.location_id}
        needed.update(cid for s in scenes for cid in s.characters)
        ready = set(existing)
        ready.update(
            look.get("character_id") for look in (style_raw or {}).get("character_looks", {}).values()
            if isinstance(look, dict) and look.get("image")
        )
        ready.update(
            loc.get("location_id") for loc in (style_raw or {}).get("location_states", {}).values()
            if isinstance(loc, dict) and loc.get("image")
        )
        missing = sorted(needed - ready)
        if not missing:
            _report("refs", f"资产库已有 {len(existing)} 张图，直接复用")
            return {
                "stage": "refs", "refs_count": len(existing),
                "notes": state.get("notes", []) + [f"资产：复用现有 {len(existing)} 张图"],
            }
        from ..media.refs import build_reference_assets

        refs = build_reference_assets(
            script, guide, entities=missing, on_progress=lambda m: _report("refs", m),
            store=store, project_id=p.id,
        )
        from ..media.looks import register_generated_images
        store.merge_video_style(p.id, register_generated_images(store.get_video_style(p.id) or {}, script, refs))
        _report("refs", f"资产库就绪：{len(refs)} 张图")
        return {
            "stage": "refs", "refs_count": len(refs),
            "notes": state.get("notes", []) + [f"资产：新建 {len(refs)} 张图"],
        }

    # ---- 阶段 5：视频提示词（带资产编号）----

    def prompts_node(state: ProductionState) -> dict[str, Any]:
        _report("prompts", "撰写视频提示词…")
        p = _project(state)
        version = store.latest_version(p)
        script = version.script
        from ..video.episode_gate import episode_scene_ids

        active = store.get_active_episode(p.id)
        episode_ids = set(episode_scene_ids(script, active))
        breakdowns_data = [
            b for b in (store.get_version_breakdown(version.id) or [])
            if b.get("scene_id") in episode_ids
        ]
        if not breakdowns_data:
            raise ValueError("没有镜头方案，无法撰写提示词（拆解阶段应已产出）")
        style_data = store.get_video_style(p.id)
        from ..crew.action_director import run_action_director
        from ..crew.dp import language_for, run_dp
        from ..domain import SceneBreakdown, StyleGuide
        from ..video import get_registry

        bds = [SceneBreakdown.model_validate(b) for b in breakdowns_data]
        sg = StyleGuide.model_validate(style_data) if style_data else None

        # 幂等：最新镜头方案里已经有提示词就直接复用（重跑流水线不重复调模型）。
        # 要重新出一版提示词走 generate_video_prompts（剧组域），那里明确是「重写」。
        previous = store.latest_video_version(p, episode=active)
        prev_shots = [s for s in (previous.shots if previous else []) if isinstance(s, dict)]
        required_shots = {
            shot.get("id") for bd in breakdowns_data for shot in (bd.get("shots") or [])
            if shot.get("id")
        }
        prompted_shots = {s.get("id") for s in prev_shots if s.get("video_prompt")}
        if required_shots and required_shots <= prompted_shots:
            _report("prompts", f"提示词已存在（版本 {previous.id}），直接复用")
            return {
                "stage": "prompts", "prompt_version_id": previous.id,
                "notes": state.get("notes", []) + ["提示词：复用现有版本"],
            }

        target_provider, provider_label, max_duration = "", "", 0.0
        try:
            rows = [r for r in store.list_api_providers(kind="video") if r.enabled]
            if rows:
                target_provider = rows[0].name
                prov = get_registry().get_provider(
                    target_provider, api_key=rows[0].api_key, base_url=rows[0].base_url
                )
                if prov:
                    provider_label = prov.label
                    max_duration = prov.max_duration_sec
        except Exception:  # noqa: BLE001
            pass
        dp_language = language_for(target_provider, script.language)
        action_note = ""
        action_result = run_action_director(
            llm, script, breakdowns=bds, style_guide=sg, language=dp_language,
            on_progress=lambda msg: _report("prompts", msg),
        )
        if action_result.success and isinstance(action_result.data, list):
            bds = action_result.data
            act_meta = action_result.metadata or {}
            if act_meta.get("action_scenes"):
                action_note = action_result.summary
                _report("prompts", action_note)
            if act_meta.get("changed"):
                by_scene = {bd.scene_id: bd.model_dump() for bd in bds}
                all_bd = store.get_version_breakdown(version.id) or []
                merged, seen = [], set()
                for item in all_bd:
                    sid = str(item.get("scene_id") or "") if isinstance(item, dict) else ""
                    merged.append(by_scene.get(sid, item))
                    if sid:
                        seen.add(sid)
                merged.extend(by_scene[bd.scene_id] for bd in bds if bd.scene_id not in seen)
                store.set_version_breakdown(version.id, merged)
        result = run_dp(
            llm, script, breakdowns=bds, style_guide=sg,
            target_provider=target_provider, provider_label=provider_label,
            max_duration=max_duration,
            voice_blocks=_voice_blocks_for_dp(store, p, script, style_data),
        )
        if not result.success:
            raise ValueError(f"提示词生成失败：{result.summary}")
        # 只提交草稿：人工批准前不得进入视频任务队列（既有门禁不变）。
        shots_data = [
            {**s.model_dump(), "prompt_status": "needs_review", "prompt_review_note": ""}
            for s in result.data
        ]
        vv = store.create_video_version(
            project_id=p.id, shots=shots_data,
            source_type="agent", label="生产工作流 · 提示词待审阅",
            notes=f"{result.summary}；逐镜人工批准后才能提交视频任务。",
            parent_version_id=previous.id if previous else None,
            episode=active,
        )
        _report("prompts", f"提示词完成：{len(shots_data)} 镜待审（版本 {vv.id}）")
        return {
            "stage": "prompts", "prompt_version_id": vv.id,
            "notes": state.get("notes", [])
            + ([f"动作指导：{action_note}"] if action_note else [])
            + [f"提示词：{len(shots_data)} 镜待审"],
        }

    graph = StateGraph(ProductionState)
    graph.add_node("script", script_node)
    graph.add_node("director", director_node)
    graph.add_node("style", style_node)
    graph.add_node("refs", refs_node)
    graph.add_node("prompts", prompts_node)
    graph.add_edge(START, "script")
    graph.add_edge("script", "director")
    graph.add_edge("director", "style")
    graph.add_edge("style", "refs")
    graph.add_edge("refs", "prompts")
    graph.add_edge("prompts", END)
    return graph.compile()


def estimate_production(store: Store, project_id: str) -> dict[str, Any]:
    """跑这条流水线要动多少资源（动手之前就说清）。

    报的是**确定的事实**，不是报价（D-53：界面不显示费用预估，因为预估与
    实付会脱节；这里报的是资源量——复用哪些阶段、要补几张图、之后出片
    要生成多少秒，这些在动手前就是确定的）。
    """
    out: dict[str, Any] = {
        "project_id": project_id,
        "stages": [],        # [{key, label, action: reuse|run, detail}]
        "images_to_make": 0,
        "shots": 0,
        "film_units": 0,
        "film_seconds": 0.0,
    }
    p = store.get_project(project_id)
    if p is None:
        return out

    version = store.latest_version(p)
    from ..video.episode_gate import episode_scene_ids

    active = store.get_active_episode(p.id)
    episode_ids = set(episode_scene_ids(version.script, active)) if version is not None else set()
    if version is not None:
        out["stages"].append({
            "key": "script", "label": "剧本", "action": "reuse",
            "detail": f"复用现有版本（{len(version.script.scenes)} 场）",
        })
    else:
        out["stages"].append({
            "key": "script", "label": "剧本", "action": "run",
            "detail": "新生成初稿（一次模型调用）",
        })

    breakdown = [
        b for b in (store.get_version_breakdown(version.id) or [])
        if b.get("scene_id") in episode_ids
    ] if version is not None else []
    out["shots"] = sum(len(bd.get("shots") or []) for bd in breakdown)
    completed_scenes = {b.get("scene_id") for b in breakdown if b.get("shots")}
    if breakdown and completed_scenes == episode_ids:
        out["stages"].append({
            "key": "director", "label": "导演拆解", "action": "reuse",
            "detail": f"复用现有方案（{len(breakdown)} 场 / {out['shots']} 个机位）",
        })
    else:
        remaining = len(episode_ids - completed_scenes)
        out["stages"].append({
            "key": "director", "label": "导演拆解", "action": "run",
            "detail": f"补拆 {remaining} 场（一次模型调用）" if completed_scenes else "新拆镜（一次模型调用）",
        })

    style = store.get_video_style(project_id) or {}
    has_anchors = bool(style.get("character_appearances")) and bool(
        style.get("environment_descriptions"))
    if has_anchors:
        out["stages"].append({
            "key": "style", "label": "视觉风格", "action": "reuse",
            "detail": "复用现有风格锚",
        })
    else:
        out["stages"].append({
            "key": "style", "label": "视觉风格", "action": "run",
            "detail": "新建风格指南（一次模型调用）",
        })

    existing_refs = style.get("reference_images") or {}
    if version is not None:
        scenes = [s for s in version.script.scenes if s.id in episode_ids]
        needed = {s.location_id for s in scenes if s.location_id}
        needed.update(cid for s in scenes for cid in s.characters)
        ready = set(existing_refs)
        ready.update(
            look.get("character_id") for look in (style.get("character_looks") or {}).values()
            if isinstance(look, dict) and look.get("image")
        )
        ready.update(
            loc.get("location_id") for loc in (style.get("location_states") or {}).values()
            if isinstance(loc, dict) and loc.get("image")
        )
        out["images_to_make"] = len(needed - ready)
    if version is not None and out["images_to_make"] == 0:
        out["stages"].append({
            "key": "refs", "label": "参考图", "action": "reuse",
            "detail": "当前集所需参考图已齐",
        })
    elif version is not None:
        out["stages"].append({
            "key": "refs", "label": "参考图", "action": "run",
            "detail": f"生成 {out['images_to_make']} 张定妆照 / 场景图（逐张生图）",
        })
    else:
        # 还没有剧本：角色与场景的个数都不知道，不能编一个数字出来。
        out["stages"].append({
            "key": "refs", "label": "参考图", "action": "run",
            "detail": "生成每个角色 1 张定妆照 + 每个场景 1 张场景图（数量待初稿完成后才知道）",
        })

    current_prompts = store.latest_video_version(p, episode=active)
    required_shots = {
        shot.get("id") for bd in breakdown for shot in (bd.get("shots") or [])
        if shot.get("id")
    }
    prompted_shots = {
        shot.get("id") for shot in (current_prompts.shots if current_prompts else [])
        if isinstance(shot, dict) and shot.get("video_prompt")
    }
    prompts_ready = (bool(required_shots) and completed_scenes == episode_ids
                     and required_shots <= prompted_shots)
    out["stages"].append({
        "key": "prompts", "label": "视频提示词", "action": "reuse" if prompts_ready else "run",
        "detail": "复用当前集提示词" if prompts_ready else "逐镜写提示词（一次模型调用）",
    })

    # 出片资源量：已知镜头方案时能报准（生成单元数 + 总秒数）
    video_version = store.latest_video_version(p, episode=active)
    if video_version is not None and video_version.shots:
        from ..video.service import generation_units

        episode_shots = [s for s in video_version.shots if isinstance(s, dict)
                         and s.get("scene_id") in episode_ids]
        units = generation_units(episode_shots)
        out["film_units"] = len(units)
        out["film_seconds"] = sum(
            max(0.0, float(s.get("duration_sec") or 0))
            for s in episode_shots
        )
    return out


def run_production(
    store: Store,
    llm: LLM,
    settings: Settings,
    project_id: str,
    on_progress: Callable[[str, str], None] | None = None,
    limit: int = 0,
) -> dict[str, Any]:
    """同步跑完整条生产工作流（调用方自己决定放不放进后台线程）。

    limit > 0 时只拆前 N 场戏（限场续跑，对齐 N2D 的 --shot-limit 语义：
    这一轮只做这么多，剩下的留着下次接着做）。其余阶段照旧复用已有产物。
    """
    graph = build_production_graph(store, llm, settings, on_progress=on_progress)
    final: ProductionState = graph.invoke({"project_id": project_id, "limit": int(limit or 0)})
    return {
        "project_id": project_id,
        "script_version_id": final.get("script_version_id"),
        "breakdown_count": final.get("breakdown_count", 0),
        "refs_count": final.get("refs_count", 0),
        "prompt_version_id": final.get("prompt_version_id"),
        "notes": final.get("notes", []),
    }
