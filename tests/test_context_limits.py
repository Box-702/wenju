from types import SimpleNamespace

from app.chat.loop import AgentLoop, user_message
from app.memory import compress_history_if_needed


class Model:
    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    def invoke(self, _messages):
        self.calls += 1
        if self.error:
            raise self.error
        return SimpleNamespace(content="ok", tool_calls=[])


def test_oversize_single_input_stops_before_model():
    model = Model()
    llm = SimpleNamespace(available=True, chat=lambda: model)
    result = AgentLoop(llm, []).run([user_message("文" * 120001)])
    assert model.calls == 0
    assert result.truncated and "分段" in result.text


def test_small_context_provider_error_is_explained_without_retry():
    model = Model(RuntimeError("maximum context length exceeded"))
    llm = SimpleNamespace(available=True, chat=lambda: model)
    result = AgentLoop(llm, []).run([user_message("短问题")])
    assert model.calls == 1
    assert result.truncated and "模型" in result.text and "分段" in result.text


def test_compress_trigger_reasons_cover_partial_count_char():
    from app.memory import (
        COMPRESS_CHAR_TRIGGER, COMPRESS_TRIGGER, _compress_trigger_reasons,
    )

    pending = [SimpleNamespace(id=str(i), role="user", content="x") for i in range(COMPRESS_TRIGGER)]
    assert _compress_trigger_reasons(pending, 0, {}) == ["count"]
    assert _compress_trigger_reasons(pending[:1], COMPRESS_CHAR_TRIGGER, {}) == ["char"]
    assert _compress_trigger_reasons(pending[:1], 0, {"id": "x"}) == ["partial"]
    assert _compress_trigger_reasons(pending, COMPRESS_CHAR_TRIGGER, {}) == ["count", "char"]
    assert _compress_trigger_reasons([], 0, {}) == []


def test_compress_triggers_on_char_waterline_before_message_count(store, caplog):
    """待压缩段只有 2 条（< COMPRESS_TRIGGER），但字符合计超一档摘要预算时也应提前压一档。"""
    import logging

    from app.memory import RECENT_KEEP, SUMMARY_INPUT_CHAR_LIMIT, compress_history_if_needed

    conv = store.create_conversation(project_id=None, title="几条超长消息")
    half = SUMMARY_INPUT_CHAR_LIMIT // 2 + 100
    first = store.save_chat_message(
        thread_id=conv.id, role="user", content="甲" * half, payload=[], events=[])
    store.save_chat_message(
        thread_id=conv.id, role="user", content="乙" * half, payload=[], events=[])
    for i in range(RECENT_KEEP):
        store.save_chat_message(
            thread_id=conv.id, role="user", content=f"近期{i}", payload=[], events=[])
    requests = []
    class SummaryModel:
        def invoke(self, request):
            requests.append(request[1]["content"])
            return SimpleNamespace(content="事实清单")
    llm = SimpleNamespace(available=True, chat=lambda: SummaryModel())
    with caplog.at_level(logging.INFO):
        summary, remaining = compress_history_if_needed(store, llm, conv.id)
    assert summary == "事实清单" and len(requests) == 1
    assert store.get_conversation(conv.id).summary.get("covered_until_id") == first.id
    # 一轮只压一档：第二条长消息仍在返回窗口，留给下一轮摘要
    assert len(remaining) == RECENT_KEEP + 1
    trigger_log = next(r.getMessage() for r in caplog.records if "会话摘要触发" in r.getMessage())
    assert "trigger=char" in trigger_log
    assert "pending=2条/" in trigger_log and "batch=1条/" in trigger_log and "remaining=1条" in trigger_log


def test_summary_batches_preserve_uncovered_messages():
    messages = [SimpleNamespace(id=str(i), role="user", content="文" * 400) for i in range(80)]
    class Store:
        state = {}
        def list_chat_messages(self, *_args, **_kwargs):
            return messages
        def get_conversation(self, _id):
            return SimpleNamespace(summary=self.state)
        def set_conversation_summary(self, _id, state):
            self.state = state
    requests = []
    class SummaryModel:
        def invoke(self, request):
            requests.append(request[1]["content"])
            return SimpleNamespace(content="摘要")
    store = Store()
    llm = SimpleNamespace(available=True, chat=lambda: SummaryModel())
    _, remaining = compress_history_if_needed(store, llm, "thread")
    anchor = int(store.state["covered_until_id"])
    assert len(requests[0]) < 12_100
    assert 0 < anchor < 60
    assert remaining[0].id == str(anchor + 1)
    _, remaining2 = compress_history_if_needed(store, llm, "thread")
    assert int(store.state["covered_until_id"]) > anchor
    assert remaining2[0].id == str(int(store.state["covered_until_id"]) + 1)


def test_summary_preserves_full_message_and_rejects_empty_result(store):
    conv = store.create_conversation(project_id=None, title="长消息")
    first = store.save_chat_message(thread_id=conv.id, role="user", content="甲" * 450 + "尾部关键事实")
    for i in range(26):
        store.save_chat_message(thread_id=conv.id, role="user", content=f"消息{i}")
    store.set_conversation_summary(conv.id, {"summary": "旧事实"})
    requests = []
    class SummaryModel:
        def invoke(self, request):
            requests.append(request[1]["content"])
            return SimpleNamespace(content="")
    summary, remaining = compress_history_if_needed(store, SimpleNamespace(available=True, chat=SummaryModel), conv.id)
    assert "尾部关键事实" in requests[0]
    assert summary == "旧事实" and remaining[0].id == first.id
    assert store.get_conversation(conv.id).summary == {"summary": "旧事实"}


def test_summary_starts_before_recent_200_and_keeps_oversized_message(store):
    conv = store.create_conversation(project_id=None, title="超长历史")
    first = store.save_chat_message(thread_id=conv.id, role="user", content="早期关键事实")
    for i in range(220):
        store.save_chat_message(thread_id=conv.id, role="user", content=f"消息{i}")
    requests = []
    class SummaryModel:
        def invoke(self, request):
            requests.append(request[1]["content"])
            return SimpleNamespace(content="摘要")
    compress_history_if_needed(store, SimpleNamespace(available=True, chat=SummaryModel), conv.id)
    assert "早期关键事实" in requests[0]
    conv2 = store.create_conversation(project_id=None, title="超长单条")
    oversized = store.save_chat_message(thread_id=conv2.id, role="user", content="甲" * 12001)
    for i in range(26):
        store.save_chat_message(thread_id=conv2.id, role="user", content=f"消息{i}")
    llm = SimpleNamespace(available=True, chat=SummaryModel)
    summary, remaining = compress_history_if_needed(store, llm, conv2.id)
    assert not summary and remaining[0].id == oversized.id
    assert store.get_conversation(conv2.id).summary["partial"]["id"] == oversized.id
    assert not store.get_conversation(conv2.id).summary.get("source_message_ids")
    summary, remaining = compress_history_if_needed(store, llm, conv2.id)
    assert summary == "摘要" and remaining[0].id != oversized.id
    assert store.get_conversation(conv2.id).summary["covered_until_id"] == oversized.id
    assert store.get_conversation(conv2.id).summary["source_message_ids"] == [oversized.id]
    assert store.get_conversation(conv2.id).summary["sources_complete"] is True
    assert first.id != oversized.id


def test_split_summary_failure_preserves_progress_and_retries(store):
    conv = store.create_conversation(project_id=None, title="分段重试")
    first = store.save_chat_message(thread_id=conv.id, role="user", content="甲" * 12000 + "尾部事实")
    for i in range(26):
        store.save_chat_message(thread_id=conv.id, role="user", content=f"消息{i}")
    requests = []
    class SummaryModel:
        def invoke(self, request):
            requests.append(request[1]["content"])
            if len(requests) == 2:
                raise RuntimeError("临时故障")
            return SimpleNamespace(content="已处理事实")
    llm = SimpleNamespace(available=True, chat=SummaryModel)
    compress_history_if_needed(store, llm, conv.id)
    state = store.get_conversation(conv.id).summary
    summary, remaining = compress_history_if_needed(store, llm, conv.id)
    assert not summary and remaining[0].id == first.id
    assert store.get_conversation(conv.id).summary == state
    compress_history_if_needed(store, llm, conv.id)
    assert "尾部事实" in requests[2]
    assert store.get_conversation(conv.id).summary["covered_until_id"] == first.id


def test_split_summary_restarts_if_images_change(store):
    from app.store import ChatMessage
    conv = store.create_conversation(project_id=None, title="分段图片变化")
    first = store.save_chat_message(thread_id=conv.id, role="user", content="甲" * 12000 + "尾部事实")
    for i in range(26):
        store.save_chat_message(thread_id=conv.id, role="user", content=f"消息{i}")
    class SummaryModel:
        def invoke(self, _request):
            return SimpleNamespace(content="已处理事实")
    llm = SimpleNamespace(available=True, chat=SummaryModel)
    compress_history_if_needed(store, llm, conv.id)
    first_state = store.get_conversation(conv.id).summary
    with store.session() as session:
        session.get(ChatMessage, first.id).images_json = '[{"id":"img_1"}]'
        session.commit()
    _, remaining = compress_history_if_needed(store, llm, conv.id)
    next_state = store.get_conversation(conv.id).summary
    assert remaining[0].id == first.id and not next_state.get("covered_until_id")
    assert next_state["partial"]["offset"] == first_state["partial"]["offset"]
    assert next_state["partial"]["images_digest"] != first_state["partial"]["images_digest"]


def test_split_summary_restarts_if_recorded_time_changes(store):
    from datetime import timedelta
    from app.store import ChatMessage
    conv = store.create_conversation(project_id=None, title="分段时间变化")
    first = store.save_chat_message(thread_id=conv.id, role="user", content="甲" * 12000 + "尾部事实")
    for i in range(26):
        store.save_chat_message(thread_id=conv.id, role="user", content=f"消息{i}")
    class SummaryModel:
        def invoke(self, _request):
            return SimpleNamespace(content="已处理事实")
    llm = SimpleNamespace(available=True, chat=SummaryModel)
    compress_history_if_needed(store, llm, conv.id)
    first_state = store.get_conversation(conv.id).summary
    with store.session() as session:
        row = session.get(ChatMessage, first.id)
        row.created_at = row.created_at + timedelta(microseconds=1)
        session.commit()
    _, remaining = compress_history_if_needed(store, llm, conv.id)
    next_state = store.get_conversation(conv.id).summary
    assert remaining[0].id == first.id and not next_state.get("covered_until_id")
    assert next_state["partial"]["offset"] == first_state["partial"]["offset"]
    assert next_state["partial"]["recorded_at"] != first_state["partial"]["recorded_at"]


def test_summary_source_inputs_are_bounded_and_legacy_is_marked_incomplete():
    from app.memory import SUMMARY_SOURCE_ID_LIMIT, _summary_state
    items = [SimpleNamespace(id=str(i), content=f"消息{i}") for i in range(SUMMARY_SOURCE_ID_LIMIT + 1)]
    state = _summary_state({}, "摘要", items)
    assert len(state["source_message_ids"]) == SUMMARY_SOURCE_ID_LIMIT
    assert state["sources_complete"] is False and state["source_message_ids"][0] == "1"
    legacy = _summary_state({"summary": "旧摘要"}, "新摘要", items[:1])
    assert legacy["source_message_ids"] == ["0"] and legacy["sources_complete"] is False
    fresh = _summary_state({}, "摘要", items[:2])
    assert fresh["source_message_ids"] == ["0", "1"] and fresh["sources_complete"] is True
    resumed = _summary_state(fresh, "续摘要", items[1:3])
    assert resumed["source_message_ids"] == ["0", "1", "2"] and resumed["sources_complete"] is True
    modified = _summary_state(resumed, "重摘", [SimpleNamespace(id="0", content="消息修改")])
    assert modified["source_content_sha256"]["0"] is None
    legacy_id = _summary_state({"summary": "旧", "source_message_ids": ["0"], "sources_complete": True}, "重摘", items[:1])
    assert "0" not in legacy_id["source_content_sha256"]


def test_budget_drop_notifies_user_and_model():
    class CapturingModel(Model):
        def invoke(self, messages):
            self.messages = messages
            return super().invoke(messages)
    model = CapturingModel()
    messages = [user_message("旧" * 120000), user_message("现在的问题")]
    result = AgentLoop(SimpleNamespace(available=True, chat=lambda: model), []).run(messages)
    assert "部分较早消息未送给我" in result.text and result.text.endswith("ok")
    assert any("上下文不完整" in str(message.content) for message in model.messages)


def test_turn_tool_results_are_folded_before_aborting():
    """本轮工具结果太大时折叠旧结果，而不是因为步数变多就整轮中止。"""
    from app.chat.loop import _fold_turn_tool_results

    messages = [
        user_message("hi"),
        {"role": "tool", "tool_call_id": "c1", "name": "read_script", "content": "甲" * 6000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_script", "content": "乙" * 6000},
    ]
    # 构造到超过 80% 预算：加入足够多的工具结果
    for i in range(16):
        messages.append({
            "role": "tool", "tool_call_id": f"x{i}", "name": "read_script",
            "content": "丙" * 6000,
        })
    folded = _fold_turn_tool_results(messages, keep_from=1)
    assert folded > 0
    assert "已折叠" in messages[1]["content"]
    assert len(messages[1]["content"]) < 1000
    # 最后一条（最新结果）保留原样
    assert messages[-1]["content"] == "丙" * 6000


def test_existing_database_gets_history_order_index(tmp_path):
    from app.store import Store
    path = tmp_path / "old.db"
    url = f"sqlite:///{path.as_posix()}"
    store = Store(url)
    with store.engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_chat_messages_thread_created")
    store.engine.dispose()
    reopened = Store(url)
    with reopened.engine.connect() as conn:
        plan = conn.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT * FROM chat_messages WHERE thread_id=? ORDER BY created_at DESC",
            ("thread",),
        ).fetchall()
    assert any("ix_chat_messages_thread_created" in str(row) for row in plan)
    assert not any("TEMP B-TREE" in str(row).upper() for row in plan)
    reopened.engine.dispose()


def test_readonly_database_opens_with_or_without_history_index(tmp_path, monkeypatch):
    import sqlite3
    from sqlalchemy import create_engine
    import app.store as store_module
    path = tmp_path / "readonly.db"
    original = store_module.Store(f"sqlite:///{path.as_posix()}")
    original.engine.dispose()
    uri = path.as_uri() + "?mode=ro"
    def open_readonly():
        engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False))
        monkeypatch.setattr(store_module, "create_engine", lambda *_args, **_kwargs: engine)
        return store_module.Store("sqlite://")
    reader = open_readonly()
    assert reader.list_chat_messages("none") == []
    reader.engine.dispose()
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX ix_chat_messages_thread_created")
    reader = open_readonly()
    assert reader.list_chat_messages("none") == []
    reader.engine.dispose()
