#!/usr/bin/env python
"""对比两份评测报告，回答「这次改动修了什么、又退化了什么」。

支持三种报告（按结构自动识别）：

- ``prompt``：``evals.run`` 的提示词质量报告（``results`` + ``critical_total``）；
- ``agent``：``evals.agent_online`` 的对话 Agent 轨迹报告（``cases``）；
- ``baseline``：``evals.agent_baseline`` 的零费用执行闸门报告（``pytest_exit_code``）。

用法：

    python -m evals.compare --baseline evals/baselines/agent-offline.json \
                             --current evals/reports/agent-offline-baseline-ci.json

    # 本地在线层：新报告对比固定基线
    python -m evals.compare --baseline evals/baselines/agent-online.json \
                             --current evals/reports/agent-online-xxxx.json

退出码：``0`` 无退化（或基线不存在，跳过）；``1`` 有退化；``2`` 报告读不了或类型不一致。

判据只有一条：**上一版通过、这一版没通过 = 退化**。用例删除、仍失败默认只报告，
``--strict`` 时连同「未评估（blocked）」一起阻断——门禁场景建议开，防止「悄悄删用例
让通过率变好看」或「测试全跳过却亮绿灯」。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

PASS = "pass"
FAIL = "fail"
BLOCKED = "blocked"


def detect_kind(report: dict[str, Any]) -> str:
    """按结构识别报告类型，不依赖调用方声明。"""
    if report.get("kind") == "offline_code_invariants" or "pytest_exit_code" in report:
        return "baseline"
    if "results" in report and "critical_total" in report:
        return "prompt"
    if ("cases" in report or "case_summary" in report) and (
        "case_count" in report or "budget_cny" in report
    ):
        return "agent"
    raise ValueError("无法识别的报告格式（需要 prompt / agent / baseline 三种之一）")


def _from_prompt(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cases: dict[str, dict[str, Any]] = {}
    for item in report.get("results") or []:
        case_id = str(item.get("case") or item.get("id") or "")
        if not case_id:
            continue
        if item.get("blocked"):
            status = BLOCKED
        elif not item.get("ok", True) or int(item.get("critical") or 0) > 0:
            status = FAIL
        else:
            status = PASS
        rules = sorted({
            str(failure.get("rule"))
            for failure in item.get("failures") or []
            if failure.get("rule")
        })
        cases[case_id] = {"status": status, "rules": rules}
    return cases


def _from_agent(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """对话 Agent 报告；同一 case 重复跑时按全部通过才算通过。

    预算中途停下导致某个 case 没跑满 repeat 时，标成 blocked：
    那是「没评估完」，不能算成质量退化。
    """
    summary = {
        str(item.get("id")): item
        for item in report.get("case_summary") or []
        if item.get("id")
    }
    if summary:
        cases: dict[str, dict[str, Any]] = {}
        for case_id, item in summary.items():
            complete = bool(item.get("complete", True))
            status = BLOCKED if not complete else (PASS if item.get("pass_rate") == 1 else FAIL)
            cases[case_id] = {
                "status": status,
                "rules": [],
                "runs": item.get("runs"),
                "passed_runs": item.get("passed_runs"),
                "pass_rate": item.get("pass_rate"),
                "flaky": bool(item.get("flaky")),
            }
        return cases

    buckets: dict[str, list[bool]] = defaultdict(list)
    for item in report.get("cases") or []:
        case_id = str(item.get("id") or "")
        if case_id:
            buckets[case_id].append(bool(item.get("passed")))

    cases = {}
    for case_id, runs in buckets.items():
        passed = sum(runs)
        total = len(runs)
        cases[case_id] = {
            "status": PASS if passed == total else FAIL,
            "rules": [],
            "runs": total,
            "passed_runs": passed,
            "pass_rate": round(passed / total, 3) if total else 0.0,
            "flaky": 0 < passed < total,
        }
    return cases


def _from_baseline(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cases: dict[str, dict[str, Any]] = {}
    for item in report.get("cases") or []:
        case_id = str(item.get("id") or "")
        if not case_id:
            continue
        raw = str(item.get("status") or "")
        status = PASS if raw == "passed" else (BLOCKED if raw == "skipped" else FAIL)
        cases[case_id] = {"status": status, "rules": [], "detail": item.get("detail") or ""}
    return cases


def _metrics(report: dict[str, Any], kind: str) -> dict[str, Any]:
    if kind == "prompt":
        return {
            "cases": report.get("cases"),
            "critical_total": report.get("critical_total"),
            "warn_total": report.get("warn_total"),
            "blocked_total": report.get("blocked_total"),
            "judge_average": report.get("judge_average"),
        }
    if kind == "agent":
        return {
            "case_count": report.get("case_count"),
            "run_count": report.get("run_count", report.get("case_count")),
            "passed_runs": report.get("passed_runs", report.get("passed")),
            "estimated_cost_cny_buffered": report.get("estimated_cost_cny_buffered"),
        }
    return {
        "case_count": report.get("case_count"),
        "counts": report.get("counts"),
        "pytest_exit_code": report.get("pytest_exit_code"),
    }


def normalize(report: dict[str, Any]) -> dict[str, Any]:
    kind = detect_kind(report)
    if kind == "prompt":
        cases = _from_prompt(report)
    elif kind == "agent":
        cases = _from_agent(report)
    else:
        cases = _from_baseline(report)
    return {"kind": kind, "cases": cases, "metrics": _metrics(report, kind)}


def diff(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    before, after = baseline["cases"], current["cases"]
    common = before.keys() & after.keys()
    return {
        "fixed": sorted(k for k in common if before[k]["status"] != PASS and after[k]["status"] == PASS),
        # blocked 是「没评估完」，不算退化；只有明确失败才进 regressed。
        "regressed": sorted(k for k in common if before[k]["status"] == PASS and after[k]["status"] == FAIL),
        "still_failing": sorted(
            k for k in common
            if before[k]["status"] == FAIL and after[k]["status"] == FAIL
        ),
        "not_evaluated": sorted(
            k for k in common
            if after[k]["status"] == BLOCKED
        ),
        "new": sorted(after.keys() - before.keys()),
        "missing": sorted(before.keys() - after.keys()),
    }


def _render(report_path: Path, baseline_path: Path, baseline: dict[str, Any],
            current: dict[str, Any], result: dict[str, Any],
            warning: str = "") -> str:
    lines = [
        "=" * 68,
        "评测报告对比",
        "=" * 68,
        f"基线：{baseline_path}（{baseline['kind']}）",
        f"当前：{report_path}（{current['kind']}）",
    ]
    if warning:
        lines.append(f"⚠️ {warning}")
    lines += [
        "",
        f"修复 {len(result['fixed'])} ｜ 退化 {len(result['regressed'])} ｜ "
        f"新增 {len(result['new'])} ｜ 缺失 {len(result['missing'])} ｜ "
        f"仍失败 {len(result['still_failing'])} ｜ 未评估 {len(result['not_evaluated'])}",
    ]
    for title, key in (
        ("退化（上一版通过、这一版没通过）", "regressed"),
        ("修复（上一版失败、这一版通过）", "fixed"),
        ("仍失败", "still_failing"),
        ("未评估（基础设施或预算挡住）", "not_evaluated"),
        ("新增用例", "new"),
        ("基线有、当前缺失", "missing"),
    ):
        ids = result[key]
        if not ids:
            continue
        lines.append(f"\n{title}：")
        for case_id in ids:
            item = current["cases"].get(case_id) or baseline["cases"].get(case_id) or {}
            extra = ""
            if item.get("rules"):
                extra = f"  规则 {', '.join(item['rules'])}"
            elif item.get("pass_rate") is not None:
                extra = f"  通过率 {item['pass_rate']:.0%}（{item.get('passed_runs')}/{item.get('runs')}）"
            lines.append(f"  - {case_id}{extra}")

    before, after = baseline["metrics"], current["metrics"]
    lines.append("\n指标：")
    for key in after:
        old, new = before.get(key), after.get(key)
        if old == new:
            lines.append(f"  {key}: {new}")
        else:
            lines.append(f"  {key}: {old} → {new}")
    return "\n".join(lines)


def compare(baseline_path: Path, current_path: Path, *,
            strict: bool = False) -> tuple[int, str, dict[str, Any]]:
    baseline_raw = json.loads(baseline_path.read_text(encoding="utf-8-sig"))
    current_raw = json.loads(current_path.read_text(encoding="utf-8-sig"))
    baseline = normalize(baseline_raw)
    current = normalize(current_raw)
    if baseline["kind"] != current["kind"]:
        raise ValueError(f"报告类型不一致：基线 {baseline['kind']} vs 当前 {current['kind']}")

    result = diff(baseline, current)

    # 用例指纹不一致时逐条对比只作参考：同名 case 可能已经不是同一批输入。
    baseline_meta = baseline_raw.get("meta") or {}
    current_meta = current_raw.get("meta") or {}
    old_sha, new_sha = baseline_meta.get("case_set_sha"), current_meta.get("case_set_sha")
    warning = ""
    if old_sha and new_sha and old_sha != new_sha:
        warning = f"用例集指纹不一致（{old_sha} → {new_sha}），逐条对比仅供参考"

    text = _render(current_path, baseline_path, baseline, current, result, warning)

    failed = bool(result["regressed"])
    if strict:
        # 门禁场景：缺失、仍失败、未评估（blocked）都不能算通过。
        failed = failed or bool(
            result["missing"] or result["still_failing"] or result["not_evaluated"]
        )

    payload = {
        "baseline": str(baseline_path),
        "current": str(current_path),
        "kind": baseline["kind"],
        "baseline_meta": baseline_raw.get("meta") or {},
        "current_meta": current_raw.get("meta") or {},
        "warning": warning,
        "diff": result,
        "baseline_metrics": baseline["metrics"],
        "current_metrics": current["metrics"],
        "failed": failed,
    }
    return (1 if failed else 0), text, payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对比两份评测报告")
    parser.add_argument("--baseline", type=Path, required=True, help="固定基线报告 JSON")
    parser.add_argument("--current", type=Path, required=True, help="本次运行报告 JSON")
    parser.add_argument("--strict", action="store_true",
                        help="缺失用例与仍失败也视为阻断（门禁场景建议开）")
    parser.add_argument("--json-out", type=Path, default=None, help="把对比结果另存为 JSON")
    args = parser.parse_args(argv)

    if not args.baseline.exists():
        print(f"基线不存在，跳过对比（不阻断）：{args.baseline}")
        return 0
    if not args.current.exists():
        print(f"当前报告不存在：{args.current}", file=sys.stderr)
        return 2

    try:
        code, text, payload = compare(args.baseline, args.current, strict=args.strict)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"对比失败：{exc}", file=sys.stderr)
        return 2

    print(text)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n对比结果已写入 {args.json_out}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
