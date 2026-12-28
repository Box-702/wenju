# =====================================================================
# crew.py —— 剧组域工具：拆解 → 风格指南 → 定妆图 → 视频提示词
#
# 四个工具都是「启动后台任务」：实现跑在 app/crew/*（director / art_director /
# dp）与 app/media/refs，这里只负责参数校验、挂到 SubAgentRunner、回一句话。
# 没配 runner（测试 / 本地直跑）时退化为同步执行，保证链路可单测。
#
# 视觉锚只产一次、下游逐字复用：风格指南（含外貌 / 环境锚）merge 进
# video_style，是下游所有提示词的唯一来源——所以这里必须 merge 不能覆盖
# （人工选角 voice_casting 与锚存在同一份 JSON 里）。
# =====================================================================

from __future__ import annotations

from langchain_core.tools import tool

from .context import ToolContext


def _parse_notes(notes: str) -> dict[str, str]:
    """把多行「名字: 要求」解析成 {名字: 要求}。

    例：
        林然: 三十五岁男性，深灰风衣，眼神疲惫
        咸亨酒店: 暖黄油灯，木柜台
    """
    out: dict[str, str] = {}
    for line in str(notes or "").splitlines():
        line = line.strip()
        if not line:
            continue
        sep = "：" if "：" in line else (":" if ":" in line else "")
        if not sep:
            continue
        name, _, text = line.partition(sep)
        name = name.strip()
        text = text.strip()
        if name and text:
            out[name] = text
    return out


def build(ctx: ToolContext) -> list:
    """装配剧组域工具。"""
    store, llm, runner = ctx.store, ctx.llm, ctx.runner

    @tool
    def breakdown_scenes(project_id: str, scene_ids: str = "") -> str:
        """启动导演 Agent，将剧本场景拆解为镜头方案。分析每场戏的戏剧目标和节奏需求，设计镜头类型、运镜、光线。在后台运行。参数：project_id=项目 id，scene_ids=场景 id 列表（逗号分隔，可选，不填则拆解全部场景）。"""
        p = ctx.project(project_id)
        version = store.latest_version(p)
        if version is None:
            return "还没有剧本版本，请先生成初稿。"
        script = version.script
        from ...pipeline.story_plan import ensure_plan_budget

        ensure_plan_budget(p, script)
        from ...video.episode_gate import episode_scene_ids

        active = ctx.active_episode(p)
        ep_ids = episode_scene_ids(script, active)
        explicit = [s.strip() for s in scene_ids.split(",") if s.strip()]
        outside = [sid for sid in explicit if sid not in ep_ids]
        if outside:
            return (f"当前只推进第 {active} 集，镜头拆解不能跨集。"
                    f"第 {active} 集可用场景：{'、'.join(ep_ids)}；要换集请先进入那一集。")
        sids = explicit or ep_ids

        # 按集拆镜：用「本集场景 + 本集预算」的子剧本跑导演，
        # 避免把全片 315 秒预算摊到一集、拆出成倍的镜头。
        from ...domain import AdaptationPlan

        sub = script.model_copy(deep=True)
        sub.scenes = [sc for sc in script.scenes if sc.id in sids]
        plan = getattr(script, "adaptation_plan", None)
        if plan is not None:
            target = sum(float(plan.scene_targets.get(sid, 0) or 0) for sid in sids) or 75.0
            sub.adaptation_plan = AdaptationPlan(
                segments=[], target_sec=max(55.0, min(95.0, target)),
                episode_count=1,
                scene_targets={sid: float(plan.scene_targets.get(sid, 0) or 0) for sid in sids},
                hook=plan.hook, rationale=plan.rationale,
            )

        def _run(task):
            from ...crew.director import (
                assign_episodes,
                refine_shot_locations,
                run_director,
            )

            def _progress(msg: str) -> None:
                if runner:
                    runner.update_step(task.id, msg, "running")

            style = store.get_video_style(p.id) or {}
            result = run_director(
                llm, sub,
                adaptation_type=p.adaptation_type,
                visual_style=style.get("visual_style"),
                on_progress=_progress,
            )
            if result.success:
                # 用**全剧本**重排集号与镜头级地点（子剧本只带本集场景）
                refine_shot_locations(script, result.data)
                assign_episodes(result.data, script)
                shots_data = [shot.model_dump() for bd in result.data for shot in bd.shots]
                vv = store.create_video_version(
                    project_id=p.id,
                    shots=shots_data,
                    source_type="agent",
                    label=f"导演拆解·第{active}集",
                    notes=result.summary,
                    episode=active,
                )
                store.set_version_breakdown(version.id, [bd.model_dump() for bd in result.data])
                task.artifacts = {
                    "kind": "breakdown",
                    "project_id": p.id,
                    "episode": active,
                    "video_version_id": vv.id,
                    "scenes": len(result.data),
                    "shots": len(shots_data),
                }
            return result.summary

        task_id = runner.start(f"导演拆解·第{active}集", _run, project_id=p.id) if runner else "local"
        ctx.collector["payloads"].append({
            "type": "sub_agent_started",
            "task_id": task_id,
            "name": f"导演拆解·第{active}集",
            "project_id": p.id,
        })
        return (f"正在把第 {active} 集的 {len(sids)} 个场景拆解成镜头方案；"
                "本集完成并批准出片后，才能进入下一集。")

    @tool
    def generate_style_guide(project_id: str, director_notes: str = "") -> str:
        """启动美术指导 Agent，生成视觉风格指南。包括色彩方案、光线风格、摄影风格、角色造型、环境描述。在后台运行。参数：project_id=项目 id，director_notes=导演额外创意意图（可选）。"""
        p = ctx.project(project_id)
        version = store.latest_version(p)
        if version is None:
            return "还没有剧本版本，请先生成初稿。"
        script = version.script

        def _run(task):
            from ...crew.art_director import run_art_director
            from ...crew.dp import language_for
            from ...crew.lighting import lighting_notes_for_art, reconcile_director_lighting
            from ...domain import SceneBreakdown

            def _progress(msg: str) -> None:
                if runner:
                    runner.update_step(task.id, msg, "running")

            # 视觉锚的语言必须与下游提示词构建一致：从已启用的视频 provider 推断。
            lang = "zh"
            try:
                rows = [r for r in store.list_api_providers(kind="video") if r.enabled]
                if rows:
                    lang = language_for(rows[0].name, script.language)
            except Exception:  # noqa: BLE001
                pass
            style_now = store.get_video_style(p.id) or {}
            bd_raw = store.get_version_breakdown(version.id) or []
            bds = [SceneBreakdown.model_validate(b) for b in bd_raw if isinstance(b, dict)]
            notes = (director_notes or "").strip()
            auto_notes = lighting_notes_for_art(bds)
            combined_notes = "；".join(x for x in (notes, auto_notes) if x)
            result = run_art_director(
                llm, script, director_notes=combined_notes, language=lang,
                visual_style=style_now.get("visual_style"),
                on_progress=_progress,
            )
            if result.success:
                # 风格指南（含角色造型 / 环境描述）随项目持久化，是下游视觉锚的唯一来源。
                # 必须 merge 而不是覆盖：资产库里人工指定的音色（voice_casting）与性别
                # 也存在同一份 JSON 里，整体覆盖会把用户改过的选角冲掉。
                patch = result.data.model_dump()
                # 美术指导**不生产**定妆图注册表，model_dump 永远带一个空
                # reference_images——浅合并会把它 {} 盖进现值，等于清空整个
                # 资产库定妆照（重跑一次风格指南就全丢，2026-11-11 审计发现）。
                patch.pop("reference_images", None)
                patch.pop("character_looks", None)
                patch.pop("character_identity_anchors", None)
                store.merge_video_style(p.id, patch)
                if bds:
                    fixed = reconcile_director_lighting(bds, result.data)
                    if fixed:
                        store.set_version_breakdown(version.id, [bd.model_dump() for bd in bds])
                        if runner:
                            runner.update_step(task.id, f"光源对账：{fixed} 个镜头已跟风格指南统一", "running")
                task.artifacts = {
                    "kind": "style_guide",
                    "project_id": p.id,
                    "characters": len(result.data.character_appearances),
                    "environments": len(result.data.environment_descriptions),
                }
            return result.summary

        task_id = runner.start("美术指导", _run, project_id=p.id) if runner else "local"
        ctx.collector["payloads"].append({
            "type": "sub_agent_started",
            "task_id": task_id,
            "name": "美术指导",
            "project_id": p.id,
        })
        return "正在统一全片的视觉风格（人物造型、环境光线），完成后会自动应用到每个镜头。"

    @tool
    def generate_video_prompts(project_id: str) -> str:
        """启动摄影指导 Agent，为镜头方案中的每个镜头生成视频生成 Prompt（语言跟随视频厂商，MiniMax 用中文）。需要先完成导演场景拆解。在后台运行。参数：project_id=项目 id。"""
        p = ctx.project(project_id)
        version = store.latest_version(p)
        if version is None:
            return "还没有剧本版本，请先生成初稿。"
        script = version.script

        # 只给**当前集**写提示词；本集 breakdown 不在（切回旧集/旧库）时
        # 从该集最新的镜头方案重建，不要求用户重新拆镜。
        from ...video.episode_gate import episode_scene_ids

        active = ctx.active_episode(p)
        ep_ids = set(episode_scene_ids(script, active))
        breakdowns_data = [
            b for b in (store.get_version_breakdown(version.id) or [])
            if b.get("scene_id") in ep_ids
        ]
        if not breakdowns_data:
            vv = ctx.active_video_version(p)
            if vv is not None:
                by_scene: dict[str, list] = {}
                for shot in vv.shots:
                    if isinstance(shot, dict) and shot.get("scene_id") in ep_ids:
                        by_scene.setdefault(str(shot["scene_id"]), []).append(shot)
                breakdowns_data = [
                    {"scene_id": sid, "shots": shots} for sid, shots in by_scene.items()
                ]
        if not breakdowns_data:
            return (f"第 {active} 集还没有完成导演拆解，请先运行「导演拆解」"
                    "（breakdown_scenes）。")
        style_data = store.get_video_style(p.id)

        # 目标视频 provider：决定提示词方言（中文/英文）与单镜时长约束
        target_provider, provider_label, max_duration = "", "", 0.0
        try:
            from ...video import get_registry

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

        def _run(task):
            from ...crew.dp import language_for, run_dp
            from ...domain import SceneBreakdown, StyleGuide

            bds = [SceneBreakdown.model_validate(b) for b in breakdowns_data]
            sg = StyleGuide.model_validate(style_data) if style_data else None
            dp_language = language_for(target_provider, script.language)
            voice_blocks = {}
            try:
                from ...media.audio_design import build_voice_blocks
                from ...media.casting import cast_and_persist

                cast = cast_and_persist(store, p.id, script)
                voice_blocks = build_voice_blocks(
                    script, style_data or {}, cast=cast, language=dp_language,
                )
            except Exception:
                voice_blocks = {}
            from ...crew.action_director import run_action_director

            action_note = ""
            action_result = run_action_director(
                llm, script, breakdowns=bds, style_guide=sg, language=dp_language,
            )
            if action_result.success and isinstance(action_result.data, list):
                bds = action_result.data
                act_meta = action_result.metadata or {}
                if act_meta.get("action_scenes"):
                    action_note = action_result.summary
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
                max_duration=max_duration, voice_blocks=voice_blocks,
            )
            if result.success:
                # 摄影指导只提交草稿，人工批准前不得进入视频任务队列。
                shots_data = [
                    {
                        **s.model_dump(),
                        "prompt_status": "needs_review",
                        "prompt_review_note": "",
                    }
                    for s in result.data
                ]
                previous = ctx.active_video_version(p)
                notes = f"{result.summary}；生成后需逐镜人工批准，才能提交视频任务。"
                if action_note:
                    notes = f"{action_note}；{notes}"
                store.create_video_version(
                    project_id=p.id,
                    shots=shots_data,
                    source_type="agent",
                    label=f"视频提示词待审阅·第{active}集",
                    notes=notes,
                    parent_version_id=previous.id if previous else None,
                    episode=active,
                )
            return f"{action_note}；{result.summary}" if action_note else result.summary

        task_id = runner.start("摄影指导", _run, project_id=p.id) if runner else "local"
        ctx.collector["payloads"].append({
            "type": "sub_agent_started",
            "task_id": task_id,
            "name": "摄影指导",
            "project_id": p.id,
        })
        return (
            "正在为每个镜头撰写视频提示词，完成后请在右侧「视频工作台」逐镜确认，"
            "确认后才会开始出片。"
        )

    @tool
    def generate_reference_assets(project_id: str, notes: str = "", entities: str = "",
                                  provider_id: str = "", model_name: str = "",
                                  location_state_id: str = "") -> str:
        """启动参考资产流水线：为角色与场景生成定妆图，用视觉模型质检后注册为全局视觉参考，供视频生成锁住跨镜一致性。在后台运行。

        参数：project_id=项目 id；entities=只给这些角色/场景出图（逗号或顿号分隔的名字，
        例如「林然,咸亨酒店」），留空=全部；notes=用户写的画面要求，多行，每行「角色名或场景名: 要求」
        （例如「林然: 三十五岁男性，深灰风衣，眼神疲惫」）。notes 会拼进对应角色的 prompt，
        没写到的角色按风格指南里的锚生成。用户点名几个就只生成几个，其余的已有定妆图保持不变。
        """
        p = ctx.project(project_id)
        version = store.latest_version(p)
        if version is None:
            return "还没有剧本版本，请先生成初稿。"
        if store.has_pending_model_choice(p.id, ctx.collector.get("conversation_id") or "", "image"):
            return "请先在模型选择卡上确认，不能在卡片待确认时提交生图。"
        chosen = store.take_confirmed_model_choice(
            p.id, ctx.collector.get("conversation_id") or "", "image")
        if chosen:
            provider_id, model_name = chosen
        elif not (provider_id and model_name):
            from .generation_models import options
            if len(options(store, "image")) > 1:
                return "请先从模型选择卡确认本次图片模型。"
        image_client = None
        if provider_id or model_name:
            if not provider_id or not model_name:
                return "请同时提供已确认的图片厂商 id 和模型名。"
            from .generation_models import resolve
            from ...llm.registry import _from_db_row
            from ...llm.image import build_image_client
            try:
                row, selected = resolve(store, "image", provider_id, model_name)
            except ValueError as e:
                return str(e)
            image_client = build_image_client(_from_db_row(row, override_model=selected))
        script = version.script
        only = [x.strip() for x in str(entities or "").replace("、", ",").split(",") if x.strip()]
        state_id = (location_state_id or "").strip()
        if state_id:
            state = ((store.get_video_style(p.id) or {}).get("location_states") or {}).get(state_id)
            if not state:
                return "场景状态不存在，请先在资产库建立状态。"
            only = [state["location_id"]]

        def _run(task):
            from ...domain import StyleGuide
            from ...media.refs import build_reference_assets

            style_raw = store.get_video_style(p.id)
            guide = StyleGuide.model_validate(style_raw) if style_raw else None

            def _progress(msg: str) -> None:
                if runner:
                    runner.update_step(task.id, msg, "running")

            refs = build_reference_assets(
                script, guide,
                image_client=image_client,
                on_progress=_progress,
                notes=_parse_notes(notes),
                entities=only or None,
                location_state_ids=[state_id] if state_id else None,
                store=store, project_id=p.id,
            )
            if not refs and only:
                _progress("名单里的名字都对不上现有角色/场景，没有生成任何图")
                return "名单都对不上：没有生成任何参考图（没有误烧全量）。请核对角色/场景名字后重试。"
            # 写回风格指南：reference_images 按实体 **深合并**（新图覆盖同实体，
            # 未点名的旧图原样保留）——浅合并会整字典替换，用户点名 2 个角色
            # 实际重生成并覆盖整个资产库（2026-11-11 审计修掉的烧钱行为）。
            # 重读一次现值：生图在后台跑了几分钟，期间可能有人改过风格指南。
            current = store.get_video_style(p.id) or {}
            from ...media.looks import register_generated_images
            patch = register_generated_images(current, script, refs)
            store.merge_video_style(p.id, patch)
            # 返回真正入库的版本 id；同一地点重生图会新建状态，不能把旧地点 id
            # 交给对话卡片，否则它会预览旧基础图，让用户误以为新图没变化。
            registered = {
                item.get("image"): sid
                for registry in (patch.get("character_looks") or {}, patch.get("location_states") or {})
                for sid, item in registry.items() if isinstance(item, dict) and item.get("image")
            }
            names = "、".join(registered.get(url, raw_id) for raw_id, url in refs.items())
            return f"已生成并注册 {len(refs)} 张参考资产：{names}"

        task_id = runner.start("参考资产", _run, project_id=p.id) if runner else "local"
        ctx.collector["payloads"].append({
            "type": "sub_agent_started",
            "task_id": task_id,
            "name": "参考资产",
            "project_id": p.id,
        })
        scope = f"（名单：{'、'.join(only)}）" if only else "（全部角色与场景）"
        return (
            f"正在生成定妆图{scope}，会自动做质量把关。"
            "完成后镜头会自动带上这些参考图，用于锁住跨镜头的角色与场景一致。"
        )

    return [
        breakdown_scenes,
        generate_style_guide,
        generate_reference_assets,
        generate_video_prompts,
    ]
