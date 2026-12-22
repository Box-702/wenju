# =====================================================================
# test_task_output_records.py —— 剧组任务产出记录与进度步骤回归
#
# 锁三件事：
#   1. 导演拆解 / 美术指导在后台任务里上报真实步骤（不再是空 steps）；
#   2. 两个剧组工具把产物定位写进 task.artifacts（导演→video_version_id，
#      美术指导→style_guide 标记），任务卡据此提供「查看产出」；
#   3. artifacts 随任务快照落库，重启后仍可读。
# =====================================================================

from __future__ import annotations

import time

from app.agent.tasks import SubAgentRunner
from app.chat.tools.context import ToolContext
from app.chat.tools.crew import build as build_crew_tools
from app.crew.art_director import ArtDirectorAgent
from app.crew.base import CrewTaskResult
from app.crew.director import DirectorAgent
from app.domain import (
    CameraMovement,
    Character,
    Location,
    Scene,
    SceneBreakdown,
    Script,
    Shot,
    Source,
    StyleGuide,
)


def _script() -> Script:
    return Script(
        title="测试剧",
        logline="一行梗概",
        themes=["悬疑"],
        source=Source(chapter_count=1, chapter_ids=["ch_001"]),
        characters=[Character(id="char_a", name="齐夏")],
        locations=[Location(id="loc_room", name="密室")],
        scenes=[Scene(
            id="scene_001", title="第一场", chapter_refs=["ch_001"],
            location_id="loc_room", characters=["char_a"], purpose="建立冲突", conflict="对峙",
        )],
    )


class _AvailableLLM:
    available = True

    def chat(self):  # pragma: no cover - 测试只走被替换的方法
        raise RuntimeError("不应调用真实模型")


# ---------- 真实 Agent 的进度回调 ----------


def test_director_run_reports_progress_steps():
    agent = DirectorAgent.__new__(DirectorAgent)
    agent.llm = _AvailableLLM()

    def fake_design(script, batch, adaptation_type, visual_style, default_pacing, order, critique=None):
        bds = [SceneBreakdown(scene_id=sc.id, shots=[
            Shot(
                id=f"shot_{sc.id}_000", scene_id=sc.id, order=order, duration_sec=5,
                subject="齐夏", action="推门", cut_reason="起点", reference_group="room",
                camera=CameraMovement(type="dolly"),
            ),
        ]) for sc in batch]
        return bds, order + len(bds)

    agent._design_batch = fake_design
    agent._validate_continuity = lambda *a, **k: []
    messages: list[str] = []
    result = agent.run(_script(), on_progress=messages.append)
    assert result.success
    assert "准备拆解 1 个场景" in messages
    assert any(m.startswith("设计镜头：第一场") for m in messages)
    assert "连续性校验" in messages
    assert "时长与运镜校准" in messages


def test_art_director_run_reports_progress_steps():
    agent = ArtDirectorAgent.__new__(ArtDirectorAgent)
    agent.llm = _AvailableLLM()
    agent._build_prompt = lambda *a, **k: "prompt"
    agent._invoke_json = lambda *a, **k: {"ok": True}
    agent._parse_guide = lambda raw, script, visual_style=None: StyleGuide(
        character_appearances={"char_a": "短发"},
        environment_descriptions={"loc_room": "密室"},
    )
    messages: list[str] = []
    result = agent.run(_script(), on_progress=messages.append)
    assert result.success
    assert messages[:3] == ["分析剧本与画风", "撰写视觉风格指南", "校验视觉锚"]


# ---------- 剧组工具写入 artifacts ----------


def test_crew_tools_record_artifacts_and_steps(store, llm, monkeypatch):
    project = store.create_project(
        title="测试剧", adaptation_type="short_drama", language="zh", raw_text="原文。",
    )
    script = _script()
    version = store.create_version(
        project, script, source_type="generation", label="初稿", set_current=True,
    )
    runner = SubAgentRunner()
    collector = {"project_id": None, "payloads": []}
    tools = {
        t.name: t for t in build_crew_tools(
            ToolContext(store=store, llm=llm, collector=collector, runner=runner)
        )
    }

    def fake_director(llm, sub, **kwargs):
        kwargs["on_progress"]("设计镜头：第一场")
        bd = SceneBreakdown(scene_id="scene_001", shots=[Shot(
            id="shot_scene_001_000", scene_id="scene_001", order=0, duration_sec=5,
            subject="齐夏", action="推门", cut_reason="起点", reference_group="room",
            camera=CameraMovement(type="static"),
        )])
        return CrewTaskResult(data=[bd], summary="导演完成拆解（共 1 镜）")

    def fake_art(llm, script, **kwargs):
        kwargs["on_progress"]("撰写视觉风格指南")
        return CrewTaskResult(
            data=StyleGuide(
                character_appearances={"char_a": "短发"},
                environment_descriptions={"loc_room": "密室"},
            ),
            summary="美术指导完成风格指南",
        )

    import app.crew.art_director as art_mod
    import app.crew.director as dir_mod

    monkeypatch.setattr(dir_mod, "run_director", fake_director)
    monkeypatch.setattr(art_mod, "run_art_director", fake_art)

    tools["breakdown_scenes"].invoke({"project_id": project.id})
    tools["generate_style_guide"].invoke({"project_id": project.id})
    done = {}
    deadline = time.time() + 5
    tasks = [p for p in collector["payloads"] if p.get("type") == "sub_agent_started"]
    assert len(tasks) == 2
    while time.time() < deadline and len(done) < 2:
        for payload in tasks:
            task = runner.get(payload["task_id"])
            if task and task.status == "done":
                done[payload["name"]] = task
        time.sleep(0.01)
    assert len(done) == 2

    director_task = done["导演拆解·第1集"]
    assert director_task.artifacts["kind"] == "breakdown"
    assert director_task.artifacts["project_id"] == project.id
    assert director_task.artifacts["shots"] == 1
    assert director_task.artifacts["video_version_id"]
    assert director_task.artifacts["episode"] == 1
    assert [s.label for s in director_task.steps] == ["设计镜头：第一场"]
    versions = store.list_video_versions(project.id)
    assert any(v.id == director_task.artifacts["video_version_id"] for v in versions)
    assert len(store.get_version_breakdown(version.id)) == 1

    style_task = done["美术指导"]
    assert style_task.artifacts == {
        "kind": "style_guide",
        "project_id": project.id,
        "characters": 1,
        "environments": 1,
    }
    assert [s.label for s in style_task.steps] == ["撰写视觉风格指南"]
    assert store.get_video_style(project.id)["character_appearances"]["char_a"] == "短发"


# ---------- artifacts 落库 ----------


def test_subagent_task_artifacts_roundtrip(store):
    store.save_subagent_task({
        "id": "task_0009", "name": "导演拆解·第1集", "status": "done",
        "project_id": "proj_x",
        "steps": [{"label": "设计镜头：第一场", "status": "running", "detail": ""}],
        "result": "导演完成拆解（共 1 镜）",
        "artifacts": {"kind": "breakdown", "video_version_id": "vver_abc", "shots": 1},
        "created_at": "2026-12-21T13:50:09+00:00", "finished_at": None,
    })
    row = store.get_subagent_task("task_0009")
    assert row is not None
    assert row["artifacts"]["kind"] == "breakdown"
    assert row["artifacts"]["video_version_id"] == "vver_abc"
    listed = store.list_subagent_tasks()
    assert any(t["id"] == "task_0009" and t["artifacts"]["shots"] == 1 for t in listed)
