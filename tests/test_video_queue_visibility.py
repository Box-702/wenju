# =====================================================================
# test_video_queue_visibility.py —— 出片队列可见性（用户要求：接口调用后不能黑盒）
#
# 锁死：
#   1. 批次/任务接口返回当前阶段、耗时、厂商进度、stuck 判定与剩余数量；
#   2. 卡住阈值只在保守时间后触发（不误报正常排队）；
#   3. 服务重启后内存批次丢失，仍能从 DB 在途任务重建只读进度；
#   4. 重启恢复不冒充可操作批次（id 为 None）。
# =====================================================================

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.api as api_mod
import app.api.video as video_api
import app.deps as app_deps
from app.agent.tasks import SubAgentRunner
from app.main import create_app
from app.video.batch import Batch, BatchManager


class _FakeVideoManager:
    """只提供 API 进度层用到的 snapshot / on_complete，不真的起线程。"""

    def __init__(self) -> None:
        self.snapshots: dict[str, dict] = {}
        self.callbacks: list = []

    def snapshot(self, job_id: str):
        return self.snapshots.get(job_id)

    def on_complete(self, callback) -> None:
        self.callbacks.append(callback)


@pytest.fixture()
def queue_env(store, llm, settings, monkeypatch):
    monkeypatch.setattr(api_mod.deps, "store", lambda: store)
    monkeypatch.setattr(api_mod.deps, "llm", lambda: llm)
    monkeypatch.setattr(api_mod.deps, "settings", lambda: settings)
    monkeypatch.setattr(app_deps, "store", lambda: store)
    monkeypatch.setattr(app_deps, "settings", lambda: settings)
    batch_manager = BatchManager()
    fake_video = _FakeVideoManager()
    monkeypatch.setattr(api_mod.deps, "batch_manager", lambda: batch_manager)
    monkeypatch.setattr(app_deps, "batch_manager", lambda: batch_manager)
    monkeypatch.setattr(api_mod.deps, "video_manager", lambda: fake_video)
    monkeypatch.setattr(app_deps, "video_manager", lambda: fake_video)
    monkeypatch.setattr(
        api_mod.deps, "subagent_runner", lambda: SubAgentRunner(storage=store)
    )
    return TestClient(create_app()), store, batch_manager, fake_video


def _fake_job(
    *,
    status: str,
    age_sec: int,
    finished: bool = False,
    error: str | None = None,
) -> SimpleNamespace:
    created = datetime.now(UTC) - timedelta(seconds=age_sec)
    return SimpleNamespace(
        id="vjob_fake",
        project_id="proj_fake",
        shot_id="shot_a",
        status=status,
        error_message=error,
        created_at=created,
        finished_at=(created + timedelta(seconds=age_sec)) if finished else None,
    )


def test_job_state_progress_and_stuck_thresholds(monkeypatch):
    # 正常等待/排队不误报
    assert video_api._job_state(_fake_job(status="pending", age_sec=60))["stuck"] is False
    assert video_api._job_state(_fake_job(status="submitting", age_sec=60))["stuck"] is False
    assert video_api._job_state(_fake_job(status="queued", age_sec=599))["stuck"] is False
    # 超过保守阈值才提示卡住/排队较久
    queued = video_api._job_state(_fake_job(status="queued", age_sec=601))
    assert queued["stuck"] is True
    assert queued["stage_label"] == "服务商排队中"
    assert "已持续" in queued["stuck_reason"]
    # submission_unknown 是操作提示，不是「重试」提示
    unknown = video_api._job_state(_fake_job(status="submission_unknown", age_sec=121))
    assert unknown["stuck"] is True
    assert "核对服务商任务号" in unknown["stuck_reason"]
    # 终态不标卡住；耗时按 created→finished 算
    done = video_api._job_state(
        _fake_job(status="succeeded", age_sec=40, finished=True)
    )
    assert done["stuck"] is False
    assert done["stage_label"] == "已出片"
    assert done["elapsed_sec"] == 40


def test_batch_payload_reports_queue_position_progress_and_stuck(monkeypatch):
    now = datetime.now(UTC)
    job = _fake_job(status="generating", age_sec=650)
    store = SimpleNamespace(get_video_job=lambda jid: job if jid == job.id else None)
    live = {"progress": 0.4, "updated_at": now.isoformat()}
    manager = SimpleNamespace(snapshot=lambda jid: live)
    monkeypatch.setattr(video_api.deps, "store", lambda: store)
    monkeypatch.setattr(video_api.deps, "video_manager", lambda: manager)
    batch = Batch(
        id="batch_1",
        project_id="proj_1",
        mode="auto",
        shot_ids=["shot_1", "shot_2", "shot_3"],
        current_index=1,
        results={"shot_1": "https://cdn/1.mp4"},
        job_id=job.id,
        created_at=(now - timedelta(seconds=80)).isoformat(),
    )
    out = video_api._batch_payload(batch)
    assert out["completed"] == 1
    assert out["remaining"] == 1
    assert out["stage_label"] == "生成中"
    assert out["current_job"]["progress"] == 0.4
    assert out["current_job"]["elapsed_sec"] >= 649
    assert out["stuck"] is True
    assert out["stuck_reason"]
    # 已完成 1 段 + 当前进度 0.4 / 共 3 段
    assert out["progress"] == pytest.approx((1 + 0.4) / 3, abs=1e-3)


def test_recovered_payload_is_readonly_and_uses_db_active_jobs():
    now = datetime.now(UTC)
    job = _fake_job(status="queued", age_sec=30)
    job.project_id = "proj_1"
    out = video_api._recovered_batch_payload("proj_1", [job])
    assert out["recovered"] is True
    assert out["id"] is None  # 重启恢复出来的不能冒充可操作批次
    assert out["total"] == 1
    assert out["current_shot_id"] == "shot_a"
    assert out["stage_label"] == "服务商排队中"
    assert out["current_job"]["id"] == "vjob_fake"


def test_batch_api_exposes_live_progress_and_recovers_after_restart(
    queue_env, sample_text
):
    client, store, batch_manager, fake_video = queue_env
    imported = client.post(
        "/api/projects/import", data={"raw_text": sample_text, "title": "雨夜"}
    )
    assert imported.status_code == 200, imported.text
    pid = imported.json()["id"]

    job = store.create_video_job(
        project_id=pid, shot_id="shot_scene_001_000",
        provider="minimax", model="default", prompt="雨夜街道",
        params={"usage": {"duration_sec": 5, "units": 1}},
    )
    store.update_video_job(job.id, status="queued")
    fake_video.snapshots[job.id] = {"progress": 0.0, "updated_at": datetime.now(UTC).isoformat()}

    # 内存里没有批次（模拟服务重启）：仍能从 DB 在途任务重建只读进度
    recovered = client.get(f"/api/projects/{pid}/video/batch").json()
    assert recovered["status"] == "running"
    assert recovered["recovered"] is True
    assert recovered["id"] is None
    assert recovered["stage_label"] == "服务商排队中"
    assert recovered["current_job"]["id"] == job.id

    # 任务列表也带阶段/耗时/卡住字段
    jobs = client.get(f"/api/projects/{pid}/video/jobs").json()
    row = next(j for j in jobs if j["id"] == job.id)
    assert row["stage_label"] == "服务商排队中"
    assert row["elapsed_sec"] is not None
    assert row["stuck"] is False

    # 在内存批次里：返回队列位置、当前任务与组合进度
    batch = batch_manager.start(
        pid, ["shot_scene_001_000", "shot_scene_001_001"], "auto", lambda sid: job.id
    )
    fake_video.snapshots[job.id]["progress"] = 0.5
    store.update_video_job(job.id, status="generating")
    live = client.get(f"/api/projects/{pid}/video/batch").json()
    assert live["id"] == batch.id
    assert live["current_index"] == 0
    assert live["total"] == 2
    assert live["stage_label"] == "生成中"
    assert live["current_job"]["progress"] == 0.5
    assert live["progress"] == pytest.approx(0.25, abs=1e-3)

    # 拉长任务创建时间后，接口报 stuck 并给出可读原因
    store.update_video_job(
        job.id,
        status="generating",
        created_at=datetime.now(UTC) - timedelta(minutes=12),
    )
    stuck = client.get(f"/api/projects/{pid}/video/batch").json()
    assert stuck["stuck"] is True
    assert "生成中" in stuck["stuck_reason"]

    # 任务完成 → 无在途任务时返回 none
    store.update_video_job(
        job.id, status="succeeded", finished_at=datetime.now(UTC),
        video_url="https://cdn/out.mp4",
    )
    batch_manager._batches.clear()
    assert client.get(f"/api/projects/{pid}/video/batch").json()["status"] == "none"


def test_agent_status_tool_reports_live_queue_position_and_stuck(
    store, llm, sample_text, monkeypatch
):
    from app.chat import build_chat_tools

    project = store.create_project(
        title="雨夜", adaptation_type="short_drama", language="zh", raw_text=sample_text
    )
    job = store.create_video_job(
        project_id=project.id, shot_id="shot_a", provider="minimax",
        model="default", prompt="雨夜街道",
        params={"usage": {"duration_sec": 5, "units": 1}},
    )
    store.update_video_job(
        job.id, status="generating",
        created_at=datetime.now(UTC) - timedelta(minutes=12),
    )
    manager = BatchManager()
    manager.start(project.id, ["shot_a", "shot_b", "shot_c"], "auto", lambda sid: job.id)
    monkeypatch.setattr(app_deps, "batch_manager", lambda: manager)
    tools = {
        t.name: t
        for t in build_chat_tools(store, llm, {"project_id": project.id, "payloads": []})
    }
    out = tools["get_status"].invoke({"project_id": project.id})
    assert "【出片队列】第 1/3 个" in out
    assert "生成中" in out
    assert "已等待 12 分" in out
    assert "可能已卡住" in out
