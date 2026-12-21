from types import SimpleNamespace

import pytest

from evals import context_baseline


def test_baseline_runs_isolated_cases_and_records_evidence(monkeypatch):
    class Model:
        def bind(self, **_kwargs):
            return self

        def invoke(self, _messages):
            return SimpleNamespace(content="摘要或回答", tool_calls=[], usage_metadata={"input_tokens": 10, "output_tokens": 2})

    monkeypatch.setattr(context_baseline, "_configured_chat", lambda: object())
    monkeypatch.setattr(context_baseline, "build_chat_model", lambda _: Model())
    report = context_baseline.run(2)
    assert [r["id"] for r in report["results"]] == ["fact", "revision", "uncertain", "injection", "rejected", "no_evidence"]
    assert report["usage"] == {"input_tokens": 120, "output_tokens": 24}
    assert all(r["source"] and r["summary"] and r["answer"] for r in report["results"])


def test_baseline_rejects_insufficient_budget_before_model(monkeypatch):
    monkeypatch.setattr(context_baseline, "_configured_chat", lambda: pytest.fail("should not load model"))
    with pytest.raises(ValueError, match="预算"):
        context_baseline.run(0.01)


def test_baseline_retains_partial_results_when_call_fails(monkeypatch):
    class Model:
        calls = 0
        def bind(self, **_kwargs):
            return self
        def invoke(self, _messages):
            self.calls += 1
            if self.calls == 4:
                raise RuntimeError("服务不可用")
            return SimpleNamespace(content="内容", tool_calls=[], usage_metadata={"input_tokens": 10, "output_tokens": 2})
    model = Model()
    monkeypatch.setattr(context_baseline, "_configured_chat", lambda: object())
    monkeypatch.setattr(context_baseline, "build_chat_model", lambda _: model)
    snapshots = []
    report = context_baseline.run(2, repeat=2, on_progress=lambda result: snapshots.append(result.copy()))
    assert not report["complete"] and len(report["results"]) == 2
    assert report["results"][0]["complete"]
    assert not report["results"][1]["complete"] and "服务不可用" in report["results"][1]["error"]
    assert len(snapshots) == 2 and len(snapshots[0]["results"]) == 1
