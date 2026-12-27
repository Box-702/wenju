# =====================================================================
# test_audio_design.py —— 描述驱动音画同生（D-120）
#
# 覆盖新架构三件事：
#   1. build_voice_blocks：每角色一条确定性音色块，用户 voice_note 优先，
#      内置音色走固定描述，发现/克隆音色按标签+性别兜底；
#   2. DP 装配：有台词的角色把音色块逐字注入本镜提示词，且不同镜头一致；
#   3. 默认提交侧不再合成 TTS 样音（由 test_voice_casting 守门）。
# =====================================================================

from __future__ import annotations

from app.crew.dp import DPAgent
from app.domain import (
    CameraMovement,
    Character,
    Location,
    Scene,
    Script,
    ScriptBeat,
    Shot,
    Source,
)
from app.media.audio_design import build_voice_blocks, voice_block


def _script() -> Script:
    return Script(
        title="音色测试", version="1.0", language="zh-CN", logline="两人对话。",
        source=Source(chapter_count=1, chapter_ids=["ch_001"]),
        characters=[
            Character(id="char_001", name="林远", gender="male"),
            Character(id="char_002", name="苏晴", gender="female"),
        ],
        locations=[Location(id="loc_001", name="书房")],
        scenes=[Scene(
            id="scene_001", title="第一场", chapter_refs=["ch_001"],
            location_id="loc_001", characters=["char_001", "char_002"],
            purpose="p", conflict="c",
            beats=[
                ScriptBeat(id="beat_001", type="dialogue", speaker="char_001", line="你来了。"),
                ScriptBeat(id="beat_002", type="dialogue", speaker="char_002", line="我来了。"),
            ],
        )],
    )


def test_voice_block_builtin_and_note_priority():
    assert "磁性" in voice_block("male-qn-badao")
    assert "低沉" in voice_block("male-qn-badao")
    # 用户写的声音描述原样优先，不套模板
    assert voice_block("male-qn-badao", note="低沉沙哑，像抽了二十年烟") == "低沉沙哑，像抽了二十年烟"
    # 发现/克隆音色：有显示名按显示名兜底，没有就按性别兜底
    assert "专属音色" in voice_block("custom_abc", label="孔乙己专属音色", gender="male")
    assert "男声" in voice_block("male-custom-1", gender="male")
    # 英文版不混入中文
    en = voice_block("male-qn-badao", language="en")
    assert "Adult male voice" in en and "低沉" not in en


def test_build_voice_blocks_is_stable_and_keyed_by_char_id():
    script = _script()
    style = {"voice_casting": {"char_001": "male-qn-qingse"},
             "voice_notes": {"char_002": "轻柔的少女嗓音"}}
    blocks = build_voice_blocks(script, style)
    assert set(blocks) == {"char_001", "char_002"}
    assert "青涩" in blocks["char_001"]
    assert blocks["char_002"] == "轻柔的少女嗓音"
    # 同一份输入两次产出逐字一致（音色块冻结）
    assert build_voice_blocks(script, style) == blocks


def test_dp_injects_voice_block_for_speaking_shot_only():
    script = _script()
    style = {"voice_casting": {"char_001": "male-qn-qingse"},
             "voice_notes": {"char_002": "轻柔的少女嗓音"}}
    blocks = build_voice_blocks(script, style)
    shots = [
        Shot(id="shot_scene_001_000", scene_id="scene_001", order=0,
             camera=CameraMovement(), dialogue_ref="beat_001"),
        Shot(id="shot_scene_001_001", scene_id="scene_001", order=1,
             camera=CameraMovement()),
    ]
    raw = {"scenes": [{"scene_id": "scene_001", "shots": [
        {"shot_id": "shot_scene_001_000", "characters": ["林远"],
         "prompt_body": "林远推门进来，站在门口。他抬头看向屋里。"},
        {"shot_id": "shot_scene_001_001", "characters": ["苏晴"],
         "prompt_body": "苏晴低头整理桌上的书。"},
    ]}]}
    out = DPAgent.__new__(DPAgent)._apply(
        shots, raw, script, "", None, voice_blocks=blocks,
    )
    a, b = out[0].video_prompt, out[1].video_prompt
    assert "林远说话：「你来了。」" in a
    assert "林远的嗓音：青年男声，音色清亮偏青涩" in a
    assert "苏晴的嗓音" not in a, "不说话的角色不注音色块"
    assert "嗓音" not in b, "无台词镜头不该被塞音色块"


def test_dp_voice_block_frozen_across_shots():
    """同一角色在两个说话镜头里的音色块必须逐字相同。"""
    script = _script()
    style = {"voice_casting": {"char_001": "male-qn-badao"}}
    blocks = build_voice_blocks(script, style)
    desc = blocks["char_001"]
    shots = [
        Shot(id="shot_scene_001_000", scene_id="scene_001", order=0,
             camera=CameraMovement(), dialogue_ref="beat_001"),
        Shot(id="shot_scene_001_001", scene_id="scene_001", order=1,
             camera=CameraMovement(), dialogue_ref="beat_001"),
    ]
    raw = {"scenes": [{"scene_id": "scene_001", "shots": [
        {"shot_id": "shot_scene_001_000", "characters": ["林远"],
         "prompt_body": "林远站在门边，抬头。"},
        {"shot_id": "shot_scene_001_001", "characters": ["林远"],
         "prompt_body": "林远靠在窗边，垂眼。"},
    ]}]}
    out = DPAgent.__new__(DPAgent)._apply(
        shots, raw, script, "", None, voice_blocks=blocks,
    )
    assert out[0].video_prompt.count(desc) == 1
    assert out[1].video_prompt.count(desc) == 1
    assert desc in out[0].video_prompt and desc in out[1].video_prompt
