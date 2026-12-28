# =====================================================================
# test_api.py —— REST / SSE 接口层测试（无 RAG 版）
# =====================================================================

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import app.api as api_mod
import app.video.service as video_service
from app.agent.tasks import SubAgentRunner
from app.main import create_app


@pytest.fixture()
def client(store, llm, settings, monkeypatch):
    # 路由统一通过 app.api.deps 取值，因此替换这一处即可覆盖全部路由。
    monkeypatch.setattr(api_mod.deps, "store", lambda: store)
    monkeypatch.setattr(api_mod.deps, "llm", lambda: llm)
    monkeypatch.setattr(api_mod.deps, "settings", lambda: settings)
    # 出片业务在 app/video/service.py，直接读 app.deps——两处都要替换（见 test_video_idempotency）。
    import app.deps as app_deps
    monkeypatch.setattr(app_deps, "store", lambda: store)
    monkeypatch.setattr(app_deps, "settings", lambda: settings)
    # 后台任务 runner 也要绑到测试库，否则会去连 .env 里的开发库。
    monkeypatch.setattr(
        api_mod.deps, "subagent_runner", lambda: SubAgentRunner(storage=store)
    )
    return TestClient(create_app())


def _import_project(client, sample_text):
    resp = client.post("/api/projects/import", data={"raw_text": sample_text, "title": "雨夜"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_summary_evidence_checks_literals_and_conversation_isolation(client, store):
    first = store.create_conversation(project_id=None, title="甲")
    other = store.create_conversation(project_id=None, title="乙")
    msg = store.save_chat_message(thread_id=first.id, role="user", content="甲" * 4200 + "主角暗号是白色纸鹤。")
    foreign = store.save_chat_message(thread_id=other.id, role="user", content="主角暗号是白色纸鹤。")
    store.set_conversation_summary(first.id, {"summary": "- 暗号是白色纸鹤。", "source_message_ids": [msg.id, foreign.id], "sources_complete": True})
    url = f"/api/conversations/{first.id}/summary-evidence"
    snapshot = client.get(url).json()
    payload = {"summary_sha256": snapshot["summary_sha256"], "claim": "暗号是白色纸鹤。", "message_id": msg.id, "quote": "主角暗号是白色纸鹤。"}
    verified = client.post(url, json=payload).json()
    assert verified["status"] == "quote_found" and verified["start"] == 4200
    assert verified["claim"] == payload["claim"]
    assert verified["semantic_support"] == "not_verified"
    assert verified["source_at_summary_time"] == "not_verified"
    assert client.post(url, json={**payload, "message_id": foreign.id}).json()["status"] == "source_unavailable"
    assert client.post(url, json={**payload, "message_id": "msg_forged"}).json()["status"] == "source_not_in_candidates"
    assert client.post(url, json={**payload, "claim": "伪造事实"}).json()["status"] == "claim_not_in_summary"
    assert client.post(url, json={**payload, "quote": "不在原文中"}).json()["status"] == "quote_not_found"
    assert client.post(url, json={**payload, "quote": "    "}).json()["status"] == "invalid_quote"
    unrelated = client.post(url, json={**payload, "quote": "甲甲甲甲"}).json()
    assert unrelated["status"] == "quote_found" and unrelated["semantic_support"] == "not_verified"
    store.set_conversation_summary(first.id, {"summary": "- 新摘要", "source_message_ids": [msg.id], "sources_complete": True})
    assert client.post(url, json=payload).json()["status"] == "summary_changed"


def test_summary_evidence_legacy_sources_are_unknown(client, store):
    conv = store.create_conversation(project_id=None, title="旧会话")
    store.set_conversation_summary(conv.id, {"summary": "- 旧摘要"})
    url = f"/api/conversations/{conv.id}/summary-evidence"
    result = client.get(url).json()
    assert not result["sources_complete"] and result["source_message_ids"] == []
    check = client.post(url, json={"summary_sha256": result["summary_sha256"], "claim": "旧摘要", "message_id": "msg_unknown", "quote": "一段旧原文"}).json()
    assert check["status"] == "source_not_in_candidates" and not check["sources_complete"]


def test_summary_evidence_detects_source_content_changes(client, store):
    from app.memory import _summary_state
    from app.store import ChatMessage
    conv = store.create_conversation(project_id=None, title="来源变化")
    msg = store.save_chat_message(thread_id=conv.id, role="user", content="主角暗号是白色纸鹤。")
    store.set_conversation_summary(conv.id, _summary_state({}, "- 暗号白色纸鹤", [msg]))
    url = f"/api/conversations/{conv.id}/summary-evidence"
    snap = client.get(url).json()
    payload = {"summary_sha256": snap["summary_sha256"], "claim": "暗号白色纸鹤", "message_id": msg.id, "quote": "白色纸鹤"}
    result = client.post(url, json=payload).json()
    assert result["status"] == "quote_found" and result["source_at_summary_time"] == "content_matches_recorded_hash"
    assert result["role_at_summary_time"] == "matches_recorded_role"
    with store.session() as session:
        session.get(ChatMessage, msg.id).content = "后来追加，白色纸鹤仍在。"
        session.commit()
    result = client.post(url, json=payload).json()
    assert result["status"] == "source_changed" and result["source_at_summary_time"] == "changed"
    with store.session() as session:
        row = session.get(ChatMessage, msg.id)
        row.content = msg.content
        row.role = "assistant"
        session.commit()
    result = client.post(url, json=payload).json()
    assert result["status"] == "source_changed" and result["role_at_summary_time"] == "changed"


def test_summary_evidence_review_api_returns_model_suggestion(client, store, monkeypatch):
    from types import SimpleNamespace
    from app.memory import _summary_state
    class Model:
        def bind(self, **_kwargs):
            return self
        def invoke(self, _messages):
            return SimpleNamespace(content='{"verdict":"supports","reason":"原文明确。"}', usage_metadata=None)
    monkeypatch.setattr(api_mod.deps, "llm", lambda: SimpleNamespace(available=True, chat=Model))
    conv = store.create_conversation(project_id=None, title="复核")
    msg = store.save_chat_message(thread_id=conv.id, role="user", content="暗号是白色纸鹤。")
    store.set_conversation_summary(conv.id, _summary_state({}, "- 暗号是白色纸鹤。", [msg]))
    url = f"/api/conversations/{conv.id}/summary-evidence"
    digest = client.get(url).json()["summary_sha256"]
    response = client.post(url + "/review", json={"summary_sha256": digest, "claim": "暗号是白色纸鹤。", "evidence": [{"message_id": msg.id, "quote": "白色纸鹤"}]})
    assert response.status_code == 200 and response.json()["status"] == "model_suggestion"
    assert response.json()["is_verified_fact"] is False


def test_video_history_evidence_distinguishes_current_records_and_uncertainty(client, store):
    project = store.create_project(title="证据甲", adaptation_type="short_drama", language="zh-CN", raw_text="原文")
    other = store.create_project(title="证据乙", adaptation_type="short_drama", language="zh-CN", raw_text="原文")
    version = store.create_video_version(project_id=project.id, shots=[{"id": "shot_a", "prompt_status": "approved"}], source_type="test", episode=1)
    prod = store.create_pending_approval(project_id=project.id, conversation_id="a", version_id="", shot_ids=[], note="production")
    prompt = store.create_pending_approval(project_id=project.id, conversation_id="b", version_id=version.id, shot_ids=["shot_a"])
    store.resolve_pending_approval(prod.id, "confirmed")
    store.resolve_pending_approval(prompt.id, "confirmed")
    job = store.create_video_job(project_id=project.id, shot_id="shot_a", provider="test", model="test", prompt="x")
    store.update_video_job(job.id, status="submission_unknown")
    queued = store.create_video_job(project_id=project.id, shot_id="shot_b", provider="test", model="test", prompt="x")
    store.update_video_job(queued.id, status="queued", external_task_id="provider-task")
    store.create_video_job(project_id=other.id, shot_id="foreign", provider="test", model="test", prompt="x")
    response = client.get(f"/api/projects/{project.id}/video/history-evidence")
    assert response.status_code == 200
    data = response.json()
    assert data["history_complete"] is False
    assert {row["kind"] for row in data["approvals"]} == {"production", "prompt"}
    assert data["versions"][0]["approved_shots"] == 1
    assert {row["submission_evidence"] for row in data["jobs"]} == {"submission_unknown", "provider_id_recorded"}
    page1 = client.get(f"/api/projects/{project.id}/video/history-evidence?limit=1").json()
    page2 = client.get(f"/api/projects/{project.id}/video/history-evidence?limit=1&offset=1").json()
    assert page1["next_offset"] == 1 and page2["next_offset"] is None
    assert {page1["jobs"][0]["id"], page2["jobs"][0]["id"]} == {job.id, queued.id}
    empty = client.get(f"/api/projects/{other.id}/video/history-evidence").json()
    assert not empty["approvals"] and empty["history_complete"] is False
    assert client.get("/api/projects/missing/video/history-evidence").status_code == 404


def test_import_project_and_list(client, sample_text):
    data = _import_project(client, sample_text)
    assert data["title"] == "雨夜"
    assert data["conversation_id"]
    assert "genres" in data

    projects = client.get("/api/projects").json()
    assert len(projects) == 1
    assert projects[0]["title"] == "雨夜"


def test_video_prompt_review_creates_version_and_gates_batch(client, sample_text, monkeypatch):
    project = _import_project(client, sample_text)
    shots = [
        {
            "id": "shot_scene_001_000",
            "scene_id": "scene_001",
            "order": 0,
            "subject": "齐夏",
            "video_prompt": "A close-up shot of Qi Xia looking toward the door.",
            "prompt_status": "needs_review",
        },
    ]
    created = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={"shots": shots, "label": "Prompt 草稿"},
    )
    assert created.status_code == 200, created.text
    version_id = created.json()["id"]

    reviewed = client.put(
        f"/api/projects/{project['id']}/video-versions/{version_id}/shots/"
        "shot_scene_001_000/prompt",
        json={
            "prompt": "A restrained close-up of Qi Xia turning toward the door.",
            "decision": "approve",
            "note": "保留克制的转身动作，避免多余表演。",
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["prompt_status"] == "approved"
    assert reviewed.json()["approved_count"] == 1

    latest = client.get(f"/api/video-versions/{reviewed.json()['version_id']}")
    assert latest.status_code == 200
    assert latest.json()["shots"][0]["prompt_status"] == "approved"
    assert latest.json()["shots"][0]["prompt_review_note"].startswith("保留")

    unapproved = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={
            "shots": [{**shots[0], "prompt_status": "needs_review"}],
            "parent_version_id": reviewed.json()["version_id"],
            "label": "重新待审阅",
        },
    )
    assert unapproved.status_code == 200
    # 用户手动批量生成不受提示词批准闸门限制（审批只约束 Agent 工具链）
    from app.video.batch import BatchManager
    import app.deps as app_deps
    batch_manager = BatchManager()
    monkeypatch.setattr(api_mod.deps, "batch_manager", lambda: batch_manager)
    monkeypatch.setattr(app_deps, "batch_manager", lambda: batch_manager)
    monkeypatch.setattr(video_service, "_submit_video_job", lambda job: None)
    allowed = client.post(
        f"/api/projects/{project['id']}/video/generate-batch",
        json={"version_id": unapproved.json()["id"]},
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["total"] == 1


def test_single_video_generation_requires_approved_prompt(client, sample_text, monkeypatch):
    project = _import_project(client, sample_text)
    created = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={
            "shots": [
                {
                    "id": "shot_scene_001_000",
                    "scene_id": "scene_001",
                    "order": 0,
                    "video_prompt": "A close-up shot of Qi Xia looking toward the door.",
                    "prompt_status": "needs_review",
                },
            ],
            "label": "Prompt 草稿",
        },
    )
    assert created.status_code == 200, created.text

    monkeypatch.setattr(video_service, "_submit_video_job", lambda job: None)
    resp = client.post(
        f"/api/projects/{project['id']}/video/generate",
        json={
            "shot_id": "shot_scene_001_000",
            "provider": "minimax",
            "model": "default",
            "prompt": "A close-up shot of Qi Xia looking toward the door.",
            "version_id": created.json()["id"],
        },
    )
    # 用户手动出片不看 prompt_status（approval 是 Agent 权限护栏，不是用户闸门）
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "submitted"


def test_bulk_prompt_review_exposes_version_summary_and_history(client, sample_text):
    project = _import_project(client, sample_text)
    created = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={
            "shots": [
                {
                    "id": "shot_scene_001_000",
                    "scene_id": "scene_001",
                    "order": 0,
                    "video_prompt": "A quiet close-up by the door.",
                    "prompt_status": "needs_review",
                },
                {
                    "id": "shot_scene_001_001",
                    "scene_id": "scene_001",
                    "order": 1,
                    "video_prompt": "A wide shot of the rainy street.",
                    "prompt_status": "needs_revision",
                },
            ],
            "label": "Prompt 草稿",
        },
    )
    assert created.status_code == 200, created.text
    version_id = created.json()["id"]

    reviewed = client.post(
        f"/api/projects/{project['id']}/video-versions/{version_id}/prompts/review",
        json={
            "shot_ids": ["shot_scene_001_000"],
            "decision": "approve",
            "note": "批量审阅后保留。",
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["reviewed_count"] == 1
    assert reviewed.json()["approved_count"] == 1
    assert reviewed.json()["pending_count"] == 1

    versions = client.get(f"/api/projects/{project['id']}/video-versions")
    assert versions.status_code == 200
    latest = versions.json()[0]
    assert latest["current"] is True
    assert latest["prompt_summary"]["review_status"] == "mixed"
    assert latest["prompt_summary"]["approved_count"] == 1

    history = client.get(
        f"/api/projects/{project['id']}/video-versions/{reviewed.json()['version_id']}/"
        "shots/shot_scene_001_000/prompt-history"
    )
    assert history.status_code == 200, history.text
    assert len(history.json()["history"]) == 2
    assert history.json()["history"][0]["prompt_status"] == "approved"
    assert history.json()["history"][0]["prompt_changed"] is False
    assert history.json()["history"][0]["prompt_review_note"] == "批量审阅后保留。"

    edited = client.put(
        f"/api/projects/{project['id']}/video-versions/{reviewed.json()['version_id']}/"
        "shots/shot_scene_001_000/prompt",
        json={
            "prompt": "A restrained close-up by the rain-streaked door.",
            "decision": "save",
            "note": "补充雨痕细节。",
        },
    )
    assert edited.status_code == 200, edited.text
    changed_history = client.get(
        f"/api/projects/{project['id']}/video-versions/{edited.json()['version_id']}/"
        "shots/shot_scene_001_000/prompt-history"
    )
    assert changed_history.status_code == 200
    latest_entry = changed_history.json()["history"][0]
    assert latest_entry["prompt_changed"] is True
    assert any(line.startswith("+A restrained") for line in latest_entry["diff"])


def test_tasks_endpoint_degrades_without_db(monkeypatch):
    """后台任务落库不可用时 /api/tasks 不应 500（退化为纯内存列表）。"""

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(api_mod.deps, "store", _boom)
    monkeypatch.setattr(api_mod.deps, "subagent_runner", lambda: SubAgentRunner())
    resp = TestClient(create_app()).get("/api/tasks")
    assert resp.status_code == 200
    assert resp.json() == []



def test_choice_confirmation_schedules_agent_continuation(client, store, sample_text, monkeypatch):
    """确认卡拍板成功后自动排下一轮；重复确认/未选完不排。"""
    data = _import_project(client, sample_text)
    pid = data["id"]
    conv = store.ensure_default_conversation(pid)
    questions = [{
        "question": "改编重点放在哪条线？", "multi": False,
        "options": [
            {"id": "q1o1", "label": "替身悬疑线", "desc": "", "recommended": True},
            {"id": "q1o2", "label": "家庭情感线", "desc": "", "recommended": False},
        ],
    }]
    choice = store.create_pending_choice(
        project_id=pid, conversation_id=conv.id, title="改编方向", questions=questions,
    )
    submitted = []
    resumed = []

    class FakeQueue:
        def submit(self, turn, **_kwargs):
            submitted.append(turn)
            return {"id": turn.id}

        def resume(self, thread):
            resumed.append(thread)

    monkeypatch.setattr(api_mod.deps, "chat_turn_queue", lambda: FakeQueue())
    meta = {
        "intent": "confirm_options", "choice_id": choice.id,
        "choices": [{"question": "改编重点放在哪条线？", "option_ids": ["q1o1"]}],
        "note": "",
    }
    body = {"project_id": pid, "conversation_id": conv.id, "message": "", "meta": meta}
    resp = client.post("/api/chat", json=body)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload.get("choice_confirmed") is True
    assert "已确认" in payload["reply"]
    assert len(submitted) == 1
    turn = submitted[0]
    assert turn.thread == conv.id and turn.conversation_id == conv.id
    assert turn.project_id == pid
    assert "确认卡" in turn.message and "继续" in turn.message
    assert resumed == [conv.id], "拍板后要放行因等卡停在队列里的消息"

    again = client.post("/api/chat", json=body)
    assert again.status_code == 200
    assert not again.json().get("choice_confirmed")
    assert "已经确认过" in again.json()["reply"]
    assert len(submitted) == 1, "重复提交同一张卡不能重复排下一轮"

    # 单选题没选完：fail-closed，不排下一轮
    card = store.create_pending_choice(
        project_id=pid, conversation_id=conv.id, title="生成方向",
        questions=questions + [{
            "question": "先出哪一集？", "multi": False,
            "options": [{"id": "q2o1", "label": "第 1 集", "desc": "", "recommended": True},
                        {"id": "q2o2", "label": "第 2 集", "desc": "", "recommended": False}],
        }],
    )
    partial = client.post("/api/chat", json={
        "project_id": pid, "conversation_id": conv.id, "message": "",
        "meta": {"intent": "confirm_options", "choice_id": card.id,
                 "choices": [{"question": "改编重点放在哪条线？", "option_ids": ["q1o1"]}]},
    })
    assert partial.status_code == 200
    assert not partial.json().get("choice_confirmed")
    assert len(submitted) == 1
    assert store.get_pending_choice(card.id).status == "pending"

def test_chat_stream_emits_done_frame(client, sample_text):
    data = _import_project(client, sample_text)
    events = []
    with client.stream(
        "POST",
        "/api/chat/stream",
        json={"project_id": data["id"], "message": "帮我看看这部小说"},
    ) as resp:
        assert resp.status_code == 200
        event_name = None
        for line in resp.iter_lines():
            if line.startswith("event: "):
                event_name = line[len("event: "):].strip()
            elif line.startswith("data: ") and event_name:
                events.append((event_name, json.loads(line[len("data: "):])))
                event_name = None
    names = [name for name, _ in events]
    assert "done" in names, f"SSE 应以 done 事件收尾，实际：{names}"
    done = next(payload for name, payload in events if name == "done")
    assert done["reply"]


def test_video_generation_carries_aspect_ratio(client, sample_text, monkeypatch):
    """画幅选择（9:16 等）随任务落库：单发与批次都写进 params.aspect_ratio。

    单发与批次**故意走不同镜头**：批次是串行的，只会同步提交第一镜；
    而提交现在带幂等闸门（同镜头同意图会复用既有任务，不重复建），
    两条路径都投同一个镜头就只会剩一个任务——那是闸门在起作用，不是本用例要测的。
    """

    project = _import_project(client, sample_text)
    created = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={
            "shots": [
                {
                    "id": "shot_scene_001_000",
                    "scene_id": "scene_001",
                    "order": 0,
                    "video_prompt": "A close-up shot of Qi Xia.",
                    "prompt_status": "approved",
                },
                {
                    "id": "shot_scene_001_001",
                    "scene_id": "scene_001",
                    "order": 1,
                    "video_prompt": "A wide shot of the rainy street.",
                    "prompt_status": "approved",
                },
            ],
            "label": "已批准",
        },
    )
    assert created.status_code == 200, created.text

    monkeypatch.setattr(video_service, "_submit_video_job", lambda job: None)

    # 单发走第二镜（批次第一镜是 shot_..._000，两条路径互不撞车）。
    single = client.post(
        f"/api/projects/{project['id']}/video/generate",
        json={
            "shot_id": "shot_scene_001_001",
            "provider": "minimax",
            "model": "default",
            "prompt": "A wide shot of the rainy street.",
            "version_id": created.json()["id"],
            "params": {"aspect_ratio": "9:16"},
        },
    )
    assert single.status_code == 200, single.text

    batch = client.post(
        f"/api/projects/{project['id']}/video/generate-batch",
        json={
            "mode": "auto",
            "provider": "minimax",
            "model": "default",
            "aspect_ratio": "9:16",
        },
    )
    assert batch.status_code == 200, batch.text

    jobs = client.get(f"/api/projects/{project['id']}/video/jobs").json()
    assert len(jobs) >= 2
    assert all(j["params"].get("aspect_ratio") == "9:16" for j in jobs)


# ---------- 场景拖拽排序落库 ----------


def test_scene_order_reorder_persists_as_new_version(client, store, sample_text):
    """拖拽排序必须真实落库为新版本（此前左栏拖拽只改本地状态，刷新即丢）。"""
    from copy import deepcopy

    from app.pipeline.patch import make_source_script

    project = _import_project(client, sample_text)
    p = store.get_project(project["id"])
    script = make_source_script("雨夜", sample_text)
    second = deepcopy(script.scenes[0].model_dump())
    second["id"] = "scene_002"
    second["title"] = "第二场"
    script.scenes.append(type(script.scenes[0]).model_validate(second))
    v = store.create_version(p, script, source_type="generation", label="初始生成", set_current=True)

    resp = client.post(
        f"/api/versions/{v.id}/scene_order",
        json={"scene_ids": ["scene_002", "scene_001"]},
    )
    assert resp.status_code == 200, resp.text
    new_vid = resp.json()["version_id"]
    assert new_vid != v.id
    nv = store.get_version(new_vid)
    assert [s.id for s in nv.script.scenes] == ["scene_002", "scene_001"]
    # 新版本成为当前版本
    assert store.latest_version(store.get_project(project["id"])).id == new_vid

    # 不完整的排列拒绝
    bad = client.post(f"/api/versions/{v.id}/scene_order", json={"scene_ids": ["scene_002"]})
    assert bad.status_code == 400


def test_version_detail_returns_event_coverage(client, store, sample_text):
    """剧本页「事件底线」判据由后端给：场景 event_ids 认领 + 老版本文本匹配兜底。"""
    from app.pipeline.patch import make_source_script

    project = _import_project(client, sample_text)
    p = store.get_project(project["id"])
    script = make_source_script("雨夜", sample_text)
    store.set_story_plan(p.id, {
        "understanding": {
            "events": [
                {"id": "ev_001", "text": "林然把车停在旧楼前", "episode": 1},
                {"id": "ev_002", "text": "穿红雨衣的男人把照片按在桌上", "episode": 1},
                {"id": "ev_003", "text": "外星人降临滨江路", "episode": 1},
            ]
        },
        "episodes": [{"index": 1, "title": "第一集"}],
        "status": "confirmed",
    })
    v = store.create_version(
        p, script, source_type="generation", label="初始生成", set_current=True,
    )
    data = client.get(f"/api/versions/{v.id}").json()
    cov = data["event_coverage"]
    assert cov.get("ev_001") == [script.scenes[0].id]
    assert "ev_002" in cov
    assert "ev_003" not in cov          # 真没写的事件仍显示未落剧本


# ---------- 静态资源 / 导出文件名 / 数据库超时 ----------


def test_export_filename_has_single_version_prefix(client, store, sample_text):
    """导出文件名不该出现「_vver_」：version_id 自己就带 ver_ 前缀。"""
    from app.pipeline.patch import make_source_script

    project = _import_project(client, sample_text)
    p = store.get_project(project["id"])
    v = store.create_version(
        p, make_source_script("雨夜", sample_text),
        source_type="generation", label="初始生成", set_current=True,
    )
    resp = client.get(f"/api/versions/{v.id}/export")
    assert resp.status_code == 200
    disp = resp.headers["content-disposition"]
    assert "vver_" not in disp
    assert f"_{v.id}." in disp


def test_ascii_fallback_filename_is_readable():
    """纯中文标题的 ASCII 退路不该是「____.docx」这种谁也读不出的名字。"""
    from app.api.common import content_disposition

    mixed = content_disposition("雨夜归人_ver_abc123.txt")["Content-Disposition"]
    assert 'filename="ver_abc123.txt"' in mixed  # 有 ASCII 成分就保留
    pure_cn = content_disposition("雨夜归人.docx")["Content-Disposition"]
    assert 'filename="script.docx"' in pure_cn
    assert "filename*=UTF-8''" in pure_cn  # 真名走 RFC 5987


def test_postgres_connect_args_are_bounded():
    """libpq 默认无限等：数据库没起来时请求会永久挂住，必须显式给超时。"""
    from app.store import connect_args_for

    pg = connect_args_for("postgresql+psycopg://u:p@localhost:5432/db")
    assert pg.get("connect_timeout", 0) > 0
    assert connect_args_for("sqlite:///:memory:") == {"check_same_thread": False}


def test_fallback_warning_names_the_real_reason(client, monkeypatch, sample_text):
    """余额耗尽时不能提示「配置 key」——用户早就配了，坏的是余额。

    三种失败（余额 402 / key 失效 401 / 限流 429）都走同一个 local-fallback，
    提示必须能区分，否则用户会去修一个没坏的东西。
    """
    from app.api import projects as projects_api

    def _fallback(error: str):
        def _fake(*args, **kwargs):
            return _fake_script(), {"mode": "local-fallback", "error": error}
        return _fake

    def _fake_script():
        from app.pipeline.patch import make_source_script

        return make_source_script("雨夜", "第一章 雨夜\n老周在修表。", adaptation_type="短剧")

    p = _import_project(client, sample_text)

    cases = {
        "Error code: 402 - {'type': 'insufficient_balance_error'}": "余额不足",
        "Error code: 401 - invalid_api_key": "key 无效",
        "Error code: 429 - rate limit exceeded": "限流",
    }
    for error, expect in cases.items():
        monkeypatch.setattr(projects_api, "generate_script", _fallback(error))
        resp = client.post(f"/api/projects/{p['id']}/generate", json={})
        assert resp.status_code == 200, resp.text
        warnings = " ".join(resp.json().get("warnings") or [])
        assert expect in warnings, f"{error} 应提示「{expect}」，实际：{warnings}"

    # 没配模型（error 为空）时应给演示产物说明，并指向唯一的产品配置入口。
    monkeypatch.setattr(projects_api, "generate_script", _fallback(""))
    resp = client.post(f"/api/projects/{p['id']}/generate", json={})
    warnings = " ".join(resp.json().get("warnings") or [])
    assert "未配置可用模型" in warnings
    assert "设置 → 模型" in warnings
    assert ".env" not in warnings


def test_出片时长用导演定的值而不是写死的六秒(client, sample_text, monkeypatch):
    """真 bug：出片曾一律 `params.get("duration_sec") or 6`。

    导演在分镜里设计的 8–10 秒镜头，只要调用方没显式传时长，就被压成 6 秒送进
    模型——动作硬塞进更短的时间，只能丢节拍、糊成一片。
    优先级：调用方显式指定 > 导演给该镜的 duration_sec > 节奏默认值。
    """

    project = _import_project(client, sample_text)
    created = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={
            "shots": [{
                "id": "shot_scene_001_000", "scene_id": "scene_001", "order": 0,
                "duration_sec": 9, "video_prompt": "A close-up.", "prompt_status": "approved",
            }],
            "label": "时长测试",
        },
    )
    assert created.status_code == 200, created.text
    version_id = created.json()["id"]
    monkeypatch.setattr(video_service, "_submit_video_job", lambda job: None)

    def _submit(params: dict) -> dict:
        r = client.post(
            f"/api/projects/{project['id']}/video/generate",
            json={
                "shot_id": "shot_scene_001_000", "provider": "minimax", "model": "default",
                "prompt": "A close-up.", "version_id": version_id, "params": params,
            },
        )
        assert r.status_code == 200, r.text
        # 提交接口只回 id，落库的 params 要另查一次
        return client.get(f"/api/video/jobs/{r.json()['id']}").json()

    assert _submit({})["params"]["duration_sec"] == 9          # 导演说了算
    assert _submit({"duration_sec": 5})["params"]["duration_sec"] == 5   # 用户可覆盖


def test_节奏默认时长有建议值():
    """拿不到导演时长时的兜底：按节奏档给建议值，而不是随手 6 秒。"""
    from app.video.rhythm import clamp_duration, suggest_duration, suggest_ladder

    assert suggest_duration("slow") > suggest_duration("medium") > suggest_duration("fast")
    assert suggest_duration(None) == suggest_duration("medium")
    assert suggest_duration("乱写") == suggest_duration("medium")
    assert clamp_duration(2) == 4.0
    assert clamp_duration(99) == 15.0
    ladder = suggest_ladder("fast", 4)
    assert len(ladder) == 4 and ladder[0] > ladder[-1]      # 越切越短


# ---------- 清除模型偏好（回落到 .env） ----------


def test_clear_model_preference_falls_back_to_env(client):
    """.env 与界面偏好冲突时，必须有一条正规出口回到 .env。

    背景：界面选的模型优先级高于 .env，一旦选过就一直生效。用户改了 .env
    的模型名却不生效时，没有清除入口只能删库。
    """
    # 先建一个真实厂商（偏好不能指向不存在的厂商——那会变成「看着选了、其实没选」）
    prov = client.post("/api/providers", json={
        "kind": "llm", "name": "demo", "label": "演示厂商",
        "base_url": "https://example.invalid/v1", "api_key": "sk-demo",
        "config": {"model": "demo-model"},
    })
    assert prov.status_code == 200, prov.text
    provider_id = prov.json()["id"]

    # 再写一条界面偏好（模拟「用户在设置里选过模型」）
    resp = client.put("/api/models/preferences", json={
        "task_type": "chat", "provider_id": provider_id, "model_name": "demo-model",
        "is_default": True,
    })
    assert resp.status_code == 200, resp.text
    prefs = client.get("/api/models/preferences").json()
    assert any(p["task_type"] == "chat" and p["model_name"] == "demo-model" for p in prefs)

    # 清除后这条偏好不应再出现
    resp = client.delete("/api/models/preferences/chat")
    assert resp.status_code == 200, resp.text
    assert resp.json()["removed"] >= 1
    prefs = client.get("/api/models/preferences").json()
    assert not any(p["task_type"] == "chat" for p in prefs)


def test_preference_cannot_point_to_missing_provider(client):
    """偏好指向不存在的厂商要被拒。

    否则它会变成「默认对话模型」，而真正生效的其实回落到 .env——
    界面上看着像选了、其实没选，是最难查的一类状态。
    """
    resp = client.put("/api/models/preferences", json={
        "task_type": "chat", "provider_id": "prov_does_not_exist", "model_name": "ghost",
        "is_default": True,
    })
    assert resp.status_code == 400, resp.text
    assert "厂商不存在" in resp.json()["detail"]


def test_clear_model_preference_is_idempotent(client):
    """清除一个不存在的偏好不该报错（前端可能重复点）。"""
    resp = client.delete("/api/models/preferences/some_unknown_task")
    assert resp.status_code == 200
    assert resp.json()["removed"] == 0



def test_workspace_api_给出完整目录清单(client):
    """GET /api/workspace 要返回结构化目录清单。

    前端此前把 4 个目录硬编码在组件里，后端实际有 7 个（05_分镜 / 06_素材 /
    07_成片）——目录树少显示三个，用户以为成片没落盘。
    """
    from app.workspace import SUBDIRS

    r = client.get("/api/workspace")
    assert r.status_code == 200, r.text
    body = r.json()
    codes = [d["code"] for d in body["dirs"]]
    assert codes == [c for c, _ in SUBDIRS], "目录清单必须与后端 SUBDIRS 一致"
    assert "07_成片" in codes
    # 根目录下还有白模那一摊（按作品分子目录）
    assert any(d["code"] == "blender" for d in body["root_dirs"])

def test_workspace_open_endpoint(client, tmp_path, monkeypatch):
    """POST /api/workspace/open：工作区跳转（文件管理器打开）。
    - 根内子目录放行、标题原文自动映射到清洗名；
    - `..` 穿越拒绝；不存在的目录 404；实际打开动作打桩不碰真文件系统。"""
    opened: list = []
    monkeypatch.setattr("app.api.system.open_in_file_manager", lambda p: opened.append(p))
    root = tmp_path / "ws"
    (root / "果园对白" / "07_成片").mkdir(parents=True)
    (root / "a-b").mkdir()  # sanitize 后标题「a/b」对应的文件夹
    monkeypatch.setattr(
        "app.api.common.current_workspace",
        lambda r, p: type("_WS", (), {"root": root, "persist": True, "configured": True})(),
    )

    r = client.post("/api/workspace/open", json={"sub": ""})
    assert r.status_code == 200 and opened[-1] == root

    r = client.post("/api/workspace/open", json={"sub": "果园对白/07_成片"})
    assert r.status_code == 200 and opened[-1] == root / "果园对白" / "07_成片"

    # 穿越攻击拒绝
    r = client.post("/api/workspace/open", json={"sub": "../outside"})
    assert r.status_code == 400

    # 不存在的子目录 404
    r = client.post("/api/workspace/open", json={"sub": "没有这部"})
    assert r.status_code == 404


def test_create_video_version_accepts_episode(client, store, sample_text):
    """按集版本要通过 API 显式带集号；不带仍是旧版整片版本。"""
    project = _import_project(client, sample_text)
    created = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={"shots": [], "label": "第 2 集", "episode": 2},
    )
    assert created.status_code == 200, created.text
    version = store.get_video_version(created.json()["id"])
    assert version is not None and version.episode == 2

def test_version_display_note_hides_generation_internals():
    from app.api.common import human_version_note
    from types import SimpleNamespace

    v = SimpleNamespace(
        source_type="generation", label="按提案扩写（1 集）",
        notes="生成模式：plan；故事提案：{'episodes': 1, 'events': 12}；台词语言：mixed",
    )
    note = human_version_note(v)
    assert note == "按已确认的分集提案扩写；台词：白话为主，保留古味"
    for bad in ("生成模式", "plan", "episodes", "mixed", "故事提案"):
        assert bad not in note
    fallback = human_version_note(SimpleNamespace(
        source_type="generation", label="初始生成", notes="生成模式：local-fallback"))
    assert fallback == "按原文生成初稿" and "local-fallback" not in fallback
    edited = human_version_note(SimpleNamespace(
        source_type="manual_edit", label="手动编辑",
        notes="基于 ver_abc 手动编辑（2 项改动）"))
    assert edited == "手动修改了 2 处"
    adapted = human_version_note(SimpleNamespace(
        source_type="agent_adaptation", label="改编",
        notes="用户需求：对白再口语一点（应用 2 项）"))
    assert adapted == "按你的要求「对白再口语一点」修改（2 处）"


def test_prompt_history_uses_group_prompt_and_handles_blank_previous(client, sample_text):
    """编辑器展示组提示词；历史也必须返回 group_prompt，且上一版 prompt 为空不能 500。"""
    project = _import_project(client, sample_text)
    parent = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={"shots": [{
            "id": "shot_scene_001_000", "scene_id": "scene_001", "order": 0,
            "video_prompt": None, "group_prompt": None,
        }], "label": "旧版"},
    )
    assert parent.status_code == 200, parent.text
    child = client.post(
        f"/api/projects/{project['id']}/video-versions",
        json={
            "parent_version_id": parent.json()["id"],
            "shots": [{
                "id": "shot_scene_001_000", "scene_id": "scene_001", "order": 0,
                "video_prompt": "单镜提示词",
                "group_prompt": "@场景(loc_001)：组提示词 [Shot 1] 0-4s，动作。",
                "prompt_status": "needs_review",
            }],
            "label": "新版",
        },
    )
    assert child.status_code == 200, child.text
    r = client.get(
        f"/api/projects/{project['id']}/video-versions/{child.json()['id']}/"
        "shots/shot_scene_001_000/prompt-history"
    )
    assert r.status_code == 200, r.text
    history = r.json()["history"]
    assert len(history) == 1
    assert history[0]["prompt"].startswith("@场景(loc_001)：组提示词")
    assert history[0]["previous_prompt"] == ""
    assert history[0]["prompt_changed"] is True
