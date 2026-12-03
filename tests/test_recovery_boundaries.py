from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.video import finalize, service


def test_recovery_binds_once_and_only_attaches(store, monkeypatch):
    project = store.create_project(title="test", adaptation_type="short_drama", language="zh", raw_text="x")
    job = store.create_video_job(project_id=project.id, shot_id="shot", provider="fake", model="m", prompt="p")
    store.update_video_job(job.id, status="submission_unknown")
    calls = []
    manager = SimpleNamespace(attach=lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setattr(service.deps, "store", lambda: store)
    monkeypatch.setattr(service.deps, "video_manager", lambda: manager)
    monkeypatch.setattr(service, "_resolve_video_provider", lambda _: object())
    result = service.recover_unknown_video_job(job.id, "task-123")
    assert result["status"] == "queued"
    assert store.get_video_job(job.id).external_task_id == "task-123"
    assert calls[0][0][2] == "task-123"
    with pytest.raises(HTTPException) as error:
        service.recover_unknown_video_job(job.id, "another")
    assert error.value.status_code == 409
    assert len(calls) == 1


def test_recovery_rejects_url_and_path(store, monkeypatch):
    monkeypatch.setattr(service.deps, "store", lambda: store)
    for value in ("", "../wrong", "https://host/task"):
        with pytest.raises(HTTPException) as error:
            service.recover_unknown_video_job("job", value)
        assert error.value.status_code == 400


def test_user_release_unknown_frees_claim_once(store, monkeypatch):
    project = store.create_project(title="test", adaptation_type="short_drama", language="zh", raw_text="x")
    job = store.create_video_job(project_id=project.id, shot_id="shot", provider="fake", model="m", prompt="p")
    key = store.video_claim_key(project.id, "shot", {"prompt": "p"})
    assert store.claim_video_job(key, project_id=project.id, shot_id="shot")[0] == "claimed"
    store.finish_video_claim(key, job.id)
    store.update_video_job(job.id, status="submission_unknown")
    monkeypatch.setattr(service.deps, "store", lambda: store)
    assert service.release_unknown_video_job(job.id)["status"] == "failed"
    assert store.claim_video_job(key, project_id=project.id, shot_id="shot")[0] == "claimed"
    with pytest.raises(HTTPException) as error:
        service.release_unknown_video_job(job.id)
    assert error.value.status_code == 409


def test_asset_registration_failure_keeps_file(tmp_path):
    path = tmp_path / "film.mp4"
    path.write_bytes(b"video")
    class BrokenStore:
        def add_asset(self, *args, **kwargs):
            raise OSError("database unavailable")
    with pytest.raises(OSError):
        finalize._register_asset(BrokenStore(), "p", path, kind="video", name="film")
    assert path.read_bytes() == b"video"
