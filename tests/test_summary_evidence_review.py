import hashlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.memory import _summary_state, review_summary_evidence
from app.store import ChatMessage


def _case(store, content="主角暗号是白色纸鹤。"):
    conv = store.create_conversation(project_id=None, title="证据复核")
    msg = store.save_chat_message(thread_id=conv.id, role="user", content=content)
    summary = "- 主角暗号是白色纸鹤。"
    store.set_conversation_summary(conv.id, _summary_state({}, summary, [msg]))
    return conv, msg, {"summary_sha256": hashlib.sha256(summary.encode()).hexdigest(),
                       "claim": "主角暗号是白色纸鹤。",
                       "evidence": [{"message_id": msg.id, "quote": "白色纸鹤"}]}


class Model:
    def __init__(self, content='{"verdict":"supports","reason":"原文明确提及。"}', callback=None):
        self.content, self.callback, self.calls, self.messages = content, callback, 0, None

    def bind(self, **_kwargs):
        return self

    def invoke(self, messages):
        self.calls += 1
        self.messages = messages
        if self.callback:
            self.callback()
        return SimpleNamespace(content=self.content, usage_metadata={"input_tokens": 10, "output_tokens": 5})


def test_review_is_advisory_and_includes_full_source(store):
    conv, _, request = _case(store, "虽然有人提议白色纸鹤，但用户拒绝了这个方案。")
    model = Model('{"verdict":"contradicts","reason":"方案被拒绝。"}')
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id, **request)
    assert result["verdict"] == "contradicts" and result["is_verified_fact"] is False
    assert result["scope"] == "selected_sources_only" and result["chronology"] == "recorded_message_time_only"
    assert result["time_is_event_time"] is False
    assert "用户拒绝了" in model.messages[1]["content"]


@pytest.mark.parametrize("response", ["不是 JSON", '{"verdict":"supports"}', '{"verdict":"verified","reason":"好"}'])
def test_review_invalid_model_output_fails_closed(store, response):
    conv, _, request = _case(store)
    model = Model(response)
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id, **request)
    assert result["status"] == "not_assessed" and result["verdict"] == "insufficient"
    assert result["usage"]["input_tokens"] == 10


def test_review_rejects_foreign_legacy_and_long_sources_before_model(store):
    conv, msg, request = _case(store)
    model = Model()
    llm = SimpleNamespace(available=True, chat=lambda: model)
    foreign = store.create_conversation(project_id=None, title="乙")
    foreign_msg = store.save_chat_message(thread_id=foreign.id, role="user", content="白色纸鹤")
    bad = {**request, "evidence": [{"message_id": foreign_msg.id, "quote": "白色纸鹤"}]}
    assert review_summary_evidence(store, llm, conv.id, **bad)["status"] == "not_assessed"
    store.set_conversation_summary(conv.id, {"summary": "- 主角暗号是白色纸鹤。", "source_message_ids": [msg.id]})
    assert review_summary_evidence(store, llm, conv.id, **request)["status"] == "not_assessed"
    conv2, _, long_request = _case(store, "白色纸鹤" + "甲" * 12001)
    assert review_summary_evidence(store, llm, conv2.id, **long_request)["status"] == "not_assessed"
    assert model.calls == 0


def test_review_long_source_keeps_full_context_and_budget_is_shared(store):
    content = "开头写着不采用白色纸鹤。" + "雨夜。" * 2000 + "结尾再次确认不采用白色纸鹤。"
    conv, msg, request = _case(store, content)
    model = Model('{"verdict":"contradicts","reason":"首尾都是否定。"}')
    llm = SimpleNamespace(available=True, chat=lambda: model)
    result = review_summary_evidence(store, llm, conv.id, **request)
    sent = json.loads(model.messages[1]["content"])["sources"][0]["content"]
    assert result["status"] == "model_suggestion" and sent == content
    assert "开头写着" in sent and "结尾再次确认" in sent
    model.calls = 0
    repeated = {**request, "evidence": request["evidence"] + [{"message_id": msg.id, "quote": "结尾再次确认"}]}
    result = review_summary_evidence(store, llm, conv.id, **repeated)
    assert result["status"] == "model_suggestion" and model.calls == 1
    assert len(json.loads(model.messages[1]["content"])["sources"]) == 1
    second = store.save_chat_message(thread_id=conv.id, role="user", content="白色纸鹤" + "乙" * 7000)
    store.set_conversation_summary(conv.id, _summary_state({}, "- 主角暗号是白色纸鹤。", [msg, second]))
    over = {**request, "evidence": request["evidence"] + [{"message_id": second.id, "quote": "白色纸鹤"}]}
    model.calls = 0
    result = review_summary_evidence(store, llm, conv.id, **over)
    assert result["status"] == "not_assessed" and "总字数过长" in result["reason"]
    assert model.calls == 0
    boundary, _, boundary_request = _case(store, "白色纸鹤" + "甲" * 11996)
    result = review_summary_evidence(store, llm, boundary.id, **boundary_request)
    assert result["status"] == "model_suggestion" and model.calls == 1


def test_review_rejects_image_sources_before_model(store):
    conv = store.create_conversation(project_id=None, title="图片来源")
    msg = store.save_chat_message(thread_id=conv.id, role="user", content="暗号是白色纸鹤。", images=[{"id": "img_1"}])
    summary = "- 暗号是白色纸鹤。"
    store.set_conversation_summary(conv.id, _summary_state({}, summary, [msg]))
    model = Model()
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id,
        summary_sha256=hashlib.sha256(summary.encode()).hexdigest(), claim="暗号是白色纸鹤。",
        evidence=[{"message_id": msg.id, "quote": "白色纸鹤"}])
    assert result["status"] == "not_assessed" and "图片" in result["reason"] and model.calls == 0


def test_review_rejects_legacy_unknown_image_history(store):
    conv, msg, request = _case(store)
    state = dict(store.get_conversation(conv.id).summary)
    state.pop("source_had_images")
    store.set_conversation_summary(conv.id, state)
    model = Model()
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id, **request)
    assert result["status"] == "not_assessed" and "图片" in result["reason"] and model.calls == 0


def test_review_rejects_sources_with_tool_events_or_unknown_history(store):
    conv = store.create_conversation(project_id=None, title="附加内容")
    msg = store.save_chat_message(thread_id=conv.id, role="assistant", content="暗号是白色纸鹤。",
                                  events=[{"type": "tool_result", "summary": "未确认"}])
    summary = "- 暗号是白色纸鹤。"
    store.set_conversation_summary(conv.id, _summary_state({}, summary, [msg]))
    request = {"summary_sha256": hashlib.sha256(summary.encode()).hexdigest(), "claim": "暗号是白色纸鹤。",
               "evidence": [{"message_id": msg.id, "quote": "白色纸鹤"}]}
    model = Model()
    llm = SimpleNamespace(available=True, chat=lambda: model)
    result = review_summary_evidence(store, llm, conv.id, **request)
    assert result["status"] == "not_assessed" and "附加信息" in result["reason"]
    assert model.calls == 0
    conv2, _, old_request = _case(store)
    old_state = dict(store.get_conversation(conv2.id).summary)
    old_state.pop("source_had_supplemental")
    store.set_conversation_summary(conv2.id, old_state)
    result = review_summary_evidence(store, llm, conv2.id, **old_request)
    assert result["status"] == "not_assessed" and "附加信息" in result["reason"]
    assert model.calls == 0


def test_review_discards_result_if_source_changes_during_call(store):
    conv, msg, request = _case(store)
    def change():
        with store.session() as session:
            session.get(ChatMessage, msg.id).content = "改变后的白色纸鹤。"
            session.commit()
    model = Model(callback=change)
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id, **request)
    assert result["status"] == "not_assessed" and "发生变化" in result["reason"]
    assert result["usage"]["input_tokens"] == 10


def test_review_sorts_recorded_times_and_preserves_ties(store):
    conv = store.create_conversation(project_id=None, title="时序")
    first = store.save_chat_message(thread_id=conv.id, role="user", content="暗号白色纸鹤。")
    second = store.save_chat_message(thread_id=conv.id, role="user", content="后来取消白色纸鹤。")
    stamp = datetime(2026, 1, 1, 0, 0)
    with store.session() as session:
        session.get(ChatMessage, first.id).created_at = stamp
        session.get(ChatMessage, second.id).created_at = stamp + timedelta(seconds=1)
        session.commit()
    first, second = store.get_chat_message(conv.id, first.id), store.get_chat_message(conv.id, second.id)
    summary = "- 暗号白色纸鹤"
    store.set_conversation_summary(conv.id, _summary_state({}, summary, [first, second]))
    model = Model()
    refs = [{"message_id": second.id, "quote": "白色纸鹤"}, {"message_id": first.id, "quote": "白色纸鹤"}]
    llm = SimpleNamespace(available=True, chat=lambda: model)
    result = review_summary_evidence(store, llm, conv.id, summary_sha256=hashlib.sha256(summary.encode()).hexdigest(),
                                     claim="暗号白色纸鹤", evidence=refs)
    assert result["recorded_order_groups"] == [[first.id], [second.id]]
    assert [x["message_id"] for x in json.loads(model.messages[1]["content"])["sources"]] == [first.id, second.id]
    with store.session() as session:
        session.get(ChatMessage, second.id).created_at = stamp
        session.commit()
    # 时间被改动时必须拒绝，而不是重新解释旧摘要。
    result = review_summary_evidence(store, llm, conv.id, summary_sha256=hashlib.sha256(summary.encode()).hexdigest(),
                                     claim="暗号白色纸鹤", evidence=refs)
    assert result["status"] == "not_assessed"
    second = store.get_chat_message(conv.id, second.id)
    store.set_conversation_summary(conv.id, _summary_state({}, summary, [first, second]))
    result = review_summary_evidence(store, llm, conv.id, summary_sha256=hashlib.sha256(summary.encode()).hexdigest(),
                                     claim="暗号白色纸鹤", evidence=refs)
    assert len(result["recorded_order_groups"]) == 1 and set(result["recorded_order_groups"][0]) == {first.id, second.id}
    assert result["status"] == "not_assessed" and result["chronology"] == "recorded_time_tie"
    assert model.calls == 1


def test_review_old_summary_without_times_does_not_guess_order(store):
    conv, _, request = _case(store)
    state = dict(store.get_conversation(conv.id).summary)
    state.pop("source_recorded_at")
    store.set_conversation_summary(conv.id, state)
    model = Model()
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id, **request)
    assert result["chronology"] == "not_checked" and result["recorded_order_groups"] == []
    assert "recorded_at" not in json.loads(model.messages[1]["content"])["sources"][0]


def test_review_multiple_legacy_sources_without_times_does_not_call_model(store):
    conv = store.create_conversation(project_id=None, title="旧时序")
    first = store.save_chat_message(thread_id=conv.id, role="user", content="原先采用白色纸鹤。")
    second = store.save_chat_message(thread_id=conv.id, role="user", content="后来取消白色纸鹤。")
    summary = "- 暗号白色纸鹤"
    state = _summary_state({}, summary, [first, second])
    state.pop("source_recorded_at")
    store.set_conversation_summary(conv.id, state)
    model = Model()
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id,
        summary_sha256=hashlib.sha256(summary.encode()).hexdigest(), claim="暗号白色纸鹤",
        evidence=[{"message_id": first.id, "quote": "白色纸鹤"}, {"message_id": second.id, "quote": "白色纸鹤"}])
    assert result["status"] == "not_assessed" and result["chronology"] == "not_checked"
    assert model.calls == 0


def test_review_discards_if_recorded_time_changes_during_call(store):
    conv, msg, request = _case(store)
    def change():
        with store.session() as session:
            row = session.get(ChatMessage, msg.id)
            row.created_at = row.created_at + timedelta(days=1)
            session.commit()
    model = Model(callback=change)
    result = review_summary_evidence(store, SimpleNamespace(available=True, chat=lambda: model), conv.id, **request)
    assert result["status"] == "not_assessed" and "发生变化" in result["reason"]


def test_real_evaluation_harness_repeats_and_records_usage(monkeypatch):
    from evals import semantic_evidence
    model = Model()
    monkeypatch.setattr(semantic_evidence, "_configured_chat", lambda: object())
    monkeypatch.setattr(semantic_evidence, "build_chat_model", lambda _: model)
    snapshots = []
    report = semantic_evidence.run(2, repeat=2, on_progress=lambda r: snapshots.append(r))
    assert report["complete"] and len(report["results"]) == 22
    assert report["usage"] == {"input_tokens": 180, "output_tokens": 90}
    assert len(snapshots) == 22 and len(snapshots[0]["results"]) == 1
    selected = semantic_evidence.run(2, case_ids=["long_support", "oversized_source"])
    assert selected["complete"] and len(selected["results"]) == 2
    assert selected["usage"] == {"input_tokens": 10, "output_tokens": 5}
    with pytest.raises(ValueError):
        semantic_evidence.run(2, case_ids=["unknown"])
