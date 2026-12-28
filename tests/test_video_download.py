# =====================================================================
# test_video_download.py —— 单镜视频与合集附件下载
#
# 锁死：
#   1. 本服务素材（DB bytea）下载走 attachment + 中文文件名；
#   2. 单镜任务下载按前端传入的片段名命名，而非内部 shot_id；
#   3. 远端厂商视频链接由服务端代理流式下载（浏览器不再受跨域 download 限制）；
#   4. 未成功/不属于该项目的任务拒绝下载。
# =====================================================================

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

import app.api as api_mod
import app.deps as app_deps
from app.agent.tasks import SubAgentRunner
from app.main import create_app


class _NoopVideoManager:
    def __init__(self) -> None:
        self.snapshots: dict[str, dict] = {}

    def snapshot(self, job_id: str):
        return self.snapshots.get(job_id)

    def on_complete(self, callback) -> None:
        pass


@pytest.fixture()
def client(store, llm, settings, monkeypatch):
    monkeypatch.setattr(api_mod.deps, "store", lambda: store)
    monkeypatch.setattr(api_mod.deps, "llm", lambda: llm)
    monkeypatch.setattr(api_mod.deps, "settings", lambda: settings)
    monkeypatch.setattr(app_deps, "store", lambda: store)
    monkeypatch.setattr(app_deps, "settings", lambda: settings)
    fake_video = _NoopVideoManager()
    monkeypatch.setattr(api_mod.deps, "video_manager", lambda: fake_video)
    monkeypatch.setattr(app_deps, "video_manager", lambda: fake_video)
    monkeypatch.setattr(
        api_mod.deps, "subagent_runner", lambda: SubAgentRunner(storage=store)
    )
    return TestClient(create_app())


def _project(store, sample_text):
    return store.create_project(
        title="雨夜", adaptation_type="short_drama", language="zh", raw_text=sample_text
    )


def test_asset_download_returns_attachment(client, store, sample_text):
    project = _project(store, sample_text)
    asset = store.add_asset(
        project.id, kind="video", name="成片·雨夜·第1集.mp4",
        source="finalize", url="/api/assets/file/asset_x", id="asset_x",
        content=b"fake-final-film-bytes",
    )
    r = client.get(f"/api/assets/{asset.id}/download")
    assert r.status_code == 200, r.text
    assert r.content == b"fake-final-film-bytes"
    assert r.headers["content-type"].startswith("video/mp4")
    disp = r.headers["content-disposition"]
    assert disp.startswith("attachment;")
    assert "filename*=UTF-8''" in disp
    assert unquote(disp.split("filename*=UTF-8''", 1)[1]) == "成片·雨夜·第1集.mp4"


def test_job_download_uses_friendly_name_and_local_asset(client, store, sample_text):
    project = _project(store, sample_text)
    asset = store.add_asset(
        project.id, kind="video", name="clip.mp4", source="upload",
        url="/api/assets/file/asset_clip", id="asset_clip", content=b"clip-bytes",
    )
    job = store.create_video_job(
        project_id=project.id, shot_id="shot_scene_001_000",
        provider="minimax", model="default", prompt="雨夜",
        params={"usage": {"duration_sec": 5, "units": 1}},
    )
    store.update_video_job(
        job.id, status="succeeded", video_url=f"/api/assets/file/{asset.id}",
        finished_at=datetime.now(UTC),
    )
    r = client.get(
        f"/api/projects/{project.id}/video/jobs/{job.id}/download",
        params={"name": "片段03_玉帝拍案.mp4"},
    )
    assert r.status_code == 200, r.text
    assert r.content == b"clip-bytes"
    disp = r.headers["content-disposition"]
    assert disp.startswith("attachment;")
    assert unquote(disp.split("filename*=UTF-8''", 1)[1]) == "片段03_玉帝拍案.mp4"


def test_job_download_rejects_pending_and_wrong_project(client, store, sample_text):
    project = _project(store, sample_text)
    other = store.create_project(
        title="别的作品", adaptation_type="short_drama", language="zh",
        raw_text=sample_text,
    )
    job = store.create_video_job(
        project_id=project.id, shot_id="shot_a", provider="minimax",
        model="default", prompt="x",
        params={"usage": {"duration_sec": 5, "units": 1}},
    )
    url = f"/api/projects/{project.id}/video/jobs/{job.id}/download"
    assert client.get(url).status_code == 409
    store.update_video_job(job.id, status="succeeded", video_url="https://cdn.example/a.mp4")
    other_url = f"/api/projects/{other.id}/video/jobs/{job.id}/download"
    assert client.get(other_url).status_code == 404
    missing = f"/api/projects/{project.id}/video/jobs/vjob_missing/download"
    assert client.get(missing).status_code == 404


def test_job_download_proxies_remote_provider_url(
    client, store, sample_text, monkeypatch
):
    project = _project(store, sample_text)
    job = store.create_video_job(
        project_id=project.id, shot_id="shot_a", provider="minimax",
        model="default", prompt="x",
        params={"usage": {"duration_sec": 5, "units": 1}},
    )
    remote = "https://cdn.example.com/tmp/out.mp4?sign=abc"
    store.update_video_job(job.id, status="succeeded", video_url=remote)

    class FakeResp:
        status_code = 200
        headers = {"content-type": "video/mp4", "content-length": "10"}

        def iter_bytes(self, _size):
            yield b"remote-"
            yield b"mp4"

        def close(self):
            pass

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.closed = False

        def build_request(self, method, url, headers=None):
            return (method, url, headers)

        def send(self, req, stream=True):
            return FakeResp()

        def close(self):
            self.closed = True

    fake = FakeClient()
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: fake)

    r = client.get(
        f"/api/projects/{project.id}/video/jobs/{job.id}/download",
        params={"name": "片段 01_雨夜.mp4"},
    )
    assert r.status_code == 200, r.text
    assert r.content == b"remote-mp4"
    assert r.headers["content-disposition"].startswith("attachment;")
    assert unquote(
        r.headers["content-disposition"].split("filename*=UTF-8''", 1)[1]
    ) == "片段 01_雨夜.mp4"
    assert fake.closed is True

    # 远端报错时返回 502 而不是抛出未处理异常
    class ErrorResp(FakeResp):
        status_code = 403
        headers = {}

        def iter_bytes(self, _size):
            yield b""

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: FakeClient())
    # 直接把 send 改成返回错误响应
    orig_send = FakeClient.send
    monkeypatch.setattr(FakeClient, "send", lambda self, req, stream=True: ErrorResp())
    err = client.get(
        f"/api/projects/{project.id}/video/jobs/{job.id}/download",
    )
    assert err.status_code == 502
    assert "服务商返回 403" in err.json()["detail"]
    monkeypatch.setattr(FakeClient, "send", orig_send)
