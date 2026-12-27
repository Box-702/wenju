from __future__ import annotations

import time
from threading import Event

import pytest
from langchain_core.messages import AIMessage

from app.chat.loop import AgentLoop, user_message
from app.chat.turn_queue import QueueFull, Turn, TurnQueue


def _wait(predicate):
    until = time.monotonic() + 3
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("worker did not reach expected state")


def test_queue_fifo_capacity_withdraw_idempotency_and_guide(monkeypatch):
    entered = Event()
    release = Event()
    started = []

    def fake_stream(_store, _llm, _settings, *, message, interrupted, **_kwargs):
        started.append(message)
        if message == "first":
            entered.set()
            release.wait(2)
            yield {"event": "done", "data": {"interrupted": interrupted()}}
        else:
            yield {"event": "done", "data": {"reply": message}}

    monkeypatch.setattr("app.chat.turn_queue.conductor.chat_stream", fake_stream)
    queue = TurnQueue(None, None, None)

    def turn(n, message, *, guide=False, thread="a"):
        return Turn(str(n), thread, None, None, message, [], [], guide)

    queue.submit(turn(0, "first"))
    assert entered.wait(2)
    for i in range(1, 6):
        assert queue.submit(turn(i, str(i)))["position"] == i
    assert queue.submit(turn(5, "5"))["position"] == 5
    with pytest.raises(QueueFull):
        queue.submit(turn(6, "six"))
    assert queue.cancel("a", "2")
    assert not queue.cancel("a", "0")
    assert [t["position"] for t in queue.status("a")["waiting"]] == [1, 2, 3, 4]
    queue.submit(turn(7, "guide", guide=True))
    assert queue.turns[queue._key("a", "0")].stop.is_set()
    assert queue.status("a")["waiting"][0]["message"] == "guide"
    queue.submit(turn(8, "other thread", thread="b"))
    _wait(lambda: queue.turns[queue._key("b", "8")].state == "done")
    release.set()
    _wait(lambda: not queue.status("a")["active"])
    assert started == ["first", "other thread", "guide", "1", "3", "4", "5"]
    assert queue.events("a", "0")["events"][-1]["data"]["interrupted"]


def test_interruption_stops_before_next_tool():
    stop = Event()
    calls = []

    class Tool:
        name = "one"
        description = "one"

        def invoke(self, _args):
            calls.append("one")
            stop.set()
            return "done"

    class Model:
        def bind_tools(self, _tools):
            return self

        def invoke(self, _messages):
            return AIMessage(content="", tool_calls=[
                {"name": "one", "args": {}, "id": "a"},
                {"name": "one", "args": {}, "id": "b"},
            ])

    class LLM:
        available = True

        def chat(self):
            return Model()

    result = AgentLoop(LLM(), [Tool()], interrupted=stop.is_set).run([user_message("go")])
    assert calls == ["one"]
    assert any(event["type"] == "_interrupted" for event in result.events)


def test_fast_turn_changes_revision_even_when_poll_misses_running(monkeypatch):
    monkeypatch.setattr("app.chat.turn_queue.conductor.chat_stream",
                        lambda *_args, **_kwargs: iter([{"event": "done", "data": {"reply": "ok"}}]))
    queue = TurnQueue(None, None, None)
    before = queue.status("a")["revision"]
    queue.submit(Turn("same-id", "a", None, None, "one", [], []))
    _wait(lambda: queue.status("a")["active"] is None)
    assert queue.status("a")["revision"] > before
    # Client request ids are scoped to the conversation, including another window.
    queue.submit(Turn("same-id", "b", None, None, "two", [], []))
    _wait(lambda: queue.status("b")["active"] is None)


def test_reconnected_client_can_stop_running_turn(monkeypatch):
    entered, release = Event(), Event()
    calls = []
    def stream(*_args, interrupted, **_kwargs):
        calls.append("start")
        entered.set()
        release.wait(3)
        yield {"event": "done", "data": {"interrupted": interrupted()}}
    monkeypatch.setattr("app.chat.turn_queue.conductor.chat_stream", stream)
    queue = TurnQueue(None, None, None)
    queue.submit(Turn("turn-one", "thread", None, None, "hello", [], []))
    assert entered.wait(2)
    assert queue.status("thread")["active"]["id"] == "turn-one"
    assert not queue.stop_running("other", "turn-one")
    assert queue.stop_running("thread", "turn-one")
    assert queue.status("thread")["active"]["stopping"]
    release.set()
    _wait(lambda: queue.status("thread")["active"] is None)
    assert queue.events("thread", "turn-one")["state"] == "interrupted"
    assert calls == ["start"]


def test_pending_choice_holds_queued_turns_until_resolved(monkeypatch):
    """确认卡没拍板时，下一条排队消息不能立刻进入下一轮（防重复发卡）。"""
    entered, release = Event(), Event()
    started = []

    class FakeStore:
        pending = False
        pending_conv = "a"

        def has_pending_choice(self, project_id, conversation_id=None):
            return self.pending and (conversation_id or "") == self.pending_conv

    store = FakeStore()

    def fake_stream(_store, _llm, _settings, *, message, interrupted, **_kwargs):
        started.append(message)
        if message == "first":
            entered.set()
            release.wait(2)
            store.pending = True  # 本轮发出确认卡
            yield {"event": "done", "data": {"interrupted": interrupted()}}
        else:
            yield {"event": "done", "data": {"reply": message}}

    monkeypatch.setattr("app.chat.turn_queue.conductor.chat_stream", fake_stream)
    queue = TurnQueue(store, None, None)
    queue.submit(Turn("t1", "a", "p1", "a", "first", [], []))
    assert entered.wait(2)
    queue.submit(Turn("t2", "a", "p1", "a", "next", [], []))
    # 另一条会话的卡不该挡住本会话
    queue.submit(Turn("other", "b", "p2", "b", "other", [], []))
    _wait(lambda: queue.turns[queue._key("b", "other")].state == "done")
    release.set()
    _wait(lambda: queue.turns[queue._key("a", "t1")].state == "done")
    time.sleep(.05)

    assert started == ["first", "other"], "确认卡未拍板时排队消息不能立刻进入"
    assert queue.status("a")["active"] is None
    assert queue.status("a")["waiting_for_choice"] is True
    assert queue.status("a")["waiting"][0]["message"] == "next"

    # 拍板后由接口调用 resume 放行
    store.pending = False
    queue.resume("a")
    _wait(lambda: queue.turns[queue._key("a", "t2")].state == "done")
    assert started == ["first", "other", "next"]
    assert queue.status("a")["waiting_for_choice"] is False


def test_stop_endpoint_targets_active_global_turn(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.api import chat

    entered, release = Event(), Event()
    def stream(*_args, interrupted, **_kwargs):
        entered.set()
        release.wait(3)
        yield {"event": "done", "data": {"interrupted": interrupted()}}
    monkeypatch.setattr("app.chat.turn_queue.conductor.chat_stream", stream)
    queue = TurnQueue(None, None, None)
    monkeypatch.setattr(chat.deps, "chat_turn_queue", lambda: queue)
    queue.submit(Turn("request-1", "global", None, None, "hello", [], []))
    assert entered.wait(2)
    try:
        client = TestClient(create_app())
        assert client.get("/api/chat/turns").json()["active"]["id"] == "request-1"
        response = client.post("/api/chat/turns/request-1/stop")
        assert response.status_code == 200
        assert client.get("/api/chat/turns").json()["active"]["stopping"] is True
    finally:
        release.set()
    _wait(lambda: queue.status("global")["active"] is None)
