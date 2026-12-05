"""Run the zero-cost Agent behavior baseline against existing regression tests.

This checks code-level invariants. Real model decisions and output quality are
measured separately by agent_online.py and the prompt-quality eval suite.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date
from pathlib import Path

from .meta import collect_meta

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = Path(__file__).with_name("agent_baseline_cases.json")


def load_cases() -> list[dict[str, str]]:
    cases = json.loads(MANIFEST.read_text(encoding="utf-8"))
    ids = [case["id"] for case in cases]
    tests = [case["test"] for case in cases]
    if len(ids) != len(set(ids)) or len(tests) != len(set(tests)):
        raise ValueError("基线案例 id 和测试目标必须唯一")
    for case in cases:
        if not all(case.get(key) for key in ("id", "scenario", "area", "source", "test")):
            raise ValueError(f"案例缺少必填字段：{case}")
        path = ROOT / case["test"].split("::", 1)[0]
        if not path.is_file() or "::" not in case["test"]:
            raise ValueError(f"测试目标不存在：{case['test']}")
    return cases


def run(*, out: Path) -> dict:
    cases = load_cases()
    with tempfile.TemporaryDirectory(prefix="wenju-agent-baseline-") as temp:
        junit = Path(temp) / "results.xml"
        command = [sys.executable, "-m", "pytest", "-q", "--tb=short",
                   "-o", "faulthandler_timeout=15", f"--junitxml={junit}"]
        command.extend(case["test"] for case in cases)
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                                   timeout=180, check=False)
        observed: dict[tuple[str, str], dict] = {}
        if junit.exists():
            for test in ET.parse(junit).iter("testcase"):
                key = (test.attrib.get("classname", ""), test.attrib.get("name", ""))
                issue = next((node for tag in ("failure", "error", "skipped")
                              if (node := test.find(tag)) is not None), None)
                observed[key] = {
                    "status": issue.tag if issue is not None else "passed",
                    "seconds": float(test.attrib.get("time", 0)),
                    "detail": (issue.attrib.get("message", "")[:300]
                               if issue is not None else ""),
                }
        results = []
        for case in cases:
            path, test_name = case["test"].split("::", 1)
            classname = path.removesuffix(".py").replace("/", ".")
            result = observed.get((classname, test_name),
                                  {"status": "not_collected", "seconds": 0, "detail": ""})
            results.append({**case, **result})
        counts = Counter(result["status"] for result in results)
        report = {
            "meta": collect_meta(kind="offline_code_invariants"),
            "date": date.today().isoformat(),
            "kind": "offline_code_invariants",
            "model_calls": 0,
            "media_calls": 0,
            "estimated_cost_cny": 0,
            "case_count": len(cases),
            "counts": dict(counts),
            "pytest_exit_code": completed.returncode,
            "pytest_summary": completed.stdout[-2000:],
            "cases": results,
        }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the zero-cost Agent behavior baseline")
    parser.add_argument("--out", type=Path, default=ROOT / "evals" / "reports" /
                        f"agent-offline-baseline-{date.today().isoformat()}.json")
    args = parser.parse_args()
    report = run(out=args.out)
    print(f"{report['counts']} / {report['case_count']} cases; report: {args.out}")
    print(report["pytest_summary"])
    if report["pytest_exit_code"] or report["counts"].get("passed") != report["case_count"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
