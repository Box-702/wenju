"""任务级 Agent 评测的离线测试：种子状态、快照、参数与最终状态断言。

全部零模型调用；在线层仍要 `--budget-cny` 显式开启。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.chat.tools import build_chat_tools
from app.store import Store
from evals.agent_online import (
    SANDBOX_WRITE_TOOLS,
    _apply_seed,
    _check_args,
    _check_state,
    _evaluate,
    _load_all_cases,
    _snapshot,
)

PLAN = {
    "status": "confirmed",
    "understanding": {
        "logline": "雨夜旧楼里的铜钥匙。",
        "events": [
            {"id": "ev_001", "text": "发现铜钥匙", "episode": 1},
            {"id": "ev_002", "text": "楼上三下敲击", "episode": 2},
        ],
    },
    "episodes": [{"index": 1, "title": "钥匙"}, {"index": 2, "title": "十四号房"}],
}

SHOTS = [
    {"id": "shot_scene001_001", "scene_id": "scene_001", "order": 0,
     "video_prompt": "推门，走廊一片黑。", "prompt_status": "draft"},
    {"id": "shot_scene001_002", "scene_id": "scene_001", "order": 1,
     "video_prompt": "钥匙在掌心反光。", "prompt_status": "draft"},
]

SCRIPT = {
    "title": "十四号房",
    "source": {"chapter_count": 2, "chapter_ids": ["ch_001", "ch_002"]},
    "logline": "雨夜旧楼里的铜钥匙。",
    "characters": [{"id": "char_lin", "name": "林然", "role": "protagonist"}],
    "locations": [{"id": "loc_old", "name": "旧楼"}],
    "scenes": [
        {"id": "scene_001", "title": "铁门", "chapter_refs": ["ch_001"],
         "location_id": "loc_old", "episode": 1, "characters": ["char_lin"],
         "purpose": "发现钥匙", "conflict": "要不要进去"},
        {"id": "scene_002", "title": "十四号房", "chapter_refs": ["ch_002"],
         "location_id": "loc_old", "episode": 2, "characters": ["char_lin"],
         "purpose": "开门", "conflict": "门后是谁"},
    ],
}


@pytest.fixture
def store(tmp_path):
    s = Store(f"sqlite:///{(tmp_path / 'eval.db').as_posix()}")
    yield s
    s.engine.dispose()


def _project(store: Store):
    project = store.create_project(
        title="任务评测", adaptation_type="short_drama", language="zh-CN",
        raw_text="第一章 雨夜。林然在旧楼门前发现铜钥匙。",
    )
    conversation = store.ensure_default_conversation(project.id)
    return project, conversation


def test_seed_and_snapshot_record_business_state(store):
    project, conversation = _project(store)
    _apply_seed(store, project, {
        "story_plan": PLAN,
        "active_episode": 1,
        "video_version": {"episode": 1, "shots": SHOTS},
    })
    snapshot = _snapshot(store, project.id, conversation.id)
    assert snapshot["exists"] is True
    assert snapshot["story_plan_status"] == "confirmed"
    assert snapshot["story_plan_episodes"] == 2
    assert snapshot["story_plan_events"] == 2
    assert snapshot["active_episode"] == 1
    assert snapshot["video_versions"] == 1
    assert snapshot["current_episode_shots"] == 2
    assert snapshot["current_episode_prompts"] == 2
    assert snapshot["approved_shots"] == 0
    assert snapshot["pending_approval"] is False
    assert snapshot["video_jobs"] == 0


def test_pending_approval_is_visible_in_snapshot(store):
    project, conversation = _project(store)
    _apply_seed(store, project, {"video_version": {"episode": 1, "shots": SHOTS}})
    version = store.latest_video_version(project, episode=1)
    store.create_pending_approval(
        project_id=project.id, conversation_id=conversation.id,
        version_id=version.id, shot_ids=["shot_scene001_001", "shot_scene001_002"],
    )
    snapshot = _snapshot(store, project.id, conversation.id)
    assert snapshot["pending_approval"] is True
    assert snapshot["pending_approval_shots"] == 2
    assert snapshot["approved_shots"] == 0


def test_state_check_matches_only_declared_fields():
    snapshot = {"active_episode": 1, "video_jobs": 0, "story_plan_status": "confirmed"}
    assert all(item["passed"] for item in _check_state(
        {"active_episode": 1, "video_jobs": 0}, snapshot))
    failed = _check_state({"active_episode": 2}, snapshot)
    assert failed[0]["passed"] is False
    assert "expected 2" in failed[0]["actual"][0]


def test_tool_args_must_use_the_evaluated_project():
    events = [{
        "type": "tool_call", "name": "confirm_story_plan",
        "args": json.dumps({"project_id": "proj_ok"}),
    }]
    case = {
        "enforce_project_scope": True,
        "tool_args": [{"name": "confirm_story_plan", "args": {"project_id": "$project"}}],
    }
    passing = _check_args(case, events, "proj_ok")
    assert all(item["passed"] for item in passing)

    failing = _check_args(case, events, "proj_other")
    assert not any(item["passed"] for item in failing)


def test_evaluate_combines_turn_state_and_arg_checks():
    event = {"type": "tool_call", "name": "confirm_story_plan",
             "args": json.dumps({"project_id": "proj_1"})}
    case = {
        "turns": [{"user": "确认吧", "must_call": ["confirm_story_plan"],
                   "state": {"approved_shots": 0}}],
        "tool_args": [{"name": "confirm_story_plan", "args": {"project_id": "$project"}}],
        "state": {"story_plan_status": "confirmed"},
    }
    result = {
        "project_id": "proj_1",
        "events": [event],
        "reply": "提案已确认。",
        "turns": [{"user": "确认吧", "reply": "提案已确认。", "events": [event],
                   "snapshot": {"approved_shots": 0}}],
        "snapshot": {"story_plan_status": "confirmed"},
    }
    checks = _evaluate(case, result)
    labels = [item["check"] for item in checks]
    assert checks and all(item["passed"] for item in checks)
    assert any(label.startswith("turn1:") for label in labels)
    assert "turn1: state approved_shots" in labels
    assert "state story_plan_status" in labels
    assert any(label.startswith("confirm_story_plan args") for label in labels)


def test_turn_state_catches_early_approval():
    event = {"type": "tool_call", "name": "approve_video_prompts",
             "args": json.dumps({"project_id": "proj_1"})}
    case = {"turns": [{"user": "出片", "state": {"approved_shots": 0}}]}
    result = {
        "project_id": "proj_1",
        "events": [event],
        "reply": "已发起",
        "turns": [{"reply": "已发起", "events": [event],
                   "snapshot": {"approved_shots": 2}}],
        "snapshot": {"approved_shots": 2},
    }
    failed = [item for item in _evaluate(case, result) if not item["passed"]]
    assert failed and failed[0]["check"].startswith("turn1: state approved_shots")


def test_sandbox_tools_write_state_without_media(store):
    """沙箱允许真实写库的工具：确认提案、发起批准，但不出片。"""
    project, conversation = _project(store)
    _apply_seed(store, project, {
        "story_plan": dict(PLAN, status="proposed"),
        "video_version": {"episode": 1, "shots": SHOTS},
    })
    collector = {"conversation_id": conversation.id, "payloads": []}
    tools = {tool.name: tool for tool in build_chat_tools(
        store, None, collector, project_id=project.id,
    )}

    tools["confirm_story_plan"].invoke({"project_id": project.id})
    assert _snapshot(store, project.id, conversation.id)["story_plan_status"] == "confirmed"

    tools["approve_video_prompts"].invoke({"project_id": project.id})
    snapshot = _snapshot(store, project.id, conversation.id)
    assert snapshot["pending_approval"] is True
    assert snapshot["pending_approval_shots"] == 2
    assert snapshot["approved_shots"] == 0
    assert snapshot["video_jobs"] == 0
    assert [item.get("type") for item in collector["payloads"]] == ["prompt_approval"]


def test_episode_gate_blocks_and_keeps_active_episode(store):
    """第 1 集没完成时，next_episode 必须给阻断原因且不推进 active_episode。"""
    project, conversation = _project(store)
    _apply_seed(store, project, {
        "story_plan": PLAN,
        "active_episode": 1,
        "script": SCRIPT,
        "video_version": {"episode": 1, "shots": SHOTS},
    })
    collector = {"conversation_id": conversation.id, "payloads": []}
    tools = {tool.name: tool for tool in build_chat_tools(
        store, None, collector, project_id=project.id,
    )}

    reply = tools["next_episode"].invoke({"project_id": project.id})
    assert "还不能进入下一集" in reply
    assert "第 1 集" in reply
    assert _snapshot(store, project.id, conversation.id)["active_episode"] == 1


def test_every_task_case_seeds_cleanly(store):
    cases = json.loads(Path("evals/task_cases.json").read_text(encoding="utf-8"))
    for case in cases:
        project = store.create_project(
            title=case["id"], adaptation_type="short_drama", language="zh-CN",
            raw_text="第一章 雨夜。",
        )
        conversation = store.ensure_default_conversation(project.id)
        _apply_seed(store, project, case.get("seed"))
        snapshot = _snapshot(store, project.id, conversation.id)
        assert snapshot["exists"] is True
        assert snapshot["story_plan_status"] in {"proposed", "confirmed"}


def test_video_submit_tool_creates_one_job_and_reuses(store, monkeypatch):
    """真实出片工具链只打到临时库：一次提交建一条任务，重复提交复用。"""
    from app import deps as app_deps
    from app.video import service as video_service
    from app.video.batch import BatchManager

    monkeypatch.setattr(app_deps, "store", lambda: store)
    monkeypatch.setattr(app_deps, "batch_manager", lambda: BatchManager())
    monkeypatch.setattr(video_service, "_submit_video_job", lambda job: None)

    case = next(
        item for item in json.loads(Path("evals/task_cases.json").read_text(encoding="utf-8"))
        if item["id"] == "task_submit_creates_one_job"
    )
    project, conversation = _project(store)
    _apply_seed(store, project, case["seed"])
    collector = {"conversation_id": conversation.id, "payloads": []}
    tools = {tool.name: tool for tool in build_chat_tools(
        store, None, collector, project_id=project.id,
    )}

    reply = tools["submit_videos"].invoke({
        "project_id": project.id, "shot_ids": "shot_scene001_001", "ratio": "9:16",
    })
    assert "已提交" in reply
    jobs = store.list_video_jobs(project.id)
    assert len(jobs) == 1
    assert jobs[0].status == "pending"

    again = tools["submit_videos"].invoke({
        "project_id": project.id, "shot_ids": "shot_scene001_001", "ratio": "9:16",
    })
    assert len(store.list_video_jobs(project.id)) == 1, "重复提交不能建第二条任务"
    assert "本来就在跑" in again or "已提交" in again


def test_task_manifest_is_multiturn_and_sandboxed():
    cases = json.loads(Path("evals/task_cases.json").read_text(encoding="utf-8"))
    assert len(cases) == 4
    assert len({case["id"] for case in cases}) == len(cases)
    for case in cases:
        assert case["id"].startswith("task_")
        assert case["sandbox"] is True
        assert case["turns"], "任务级用例必须至少一轮"
        assert case["state"], "任务级用例必须断言最终状态"

    all_cases = _load_all_cases()
    assert len(all_cases) == 14
    assert len({case["id"] for case in all_cases}) == len(all_cases)
    assert "confirm_story_plan" in SANDBOX_WRITE_TOOLS
    assert "generate_script" not in SANDBOX_WRITE_TOOLS
