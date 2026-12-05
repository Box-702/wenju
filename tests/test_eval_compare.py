"""评测报告对比与元数据的离线测试（零模型调用）。"""

from __future__ import annotations

import json

from evals.agent_online import _summarize_runs
from evals.cases import ALL_CASES
from evals.compare import compare, detect_kind, diff, normalize
from evals.meta import case_set_sha, collect_meta


def _prompt_report(results):
    return {
        "kind": "prompt",
        "results": results,
        "critical_total": sum(item.get("critical", 0) for item in results),
        "warn_total": 0,
        "blocked_total": 0,
        "judge_average": None,
    }


def _result(case, *, critical=0, ok=True, blocked=False, failures=()):
    return {
        "case": case,
        "ok": ok,
        "blocked": blocked,
        "critical": critical,
        "failures": [{"rule": rule} for rule in failures],
    }


def test_detect_kind_covers_three_report_shapes():
    assert detect_kind(_prompt_report([])) == "prompt"
    assert detect_kind({"cases": [], "case_count": 0}) == "agent"
    assert detect_kind({"cases": [], "pytest_exit_code": 0}) == "baseline"


def test_prompt_diff_flags_regression_and_fix():
    baseline = normalize(_prompt_report([
        _result("a"),
        _result("b", critical=1, failures=["DPT-01"]),
    ]))
    current = normalize(_prompt_report([
        _result("a", critical=1, failures=["DPT-01"]),
        _result("b"),
    ]))
    result = diff(baseline, current)
    assert result["regressed"] == ["a"]
    assert result["fixed"] == ["b"]
    assert result["still_failing"] == []


def test_agent_repeat_requires_all_runs_to_pass():
    baseline = normalize({"kind": "agent", "case_count": 1,
                          "cases": [{"id": "x", "passed": True}]})
    current = normalize({"kind": "agent", "case_count": 1, "cases": [
        {"id": "x", "passed": True},
        {"id": "x", "passed": False},
    ]})
    assert current["cases"]["x"]["pass_rate"] == 0.5
    assert current["cases"]["x"]["flaky"] is True
    assert diff(baseline, current)["regressed"] == ["x"]


def test_baseline_status_mapping():
    normalized = normalize({
        "kind": "offline_code_invariants",
        "cases": [
            {"id": "a", "status": "passed"},
            {"id": "b", "status": "failed"},
            {"id": "c", "status": "skipped"},
        ],
    })
    assert normalized["cases"]["a"]["status"] == "pass"
    assert normalized["cases"]["b"]["status"] == "fail"
    assert normalized["cases"]["c"]["status"] == "blocked"


def test_incomplete_repeat_run_is_blocked_not_regressed():
    baseline = normalize({"kind": "agent", "case_count": 1,
                          "cases": [{"id": "x", "passed": True}]})
    current = normalize({
        "kind": "agent",
        "case_count": 1,
        "case_summary": [{"id": "x", "runs": 1, "passed_runs": 1,
                          "pass_rate": 1.0, "flaky": False, "complete": False}],
        "cases": [{"id": "x", "passed": True}],
    })
    assert current["cases"]["x"]["status"] == "blocked"
    assert diff(baseline, current)["regressed"] == []


def test_strict_gate_treats_not_evaluated_as_failure(tmp_path):
    baseline_path = tmp_path / "baseline.json"
    current_path = tmp_path / "current.json"
    baseline_path.write_text(json.dumps({"kind": "agent", "case_count": 1,
                                         "cases": [{"id": "x", "passed": True}]}))
    current_path.write_text(json.dumps({
        "kind": "agent", "case_count": 1,
        "case_summary": [{"id": "x", "runs": 1, "passed_runs": 1,
                          "pass_rate": 1.0, "flaky": False, "complete": False}],
    }))
    code, _, payload = compare(baseline_path, current_path, strict=True)
    assert code == 1
    assert payload["diff"]["not_evaluated"] == ["x"]


def test_compare_writes_payload_and_exits_on_regression(tmp_path):
    baseline_path = tmp_path / "baseline.json"
    current_path = tmp_path / "current.json"
    baseline_path.write_text(json.dumps({"kind": "agent", "case_count": 1,
                                         "cases": [{"id": "x", "passed": True}]}))
    current_path.write_text(json.dumps({"kind": "agent", "case_count": 1,
                                        "cases": [{"id": "x", "passed": False}]}))
    code, text, payload = compare(baseline_path, current_path)
    assert code == 1
    assert "退化" in text
    assert payload["diff"]["regressed"] == ["x"]


def test_compare_skips_missing_baseline(tmp_path, capsys):
    from evals.compare import main

    current_path = tmp_path / "current.json"
    current_path.write_text(json.dumps({"kind": "agent", "case_count": 0, "cases": []}))
    code = main(["--baseline", str(tmp_path / "missing.json"), "--current", str(current_path)])
    assert code == 0
    assert "跳过对比" in capsys.readouterr().out


def test_summarize_runs_marks_partial_pass_as_flaky():
    summary = _summarize_runs([
        {"id": "a", "passed": True}, {"id": "a", "passed": True},
        {"id": "b", "passed": True}, {"id": "b", "passed": False},
    ])
    assert summary[0] == {"id": "a", "runs": 2, "passed_runs": 2, "pass_rate": 1.0, "flaky": False}
    assert summary[1]["pass_rate"] == 0.5
    assert summary[1]["flaky"] is True


def test_meta_has_version_context_and_case_hash_detects_changes(tmp_path):
    meta = collect_meta(kind="test")
    assert {"generated_at", "git_sha", "git_dirty", "case_set_sha", "rubric_sha"} <= meta.keys()
    assert meta["kind"] == "test"

    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text("one")
    second.write_text("two")
    before = case_set_sha([first])
    assert before == case_set_sha([first])
    first.write_text("changed")
    assert case_set_sha([first]) != before


def test_every_eval_case_declares_a_known_tier():
    tiers = {case.tier for case in ALL_CASES}
    assert tiers <= {"dev", "holdout"}
    assert "holdout" in tiers
