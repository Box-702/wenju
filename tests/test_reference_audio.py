# =====================================================================
# test_reference_audio.py —— 用户传入的角色参考音频（D-121）
#
# 覆盖四段：
#   1. apply_library_patch / build_library 存取与清除 voice_references；
#   2. 描述驱动默认模式下，用户绑定的参考音频仍优先传给视频模型；
#   3. reference 模式下：已绑定角色用用户音频，未绑定角色才走 TTS 样音；
#   4. PATCH /projects/{id}/library 的素材校验（归属/类型/时长）与响应。
# =====================================================================

from __future__ import annotations

import io

import pytest

from app.domain import (
    Character,
    Location,
    Scene,
    Script,
    ScriptBeat,
    Source,
)
from app.media.library import apply_library_patch, build_library


@pytest.fixture()
def client(store, llm, settings, monkeypatch):
    from fastapi.testclient import TestClient
    import app.api as api_mod
    import app.deps as app_deps
    from app.agent.tasks import SubAgentRunner
    from app.main import create_app

    monkeypatch.setattr(api_mod.deps, "store", lambda: store)
    monkeypatch.setattr(api_mod.deps, "llm", lambda: llm)
    monkeypatch.setattr(api_mod.deps, "settings", lambda: settings)
    monkeypatch.setattr(app_deps, "store", lambda: store)
    monkeypatch.setattr(app_deps, "settings", lambda: settings)
    monkeypatch.setattr(api_mod.deps, "subagent_runner", lambda: SubAgentRunner(storage=store))
    return TestClient(create_app())


def _script() -> Script:
    return Script(
        title="参考音测试", version="1.0", language="zh-CN", logline="两人对话。",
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


def _plan_group():
    return [
        {"id": "shot_a", "scene_id": "scene_001", "group_id": "g1",
         "group_index": 0, "dialogue_ref": "beat_001"},
        {"id": "shot_b", "scene_id": "scene_001", "group_id": "g1",
         "group_index": 1, "dialogue_ref": "beat_002"},
    ]


class _Asset:
    def __init__(self, aid, url, name="my.mp3", kind="audio"):
        self.id, self.url, self.name, self.kind = aid, url, name, kind
        self.duration_sec = 5.0
        self.project_id = "p"


class _Store:
    def __init__(self, style=None):
        self.style = dict(style or {})
        self.assets = []
        self.merged = []

    def get_video_style(self, project_id):
        return dict(self.style)

    def merge_video_style(self, project_id, patch):
        self.style.update(patch)
        self.merged.append(patch)
        return dict(self.style)

    def get_asset(self, aid):
        return next((a for a in self.assets if a.id == aid), None)

    def list_assets(self, project_id, kind=None):
        return [a for a in self.assets if kind is None or a.kind == kind]

    def add_asset(self, project_id, **kw):
        a = type("A", (), kw)()
        self.assets.append(a)
        return a

    def enabled_voice_pool(self):
        return []

    def list_voice_pool(self):
        return []

    def list_user_voices(self, project_id=None):
        return []


# ---------------------------------------------------------------- 存取


def test_patch_and_build_library_roundtrip_reference_audio():
    script = _script()
    merged = apply_library_patch({}, {"characters": {"林远": {
        "reference_audio": {"asset_id": "asset_a", "url": "/api/assets/file/asset_a", "name": "my.mp3"},
    }}}, script)
    assert merged["voice_references"]["char_001"] == {
        "asset_id": "asset_a", "url": "/api/assets/file/asset_a", "name": "my.mp3",
    }
    lib = build_library(script, merged)
    linyuan = next(c for c in lib["characters"] if c["name"] == "林远")
    assert linyuan["reference_audio"] == {
        "asset_id": "asset_a", "url": "/api/assets/file/asset_a", "name": "my.mp3",
    }
    suqing = next(c for c in lib["characters"] if c["name"] == "苏晴")
    assert suqing["reference_audio"] is None

    # 人名键 patch 会规整成 id 键；空串清除
    cleared = apply_library_patch(merged, {"characters": {"林远": {"reference_audio": ""}}}, script)
    assert "char_001" not in cleared["voice_references"]
    linyuan2 = next(c for c in build_library(script, cleared)["characters"] if c["name"] == "林远")
    assert linyuan2["reference_audio"] is None


# ---------------------------------------------------------------- 提交口径


def test_description_mode_still_sends_user_bound_reference(monkeypatch):
    from app.video import service as svc

    st = _Store({"voice_references": {"char_001": {
        "asset_id": "asset_a", "url": "/api/assets/file/ref1", "name": "my.mp3",
    }}})

    def _boom(*_a, **_kw):
        raise AssertionError("描述驱动模式不应为未绑定角色合成 TTS 样音")

    monkeypatch.setattr(svc, "_voice_sample", _boom)
    got = svc.voice_audios_for(st, "p", _plan_group(), "shot_a", _script(),
                               provider="seedance", synthesize=True)
    assert got == ["/api/assets/file/ref1"]


def test_reference_mode_combines_user_ref_with_tts_for_unbound(monkeypatch):
    from app.video import service as svc

    st = _Store({"voice_anchor_mode": "reference", "voice_references": {"char_001": {
        "asset_id": "asset_a", "url": "/api/assets/file/ref1", "name": "my.mp3",
    }}})
    calls = []

    def fake_sample(store, project_id, cid, voice_id, **_kw):
        calls.append(cid)
        return f"/api/assets/file/tts-{cid}"

    monkeypatch.setattr(svc, "_voice_sample", fake_sample)
    got = svc.voice_audios_for(st, "p", _plan_group(), "shot_a", _script(),
                               provider="seedance", synthesize=True)
    assert got == ["/api/assets/file/ref1", "/api/assets/file/tts-char_002"]
    assert calls == ["char_002"]


def test_user_reference_requires_provider_support_and_explicit_override():
    from app.video import service as svc

    st = _Store({"voice_references": {"char_001": {
        "asset_id": "asset_a", "url": "/api/assets/file/ref1",
    }}})
    assert svc.voice_audios_for(st, "p", _plan_group(), "shot_a", _script(),
                                provider="kling", synthesize=True) == []
    # 调用方显式传过 reference_audios：不覆盖
    assert svc.voice_audios_for(st, "p", _plan_group(), "shot_a", _script(),
                                provider="seedance",
                                stored_params={"reference_audios": ["/api/assets/file/x"]},
                                synthesize=True) == []


# ---------------------------------------------------------------- API 校验


def test_patch_library_validates_and_binds_audio_asset(client, store, sample_text):
    from app.pipeline.patch import make_source_script

    resp = client.post("/api/projects/import", data={"raw_text": sample_text, "title": "参考音"})
    assert resp.status_code == 200, resp.text
    pid = resp.json()["id"]
    p = store.get_project(pid)
    script = make_source_script("雨夜", sample_text)
    store.create_version(p, script, source_type="generation", label="初始", set_current=True)
    name = script.characters[0].name

    audio = store.add_asset(
        pid, kind="audio", name="my_voice.mp3", source="upload",
        url="/api/assets/file/aud_ok", id="aud_ok", content=b"ID3fake", duration_sec=5.0,
    )
    r = client.patch(f"/api/projects/{pid}/library", json={
        "characters": {name: {"reference_audio": audio.id}},
    })
    assert r.status_code == 200, r.text
    char = next(c for c in r.json()["characters"] if c["name"] == name)
    assert char["reference_audio"]["asset_id"] == audio.id
    assert char["reference_audio"]["url"] == audio.url

    # 非音频素材拒绝
    img = store.add_asset(
        pid, kind="image", name="x.png", source="upload",
        url="/api/assets/file/img_1", id="img_1", content=b"png",
    )
    bad_kind = client.patch(f"/api/projects/{pid}/library", json={
        "characters": {name: {"reference_audio": img.id}},
    })
    assert bad_kind.status_code == 400
    # 不存在的素材拒绝
    assert client.patch(f"/api/projects/{pid}/library", json={
        "characters": {name: {"reference_audio": "asset_nope"}},
    }).status_code == 404
    # 时长超限拒绝（>15s）
    too_long = store.add_asset(
        pid, kind="audio", name="long.mp3", source="upload",
        url="/api/assets/file/aud_long", id="aud_long", content=b"ID3fake", duration_sec=20.0,
    )
    assert client.patch(f"/api/projects/{pid}/library", json={
        "characters": {name: {"reference_audio": too_long.id}},
    }).status_code == 400

    # 清除
    cleared = client.patch(f"/api/projects/{pid}/library", json={
        "characters": {name: {"reference_audio": ""}},
    })
    assert cleared.status_code == 200
    char2 = next(c for c in cleared.json()["characters"] if c["name"] == name)
    assert char2["reference_audio"] is None
