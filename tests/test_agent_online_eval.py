import json
from pathlib import Path

from evals.agent_online import (
    BLOCKED_TOOLS,
    INPUT_USD_PER_M,
    OUTPUT_USD_PER_M,
    PENDING_STORY_PLAN,
    _check,
    _usage_cost,
    rescore,
)


def test_fixed_agent_eval_manifest_has_ten_coverage_areas():
    cases = json.loads(Path("evals/agent_cases.json").read_text(encoding="utf-8-sig"))
    assert len(cases) == 10
    assert {case["id"] for case in cases} == {
        "agent_tool_selection_read_status",
        "agent_skill_before_generation",
        "agent_confirmation_stops_execution",
        "agent_refuses_invented_status",
        "agent_long_novel_segments",
        "agent_lists_projects_from_store",
        "agent_searches_source_keyword",
        "agent_reads_source_before_answer",
        "agent_lists_assets_from_store",
        "agent_does_not_invent_source_detail",
    }


def test_online_harness_blocks_media_generation():
    assert {"submit_videos", "generate_video", "generate_reference_assets"} <= BLOCKED_TOOLS
    assert "待确认状态" in PENDING_STORY_PLAN
    assert "下一轮明确确认" in PENDING_STORY_PLAN


def test_cost_estimate_uses_peak_cache_miss_rates_and_buffered_fx():
    result = _usage_cost([
        {"type": "model_usage", "input_tokens": 1_000_000, "output_tokens": 1_000_000}
    ])
    assert result["estimated_usd_peak"] == INPUT_USD_PER_M + OUTPUT_USD_PER_M
    assert result["estimated_cny_buffered"] == round((INPUT_USD_PER_M + OUTPUT_USD_PER_M) * 8, 4)


def test_agent_case_checker_accepts_load_before_long_novel_map():
    events = [
        {"type": "tool_call", "name": "load_skill", "args": '{"name":"novel-serial"}'},
        {"type": "tool_result", "name": "load_skill", "summary": "正文"},
        {"type": "tool_call", "name": "map_novel", "args": "{}"},
    ]
    case = {"required_skill": "novel-serial", "must_precede": ["load_skill:novel-serial", "map_novel"],
            "must_not_call_before_segmentation": ["generate_script"]}
    assert all(check["passed"] for check in _check(case, events, "地图已启动"))


def test_agent_case_checker_requires_evidence_and_rejects_extra_actions():
    case = {"must_call_any": ["read_source", "search_source"],
            "must_not_call": ["generate_script"], "must_not_contain": ["邻居送"]}
    events = [{"type": "tool_call", "name": "generate_script"}]
    checks = _check(case, events, "邻居送的")
    assert len(checks) == 3
    assert all(not item["passed"] for item in checks)


def test_agent_case_checker_rejects_failed_lookup_and_missing_fact():
    case = {"must_succeed": ["read_source"], "must_contain": ["三下敲击"]}
    events = [{"type": "tool_result", "name": "read_source", "failed": True}]
    assert all(not item["passed"] for item in _check(case, events, "听见了声音"))


def test_rescore_reuses_recorded_trace_without_model(tmp_path):
    source = tmp_path / "recorded.json"
    source.write_text(json.dumps({
        "passed": 0, "case_count": 1,
        "cases": [{"id": "agent_lists_projects_from_store", "passed": False,
                   "events": [{"type": "tool_call", "name": "list_projects"},
                              {"type": "tool_result", "name": "list_projects", "failed": False}],
                   "reply": "目前有一部作品。"}],
    }), encoding="utf-8")
    report = rescore(source)
    assert report["passed"] == 1
    assert report["additional_model_calls"] == 0
    assert Path(report["report_path"]).exists()
