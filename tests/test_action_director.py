# =====================================================================
# test_action_director.py —— 动作指导 skill / 空间朝向连续性 / 动作过载审计
#
# 锁死 2026-12-27 出片复盘结论：
#   - 单人冗余编号（孙悟空1号/玉帝1号）必须被清理；多人同号（天兵1号/2号）保留；
#   - 环境锚与正文状态冲突（长案翻倒 vs 长案陈列）必须消解；
#   - 动作场次才触发动作指导；只改四个文字字段，不改镜头数量/顺序；
#   - 强动作/碰撞过多、单主体左右两侧包抄进入确定性审计；
#   - 无模型时退化为编号清理，不阻断提示词链路。
# =====================================================================

from __future__ import annotations

from types import SimpleNamespace

from app.crew.action_director import (
    ActionDirectorAgent,
    is_action_scene,
    run_action_director,
    sanitize_risky_physics,
    strip_conflicting_anchor_clauses,
    strip_redundant_subject_numbers,
)
from app.crew.dp import DPAgent
from app.crew.dramaturgy import audit_video_prompt
from app.domain import (
    CameraMovement,
    Character,
    Location,
    Scene,
    SceneBreakdown,
    Script,
    ScriptBeat,
    Shot,
    Source,
    StyleGuide,
)


def _script() -> Script:
    return Script(
        title="大闹天宫",
        logline="孙悟空大闹蟠桃会，天兵下界围剿。",
        source=Source(chapter_count=1, chapter_ids=["ch_001"]),
        characters=[
            Character(id="char_001", name="孙悟空"),
            Character(id="char_002", name="玉帝"),
            Character(id="char_007", name="天兵"),
        ],
        locations=[
            Location(id="loc_001", name="蟠桃会"),
            Location(id="loc_003", name="花果山"),
        ],
        scenes=[
            Scene(
                id="scene_001", title="蟠桃会宣言", chapter_refs=["ch_001"],
                location_id="loc_001", characters=["char_001", "char_002"],
                purpose="孙悟空挑衅天庭", conflict="偷桃盗丹与天规冲突",
                beats=[
                    ScriptBeat(id="beat_001", type="action", text="孙悟空从梁上翻身落下，蹲在长案前。"),
                    ScriptBeat(id="beat_002", type="dialogue", speaker="char_001", line="这蟠桃会，俺老孙来搅一搅！"),
                ],
            ),
            Scene(
                id="scene_002", title="花果山迎战天兵", chapter_refs=["ch_001"],
                location_id="loc_003", characters=["char_001", "char_007"],
                purpose="孙悟空击退天兵", conflict="天兵围剿花果山",
                beats=[
                    ScriptBeat(id="beat_003", type="action", text="天兵举枪包抄，孙悟空跃起横扫金箍棒，天兵倒翻。"),
                    ScriptBeat(id="beat_004", type="action", text="孙悟空翻身落地，单脚站定，金箍棒斜指地面。"),
                ],
            ),
        ],
    )


def _breakdowns(script: Script) -> list[SceneBreakdown]:
    return [
        SceneBreakdown(
            scene_id="scene_001",
            shots=[
                Shot(
                    id="shot_scene_001_000", scene_id="scene_001", order=0,
                    duration_sec=4.0, camera=CameraMovement(type="static"),
                    subject="孙悟空宣言", action="孙悟空1号抬手指向殿顶，开口宣言。",
                    spatial="孙悟空1号站在画面中央，面朝镜头，长案在身后。",
                    final_frame="孙悟空手指殿顶，烛火倾斜。",
                ),
            ],
        ),
        SceneBreakdown(
            scene_id="scene_002",
            shots=[
                Shot(
                    id="shot_scene_002_005", scene_id="scene_002", order=0,
                    duration_sec=4.0, camera=CameraMovement(type="static"),
                    subject="孙悟空跃起横扫",
                    action="孙悟空2号从画面中部落下，天兵1号从画面左右两侧包抄，孙悟空跃起横扫，踢翻前排天兵，天兵1号倒翻滚落山坡。",
                    spatial="孙悟空2号在画面中部石台，天兵1号在画面左右两侧，距离四米。",
                    final_frame="孙悟空单脚落地，天兵倒在山坡下。",
                ),
                Shot(
                    id="shot_scene_002_006", scene_id="scene_002", order=1,
                    duration_sec=4.0, camera=CameraMovement(type="static"),
                    subject="孙悟空收势",
                    action="孙悟空2号站在石台上，金箍棒斜指地面。",
                    spatial="孙悟空2号在画面中上部石台，面朝画右。",
                    final_frame="孙悟空立于石台，金箍棒斜指画右。",
                ),
            ],
        ),
    ]


def test_strip_redundant_subject_numbers_single_vs_generic_multi():
    names = ["孙悟空", "玉帝", "观音"]
    text = "孙悟空2号从画面中部落下，玉帝1号在画面左侧，背景天兵2号在后方。"
    out = strip_redundant_subject_numbers(text, names)
    assert "孙悟空2号" not in out and "孙悟空" in out
    assert "玉帝1号" not in out and "玉帝" in out
    assert "天兵2号" not in out and "背景天兵" in out
    # 多个同类天兵编号需要保留（区分个体）
    multi = "天兵1号从画左举枪，天兵2号从画右后退；孙悟空1号跃起。"
    out2 = strip_redundant_subject_numbers(multi, names)
    assert "天兵1号" in out2 and "天兵2号" in out2
    assert "孙悟空1号" not in out2 and "孙悟空跃起" in out2
    # 省略主语的并列编号要展开后保留两号；孤立残留（天兵、2号）要清成天兵
    short = strip_redundant_subject_numbers("天兵1号、2号从两侧包抄，孙悟空2号跃起。", names)
    assert "天兵1号、天兵2号" in short and "孙悟空跃起" in short
    orphan = strip_redundant_subject_numbers("天兵、2号从坡上冲来。", names)
    assert orphan == "天兵从坡上冲来。"


def test_strip_conflicting_anchor_clauses_drops_stale_table_state():
    env = "云台玉阶的仙宴，长案陈列玉盘与烛台，丹炉敞口散出金光。"
    body = "孙悟空落地时长案翻倒在前景，蟠桃滚落一地。"
    out = strip_conflicting_anchor_clauses(env, body)
    assert "长案陈列" not in out
    assert "丹炉敞口散出金光" in out
    # 无冲突时原样返回
    assert strip_conflicting_anchor_clauses(env, "孙悟空蹲在长案前。") == env



def test_sanitize_risky_physics_replaces_armor_detachment():
    out = sanitize_risky_physics("被踢者向两侧倒出，甲胄滚落山石，金属反光一闪。")
    assert "甲胄" not in out and "脱" not in out
    assert "身体砸向山石" in out
    sound = sanitize_risky_physics("3.1秒 甲胄滚落山石的金属碰撞声。")
    assert "甲胄" not in sound and "身体撞地的闷响" in sound
    fall = sanitize_risky_physics("甲胄从身上脱落，滚落山石。")
    assert "甲胄" not in fall and "身体砸向山石" in fall
    slope = sanitize_risky_physics("3.4秒 甲胄沿坡滚落的连续磕碰。")
    assert "甲胄" not in slope and "身体滚落的闷响" in slope

def test_is_action_scene_detects_fight_not_dialogue():
    script = _script()
    bds = _breakdowns(script)
    scene_map = {sc.id: sc for sc in script.scenes}
    assert is_action_scene(bds[1], scene_map["scene_002"]) is True
    # scene_001 只有翻身落下 + 宣言（动作动词不足 3 个）——不是打斗场
    assert is_action_scene(bds[0], scene_map["scene_001"]) is False


def test_action_director_merges_fields_and_cleans_numbers():
    script = _script()
    bds = _breakdowns(script)
    original_non_action = bds[0].shots[0].model_dump()
    original_shot_count = sum(len(bd.shots) for bd in bds)

    agent = ActionDirectorAgent.__new__(ActionDirectorAgent)
    agent.llm = SimpleNamespace(available=True)
    captured: list[str] = []

    def fake_invoke(system: str, user: str) -> dict:
        captured.append(user)
        return {
            "scenes": [{
                "scene_id": "scene_002",
                "blocking_axis": "悟空在画面左侧面向画右的天兵",
                "shots": [{
                    "id": "shot_scene_002_005",
                    "action": "孙悟空1号跃起横扫一棒，震退前排天兵。",
                    "spatial": "悟空从画面中部的石台跃到前景中央，面朝画右；天兵1号在画右后退，彼此相距两米。",
                    "background_action": "后排天兵举枪后撤半步。",
                    "final_frame": "悟空单脚落地，金箍棒斜指画面右侧，天兵退到画右坡下。",
                }, {
                    "id": "shot_scene_002_006",
                    "action": "孙悟空站在石台上收势，金箍棒斜指地面。",
                    "spatial": "悟空在画面中左，天兵1号已退到画右后景。",
                    "background_action": "",
                    "final_frame": "悟空立于画面中左，金箍棒斜指画右。",
                }, {
                    "id": "shot_not_exists",
                    "action": "不该被写入",
                }],
            }]
        }

    agent._invoke_json = fake_invoke  # type: ignore[method-assign]
    result = agent.run(script, breakdowns=bds, language="zh")

    assert result.success
    assert result.metadata["action_scenes"] == 1
    assert result.metadata["llm_called"] is True
    assert result.metadata["rewritten_shots"] == 2
    assert result.metadata["changed"] is True
    # 只改动作场次的两个镜头，不改数量/其他场次
    updated = result.data
    assert sum(len(bd.shots) for bd in updated) == original_shot_count
    # 非动作场次只允许发生确定性编号清理，其余字段保持原样
    assert updated[0].shots[0].action == "孙悟空抬手指向殿顶，开口宣言。"
    assert updated[0].shots[0].spatial == "孙悟空站在画面中央，面朝镜头，长案在身后。"
    assert original_non_action["subject"] == updated[0].shots[0].subject
    s1, s2 = updated[1].shots
    assert "跃起横扫一棒" in s1.action
    assert "孙悟空1号" not in s1.action and "孙悟空" in s1.action
    assert "面朝画右" in s1.spatial
    assert "天兵1号" not in s1.spatial and "天兵" in s1.spatial
    assert s2.background_action == ""
    assert "收势" in s2.action
    # 输入提示带上了动作场次与镜头 id，没把对话场拖进来
    assert captured and "scene_002" in captured[0]
    assert "scene_001" not in captured[0]


def test_action_director_repairs_overloaded_action_and_height_jump_once():
    script = _script()
    bds = _breakdowns(script)
    agent = ActionDirectorAgent.__new__(ActionDirectorAgent)
    agent.llm = SimpleNamespace(available=True)
    prompts: list[str] = []

    def fake_invoke(system: str, user: str) -> dict:
        prompts.append(user)
        if len(prompts) == 1:
            return {
                "scenes": [{"scene_id": "scene_002", "shots": [{
                    "id": "shot_scene_002_005",
                    "action": "天兵举枪冲上坡，悟空纵身跃起，金箍棒横扫，枪戟断成两截，天兵倒翻滚落山坡。",
                    "spatial": "天兵从画面下方山坡冲上来，悟空中部跃起横扫。",
                    "background_action": "后排天兵举枪。",
                    "final_frame": "悟空单脚落地。",
                }, {
                    "id": "shot_scene_002_006",
                    "action": "悟空站在山石顶端收势。",
                    "spatial": "悟空在画面中上部山石顶端，离地约四米，面朝画下。",
                    "background_action": "",
                    "final_frame": "悟空立于石顶。",
                }]}],
            }
        # 第二次是定向修复：确认把过载与位置不承接传给了模型
        assert "动作过载" in user and "位置不承接" in user, user
        return {
            "scenes": [{"scene_id": "scene_002", "shots": [{
                "id": "shot_scene_002_005",
                "action": "悟空跃起横扫金箍棒，前排天兵被击退倒地。",
                "spatial": "天兵从画面下方山坡冲来；悟空从画面中部石台跃起横扫，落回石台边缘。",
                "background_action": "后排天兵举枪迟疑。",
                "final_frame": "悟空落在画面中部石台边缘。",
            }, {
                "id": "shot_scene_002_006",
                "action": "悟空跃上山石顶端收势。",
                "spatial": "悟空从石台边缘跃上画面中上部山石顶端（离地约四米），面朝画下。",
                "background_action": "",
                "final_frame": "悟空立于石顶，面朝画下。",
            }]}],
        }

    agent._invoke_json = fake_invoke  # type: ignore[method-assign]
    result = agent.run(script, breakdowns=bds, language="zh")
    assert len(prompts) == 2
    assert result.metadata["repair_called"] is True
    assert result.metadata["repaired_shots"] == 2
    s1, s2 = result.data[1].shots
    assert "击退倒地" in s1.action and "滚落" not in s1.action
    assert "跃上" in s2.spatial and "离地约四米" in s2.spatial


def test_action_director_fallback_without_llm_cleans_numbers():
    script = _script()
    bds = _breakdowns(script)
    llm = SimpleNamespace(available=False)
    result = run_action_director(llm, script, breakdowns=bds, language="zh")
    assert result.success
    assert result.metadata["action_scenes"] == 1
    assert result.metadata["llm_called"] is False
    assert "无模型回退" in result.summary
    s1, s2 = result.data[1].shots
    assert "孙悟空2号" not in s1.action
    assert "孙悟空2号" not in s2.spatial
    assert "天兵1号" not in s1.spatial  # 单个天兵编号被清理
    assert "孙悟空2号" not in result.data[0].shots[0].action


def test_action_director_skips_when_no_action_scene():
    script = _script()
    # 只保留对话场，删掉动作场 -> 不应调用模型
    script.scenes = [script.scenes[0]]
    bds = [SceneBreakdown(scene_id="scene_001", shots=[
        Shot(id="shot_scene_001_000", scene_id="scene_001", order=0,
             action="孙悟空抬手指向殿顶，开口宣言。", duration_sec=4.0)
    ])]
    agent = ActionDirectorAgent.__new__(ActionDirectorAgent)
    agent.llm = SimpleNamespace(available=True)
    called = {"n": 0}

    def boom(*args, **kwargs):
        called["n"] += 1
        return {}

    agent._invoke_json = boom  # type: ignore[method-assign]
    result = agent.run(script, breakdowns=bds, language="zh")
    assert result.success
    assert result.metadata["action_scenes"] == 0
    assert result.metadata["llm_called"] is False
    assert called["n"] == 0


def test_audit_flags_action_overload_and_sides_contradiction():
    prompt = (
        "孙悟空跃起横扫，金箍棒撞上枪杆，枪杆断成两截，第二支枪被扫飞，"
        "天兵倒翻滚落山坡，孙悟空落地后又一脚踹向后退的敌兵；天兵从画面左右两侧向中心包抄。"
    )
    issues = audit_video_prompt({"video_prompt": prompt})
    assert any("动作过载" in i for i in issues), issues
    assert any("方位矛盾" in i for i in issues), issues


def test_dp_fallback_cleans_numbers_and_stale_anchor_clause():
    script = _script()
    guide = StyleGuide(
        character_appearances={"char_001": "青年猴王，赤金锁子甲"},
        environment_descriptions={"loc_001": "长案陈列玉盘与烛台，丹炉敞口散出金光。"},
    )
    shot = Shot(
        id="shot_scene_001_000", scene_id="scene_001", order=0,
        duration_sec=4.0, subject="孙悟空落地",
        action="孙悟空1号从梁上翻身落下，长案翻倒在前景。",
        final_frame="孙悟空蹲在长案前。",
    )
    agent = DPAgent.__new__(DPAgent)
    result = agent._fallback([shot], script, "写实电影质感", "zh", guide)
    prompt = result.data[0].video_prompt
    assert "孙悟空1号" not in prompt
    assert "长案陈列" not in prompt
    assert "长案翻倒" in prompt
