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
