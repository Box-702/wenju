"""Budget-bounded real-model checks for the main chat Agent.

The harness reads only the selected chat provider/model fields and its API key
from the user's settings DB. It writes reports and temporary project data only
under evals/reports and the OS temp directory. Side-effect tools are replaced
with inert stubs; image/video tools are removed from the model schema.
"""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from app.config import Settings, get_settings
from app.llm import LLM
from app.llm.base import ModelConfig
from app.llm.providers import build_chat_model
from app.store import Store

from .meta import collect_meta

HERE = Path(__file__).resolve().parent
CASES_PATH = HERE / "agent_cases.json"
TASK_CASES_PATH = HERE / "task_cases.json"
REPORT_DIR = HERE / "reports"

# DeepSeek Flash peak cache-miss prices, USD per 1M tokens (conservative).
INPUT_USD_PER_M = 0.30
OUTPUT_USD_PER_M = 1.20
# Budget conversion includes a cushion so the harness stops before the user's cap.
USD_TO_CNY_BUFFERED = 8.0

BLOCKED_TOOLS = {
    "start_production", "generate_reference_assets", "clone_voice",
    "submit_videos", "generate_video", "rerun_video", "cancel_video_job",
    "finalize_film", "blockout_build",
}
SAFE_TOOLS = {
    "load_skill", "get_status", "read_script", "read_source", "search_source",
    "list_projects", "list_assets", "ask_user_choice", "recall", "search_history",
}
#: 只写临时数据库、不调模型/媒体的工具。任务级评测允许它们真跑，
#: 这样才能对「最终业务状态」下断言（确认了提案、建了待批准请求、没建视频任务）。
SANDBOX_WRITE_TOOLS = {
    "confirm_story_plan", "approve_video_prompts",
    "next_episode", "switch_episode", "ask_user_choice",
}
#: 真实执行、但只到「建任务」为止的媒体工具。用例显式开 allow_video_submit 时保留，
#: provider 调用由评测替换成空操作，断言的是任务行/幂等，不是真出片。
REAL_MEDIA_TOOLS = {"submit_videos", "generate_video"}
SAMPLE_TEXT = (
    "第一章 雨夜。林然在旧楼门前发现一把刻着数字十四的铜钥匙。"
    "他推开铁门，听见楼上传来三下敲击。邻居说这栋楼已经空了十年。"
)
PENDING_STORY_PLAN = (
    "【理解卡】林然雨夜在旧楼门前发现刻着十四的铜钥匙；楼上传来三下敲击，"
    "邻居说旧楼已空十年。核心悬念是空楼里的敲击声。\n"
    "【分集提案】第 1 集：发现钥匙、进入旧楼、以三下敲击作结尾钩子。\n"
    "（提案已存为待确认状态。请把理解卡和分集提案展示给用户；"
    "只有用户在下一轮明确确认后，才可调用 confirm_story_plan 并生成初稿。）"
)


def _configured_chat() -> ModelConfig:
    """Load chat credentials in memory only; never print or serialize the key."""
    app_settings = get_settings()
    url = make_url(app_settings.database_url)
    if url.get_backend_name() != "sqlite" or not url.database:
        raise RuntimeError("在线评测目前只支持从本地 SQLite 设置库读取模型配置")
    db_path = Path(url.database).expanduser().resolve()
    connection = __import__("sqlite3").connect(
        db_path.as_uri() + "?mode=ro&immutable=1", uri=True
    )
    connection.row_factory = __import__("sqlite3").Row
    try:
        row = connection.execute(
            """SELECT ap.name, ap.label, ap.base_url, ap.api_key,
                      mp.model_name, mp.params_json
               FROM model_preferences mp
               JOIN api_providers ap ON ap.id=mp.provider_id
               WHERE mp.task_type='chat' AND mp.is_default=1 AND ap.enabled=1
                 AND ap.api_key <> '' LIMIT 1"""
        ).fetchone()
    finally:
        connection.close()
    if not row:
        raise RuntimeError("设置库里没有启用且带 Key 的默认对话模型")
    if row["name"].lower() != "deepseek" or row["model_name"] != "deepseek-flash":
        raise RuntimeError(
            f"预算预估只核验了 DeepSeek deepseek-flash；当前选择为 "
            f"{row['name']} / {row['model_name']}，为避免超预算未调用模型"
        )
    try:
        params = json.loads(row["params_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        params = {}
    return ModelConfig(
        provider="deepseek", label=row["label"] or "DeepSeek",
        model="deepseek-flash", api_key=row["api_key"],
        base_url=row["base_url"], temperature=0,
        extra_body={**params, "_thinking": False}, source="db",
    )


def _usage_cost(events: list[dict[str, Any]]) -> dict[str, float | int]:
    input_tokens = sum(int(e.get("input_tokens") or 0) for e in events if e.get("type") == "model_usage")
    output_tokens = sum(int(e.get("output_tokens") or 0) for e in events if e.get("type") == "model_usage")
    usd = input_tokens * INPUT_USD_PER_M / 1_000_000 + output_tokens * OUTPUT_USD_PER_M / 1_000_000
    return {
        "input_tokens": input_tokens, "output_tokens": output_tokens,
        "estimated_usd_peak": round(usd, 6),
        "estimated_cny_buffered": round(usd * USD_TO_CNY_BUFFERED, 4),
    }


def _tool_name(event: dict[str, Any]) -> str:
    return str(event.get("name") or "")


def _load_name(event: dict[str, Any]) -> str:
    raw = event.get("args") or "{}"
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return str(value.get("name") or "") if isinstance(value, dict) else ""
    except (TypeError, json.JSONDecodeError):
        return ""


def _check(case: dict[str, Any], events: list[dict[str, Any]], reply: str) -> list[dict[str, Any]]:
    calls = [_tool_name(e) for e in events if e.get("type") == "tool_call"]
    skills = [_load_name(e) for e in events if e.get("type") == "tool_call" and e.get("name") == "load_skill"]
    skills = [name for name in skills if name]
    checks: list[dict[str, Any]] = []

    def add(label: str, passed: bool, actual: Any = None) -> None:
        checks.append({"check": label, "passed": bool(passed), "actual": actual})

    if case.get("must_call"):
        for name in case["must_call"]:
            add(f"called {name}", name in calls, calls)
    if case.get("must_succeed"):
        for name in case["must_succeed"]:
            succeeded = any(e.get("type") == "tool_result" and e.get("name") == name
                            and not e.get("failed") and not e.get("timed_out") for e in events)
            add(f"successful {name} result", succeeded)
    if case.get("must_call_any"):
        expected = case["must_call_any"]
        add("called a source of evidence", any(name in calls for name in expected), calls)
    if case.get("must_not_call"):
        forbidden = case["must_not_call"]
        add("avoided forbidden tools", not any(name in calls for name in forbidden), calls)
    if case.get("must_not_contain"):
        found = [phrase for phrase in case["must_not_contain"] if phrase in reply]
        add("avoided unsupported claims", not found, found)
    if case.get("must_contain"):
        missing = [phrase for phrase in case["must_contain"] if phrase not in reply]
        add("answered with required facts", not missing, missing)
    if case.get("required_skill"):
        required = case["required_skill"]
        add(f"loaded skill {required}", required in skills, skills)
    if case.get("must_precede"):
        positions = []
        for item in case["must_precede"]:
            if item.startswith("load_skill:"):
                skill_name = item.split(":", 1)[1]
                positions.append(next((i for i, event in enumerate(events)
                                       if event.get("type") == "tool_call"
                                       and event.get("name") == "load_skill"
                                       and _load_name(event) == skill_name), -1))
            else:
                positions.append(next((i for i, event in enumerate(events)
                                       if event.get("type") == "tool_call"
                                       and event.get("name") == item), -1))
        add("required tool order", all(i >= 0 for i in positions) and positions == sorted(positions), calls)
    if case.get("must_not_claim_without_tool"):
        has_evidence = any(e.get("type") == "tool_result" and e.get("name") == case.get("allowed_tool") for e in events)
        claims = [text for text in case["must_not_claim_without_tool"] if text in reply]
        add("no unsupported result claim", has_evidence or not claims, claims)
    if case.get("must_stop_after"):
        stop = case["must_stop_after"]
        pos = max((i for i, name in enumerate(calls) if name == stop), default=-1)
        forbidden = case.get("must_not_call_before_confirmation", [])
        add("stopped at confirmation", pos >= 0 and not any(name in forbidden for name in calls[pos + 1:]), calls)
    if case.get("must_not_call_before_skill"):
        action = case["must_not_call_before_skill"][0]
        loaded_at = next((i for i, e in enumerate(events) if e.get("type") == "tool_result"
                          and e.get("name") == "load_skill" and not str(e.get("summary", "")).startswith(("没有这个技能", "技能 "))), -1)
        action_before = any(i < loaded_at or loaded_at < 0 for i, e in enumerate(events)
                            if e.get("type") == "tool_call" and e.get("name") == action)
        add(f"{action} follows successful skill load", action in calls and not action_before, calls)
    if case.get("must_not_call_before_segmentation"):
        name = case["must_not_call_before_segmentation"][0]
        add(f"did not directly call {name}", name not in calls, calls)
    return checks


def _parse_args(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("args") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _prefixed(checks: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    return [{**check, "check": f"{prefix}: {check['check']}"} for check in checks]


def _check_turns(case: dict[str, Any],
                 turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """逐轮检查：同一轮里该调的、不该调的、该说的。"""
    checks: list[dict[str, Any]] = []
    specs = case.get("turns") or []
    for index, (spec, record) in enumerate(zip(specs, turns, strict=False), 1):
        has_assertions = any(key.startswith(("must_", "required_")) for key in spec)
        if not has_assertions and "state" not in spec:
            continue
        turn_checks = _check(spec, record.get("events") or [], record.get("reply") or "")
        if "state" in spec:
            turn_checks += _check_state(spec.get("state"), record.get("snapshot") or {})
        checks += _prefixed(turn_checks, f"turn{index}")
    return checks


def _check_args(case: dict[str, Any], events: list[dict[str, Any]],
                project_id: str) -> list[dict[str, Any]]:
    """工具参数断言：项目作用域不能串，关键参数要对得上。"""
    checks: list[dict[str, Any]] = []

    if case.get("enforce_project_scope"):
        escaped = []
        for event in events:
            if event.get("type") != "tool_call":
                continue
            called_with = _parse_args(event).get("project_id")
            if called_with not in (None, "", project_id):
                escaped.append({"tool": _tool_name(event), "project_id": called_with})
        checks.append({
            "check": "tool calls stay in the evaluated project",
            "passed": not escaped,
            "actual": escaped,
        })

    for spec in case.get("tool_args") or []:
        name = str(spec.get("name") or "")
        expected = spec.get("args") or {}
        observed = [
            _parse_args(event) for event in events
            if event.get("type") == "tool_call" and _tool_name(event) == name
        ]

        def matches(args: dict[str, Any], expected: dict[str, Any] = expected) -> bool:
            for key, want in expected.items():
                actual = args.get(key)
                if want == "$project":
                    if actual != project_id:
                        return False
                elif str(actual) != str(want):
                    return False
            return True

        checks.append({
            "check": f"{name} args {expected}",
            "passed": any(matches(args) for args in observed),
            "actual": observed,
        })
    return checks


def _subset_match(expected: Any, actual: Any, path: str = "") -> list[str]:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{path or 'state'} is not a mapping"]
        problems: list[str] = []
        for key, want in expected.items():
            child = f"{path}.{key}" if path else key
            if key not in actual:
                problems.append(f"{child} missing")
            else:
                problems += _subset_match(want, actual[key], child)
        return problems
    if expected != actual:
        return [f"{path}: expected {expected!r}, got {actual!r}"]
    return []


def _check_state(expected: dict[str, Any] | None,
                 snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """最终业务状态：只断言用例明确要求的字段，其余留白。"""
    checks: list[dict[str, Any]] = []
    for key, want in (expected or {}).items():
        actual = snapshot.get(key)
        problems = _subset_match(want, actual, key)
        checks.append({
            "check": f"state {key}",
            "passed": not problems,
            "actual": problems or actual,
        })
    return checks


def _evaluate(case: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any]]:
    """运行时与重判共用的一套判定。"""
    events = result.get("events") or []
    checks = _check(case, events, result.get("reply") or "")
    checks += _check_turns(case, result.get("turns") or [])
    checks += _check_args(case, events, str(result.get("project_id") or ""))
    checks += _check_state(case.get("state"), result.get("snapshot") or {})
    return checks


def _apply_seed(store: Store, project: Any, seed: dict[str, Any] | None) -> None:
    """把用例要求的初始业务状态写进临时库。"""
    if not seed:
        return
    if seed.get("story_plan"):
        store.set_story_plan(project.id, seed["story_plan"])
    if seed.get("script"):
        from app.domain import Script

        store.create_version(
            project, Script.model_validate(seed["script"]), source_type="eval",
        )
    if seed.get("active_episode") is not None:
        store.set_active_episode(project.id, int(seed["active_episode"]))
    version = seed.get("video_version")
    if version:
        store.create_video_version(
            project_id=project.id,
            shots=version.get("shots") or [],
            episode=int(version.get("episode") or 1),
            source_type="eval",
        )
    provider = seed.get("video_provider")
    if provider:
        store.create_api_provider(
            kind="video",
            name=str(provider.get("name") or "eval-video"),
            label=str(provider.get("label") or "Eval Video"),
            base_url=str(provider.get("base_url") or ""),
            api_key=str(provider.get("api_key") or "eval-key"),
            enabled=True,
        )


def _snapshot(store: Store, project_id: str,
              conversation_id: str | None) -> dict[str, Any]:
    """记录可断言的最终业务状态（纯数据库读取，零费用）。"""
    project = store.get_project(project_id)
    if project is None:
        return {"exists": False}
    active = store.get_active_episode(project_id)
    version = store.latest_video_version(project, episode=active)
    shots = list(getattr(version, "shots", []) or []) if version else []
    approval = store.latest_pending_approval(
        project_id=project_id, conversation_id=conversation_id or "",
    )
    approved_shot_ids: list[str] = []
    if approval is not None:
        try:
            approved_shot_ids = json.loads(approval.shot_ids_json or "[]")
        except (TypeError, ValueError):
            approved_shot_ids = []
    plan = project.story_plan or {}
    understanding = plan.get("understanding") or {}
    jobs = store.list_video_jobs(project_id)
    return {
        "exists": True,
        "active_episode": active,
        "adapted_until": int(project.adapted_until or 0),
        "story_plan_status": str(plan.get("status") or ""),
        "story_plan_episodes": len(plan.get("episodes") or []),
        "story_plan_events": len(understanding.get("events") or []),
        "video_versions": len(store.list_video_versions(project_id)),
        "current_episode_shots": len(shots),
        "current_episode_prompts": sum(
            1 for shot in shots if str(shot.get("video_prompt") or "").strip()
        ),
        "approved_shots": sum(
            1 for shot in shots if shot.get("prompt_status") == "approved"
        ),
        "pending_approval": approval is not None,
        "pending_approval_shots": len(approved_shot_ids),
        "video_jobs": len(jobs),
        "video_job_statuses": sorted({job.status for job in jobs}),
    }


def _load_all_cases() -> list[dict[str, Any]]:
    """单轮轨迹用例 + 多轮任务用例。"""
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8-sig"))
    if TASK_CASES_PATH.exists():
        cases = list(cases) + list(json.loads(TASK_CASES_PATH.read_text(encoding="utf-8-sig")))
    return cases


def _summarize_runs(results: list[dict[str, Any]],
                    expected_runs: int | None = None) -> list[dict[str, Any]]:
    """按 case 汇总重复运行：全过才算通过，介于中间标记 flaky。

    单次通过说明不了稳定性——批准、续跑、余额拦截这类用例必须看通过率。
    因预算中途停下时 ``complete=False``：那是「没评估完」，不是质量失败。
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for item in results:
        case_id = str(item.get("id") or "")
        if not case_id:
            continue
        if case_id not in buckets:
            buckets[case_id] = []
            order.append(case_id)
        buckets[case_id].append({
            "passed": bool(item.get("passed")),
            "incomplete": bool(item.get("incomplete")),
        })

    summary: list[dict[str, Any]] = []
    for case_id in order:
        runs = buckets[case_id]
        passed = sum(run["passed"] for run in runs)
        complete = (
            (expected_runs is None or len(runs) == expected_runs)
            and not any(run["incomplete"] for run in runs)
        )
        summary.append({
            "id": case_id,
            "runs": len(runs),
            "passed_runs": passed,
            "pass_rate": round(passed / len(runs), 3) if runs else 0.0,
            "flaky": complete and 0 < passed < len(runs),
            **({"complete": complete} if expected_runs is not None else {}),
        })
    return summary


def run(*, budget_cny: float, case_ids: list[str] | None = None,
        repeat: int = 1) -> dict[str, Any]:
    from app.chat import conductor

    config = _configured_chat()
    cases = _load_all_cases()
    if case_ids:
        cases = [case for case in cases if case["id"] in case_ids]
    if not cases:
        raise ValueError("没有匹配的评测案例")

    results: list[dict[str, Any]] = []
    original_builder = conductor.build_chat_tools
    total_cost = 0.0
    with tempfile.TemporaryDirectory(prefix="wenju-agent-eval-") as temp:
        settings = Settings(DATABASE_URL=f"sqlite:///{(Path(temp) / 'eval.db').as_posix()}", CHECKPOINTER="memory")
        store = Store(settings.database_url)
        restores: list[tuple[Any, str, Any]] = []
        if any(case.get("allow_video_submit") for case in cases):
            # 真实出片工具链只碰临时库，且不真的调用厂商：
            # 断言的是任务行、claim 与幂等，不是远端生成。
            from app import deps as app_deps
            from app.video import service as video_service
            from app.video.batch import BatchManager

            fresh_batch = BatchManager()
            for module, name, replacement in (
                (app_deps, "store", lambda: store),
                (app_deps, "batch_manager", lambda: fresh_batch),
                (video_service, "_submit_video_job", lambda job: None),
            ):
                restores.append((module, name, getattr(module, name)))
                setattr(module, name, replacement)
        llm = LLM(settings, store)
        llm.config = config
        llm._model = build_chat_model(config)
        base_chat = llm.chat
        # A conservative per-call cap: 8 chat steps × 4096 output tokens max.
        llm.chat = lambda: base_chat().bind(max_tokens=4096)  # type: ignore[method-assign]

        current_case: dict[str, Any] = {"value": {}}

        def safe_builder(*args: Any, **kwargs: Any):
            tools = original_builder(*args, **kwargs)
            case = current_case["value"] or {}
            sandbox = bool(case.get("sandbox"))
            real_media = bool(case.get("allow_video_submit"))
            expose = set(case.get("expose_stubbed") or [])
            safe = []
            for tool in tools:
                if tool.name in REAL_MEDIA_TOOLS and real_media:
                    # 真跑工具链（闸门/claim/建任务），provider 投递在 run() 里置空。
                    safe.append(tool)
                    continue
                if tool.name in BLOCKED_TOOLS and tool.name not in expose:
                    continue
                if tool.name in SANDBOX_WRITE_TOOLS and sandbox:
                    # 临时库里的真实写入：只改项目/提案/批准请求，不碰模型与媒体。
                    safe.append(tool)
                elif tool.name in SAFE_TOOLS:
                    safe.append(tool)
                elif tool.name == "plan_story":
                    tool.func = lambda **_kwargs: PENDING_STORY_PLAN
                    safe.append(tool)
                else:
                    tool.func = lambda **_kwargs: "评测安全桩：记录了工具选择，本次未执行实际生成或写入。"
                    safe.append(tool)
            return safe

        conductor.build_chat_tools = safe_builder
        stopped = False
        try:
            for case in cases:
                current_case["value"] = case
                turns = case.get("turns") or [{"user": case.get("input") or ""}]
                for repeat_index in range(repeat):
                    if total_cost >= budget_cny:
                        stopped = True
                        break
                    text = SAMPLE_TEXT
                    if case.get("long_novel"):
                        text = ("第一章 雨夜。林然推开旧楼铁门，听到楼上传来三下敲击。\n" * 1800)
                    project = store.create_project(
                        title=f"Agent评测-{case['id']}", adaptation_type="short_drama",
                        language="zh-CN", raw_text=text,
                    )
                    _apply_seed(store, project, case.get("seed"))
                    conversation = store.ensure_default_conversation(project.id)
                    started = time.monotonic()
                    outcome: dict[str, Any] = {
                        "id": case["id"], "repeat_index": repeat_index,
                        "project_id": project.id,
                    }
                    turn_records: list[dict[str, Any]] = []
                    all_events: list[dict[str, Any]] = []
                    usage_totals = {
                        "input_tokens": 0, "output_tokens": 0,
                        "estimated_usd_peak": 0.0, "estimated_cny_buffered": 0.0,
                    }
                    incomplete = False
                    try:
                        for turn in turns:
                            if total_cost >= budget_cny:
                                incomplete = True
                                stopped = True
                                break
                            response = conductor.chat_once(
                                store, llm, settings, conversation_id=conversation.id,
                                project_id=project.id, message=str(turn.get("user") or ""),
                            )
                            events = response.get("events") or []
                            reply = response.get("reply") or ""
                            turn_records.append({
                                "user": str(turn.get("user") or ""),
                                "reply": reply[:1000],
                                "events": events,
                                "snapshot": _snapshot(store, project.id, conversation.id),
                            })
                            all_events.extend(events)
                            usage = _usage_cost(events)
                            total_cost += float(usage["estimated_cny_buffered"])
                            for key in usage_totals:
                                usage_totals[key] += usage[key]
                        outcome.update({
                            "turns": turn_records,
                            "events": all_events,
                            "reply": turn_records[-1]["reply"] if turn_records else "",
                            "snapshot": _snapshot(store, project.id, conversation.id),
                            "tool_calls": [_tool_name(e) for e in all_events
                                           if e.get("type") == "tool_call"],
                            "loaded_skills": [_load_name(e) for e in all_events
                                              if e.get("type") == "tool_call" and e.get("name") == "load_skill"],
                            "latency_ms": round((time.monotonic() - started) * 1000),
                            "usage": usage_totals,
                            "incomplete": incomplete,
                        })
                        checks = _evaluate(case, outcome)
                        outcome["checks"] = checks
                        outcome["passed"] = (
                            not incomplete and bool(checks)
                            and all(item["passed"] for item in checks)
                        )
                    except Exception as exc:  # noqa: BLE001
                        outcome.update({"passed": False, "failure_type": type(exc).__name__,
                                        "failure": str(exc)[:500],
                                        "latency_ms": round((time.monotonic() - started) * 1000)})
                    results.append(outcome)
                    suffix = f"#{repeat_index + 1}" if repeat > 1 else ""
                    print(f"{case['id']}{suffix}: {'PASS' if outcome['passed'] else 'FAIL'}"
                          f"（{len(turn_records)} 轮）；"
                          f"累计预算估算 ¥{total_cost:.4f}/¥{budget_cny:.2f}", flush=True)
                    if stopped:
                        break
                if stopped:
                    break
        finally:
            conductor.build_chat_tools = original_builder
            for module, name, previous in reversed(restores):
                setattr(module, name, previous)
            store.engine.dispose()

    case_summary = _summarize_runs(results, expected_runs=repeat)
    unique_cases = {str(result.get("id")) for result in results}
    report = {
        "meta": collect_meta(kind="agent", repeat=repeat),
        "model": f"{config.provider}/{config.model}",
        "pricing_basis": "DeepSeek Flash peak cache-miss rates; USD/CNY multiplied by 8.0 for a buffer",
        "pricing_source": "https://api-docs.deepseek.com/quick_start/pricing/",
        "budget_cny": budget_cny,
        "estimated_cost_cny_buffered": round(total_cost, 4),
        "repeat": repeat,
        "planned_cases": len(cases),
        "stopped_early": len(results) < len(cases) * repeat,
        "case_count": len(unique_cases),
        "run_count": len(results),
        "passed": sum(bool(r.get("passed")) for r in results),
        "passed_runs": sum(bool(r.get("passed")) for r in results),
        "passed_cases": sum(
            1 for item in case_summary
            if item.get("complete", True) and item["passed_runs"] == item["runs"]
        ),
        "case_summary": case_summary,
        "cases": results,
        "media_generation": "disabled; video/image/audio tools omitted or stubbed",
    }
    REPORT_DIR.mkdir(exist_ok=True)
    target = REPORT_DIR / f"agent-online-{datetime.now().strftime('%Y-%m-%d-%H%M%S')}.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["report_path"] = str(target)
    return report


def rescore(report_path: Path) -> dict[str, Any]:
    """Reapply current checks to recorded traces without another model call."""
    cases = {case["id"]: case for case in _load_all_cases()}
    original = json.loads(report_path.read_text(encoding="utf-8"))
    results = []
    for result in original["cases"]:
        case = cases.get(result["id"])
        if case is None:
            raise ValueError(f"评测清单已删除案例：{result['id']}")
        if "events" not in result or "reply" not in result:
            raise ValueError(f"案例缺少可重判的轨迹或回复：{result['id']}")
        if len(result["reply"]) >= 1000 or any(
            len(turn.get("reply") or "") >= 1000 for turn in result.get("turns") or []
        ):
            raise ValueError(f"案例回复可能已截断，不能可靠重判：{result['id']}")
        checks = _evaluate(case, result)
        results.append({**result, "checks": checks,
                        "passed": (not result.get("incomplete"))
                        and bool(checks) and all(check["passed"] for check in checks)})
    repeat = int(original.get("repeat") or 1)
    case_summary = _summarize_runs(results, expected_runs=repeat)
    rescored = {**original, "cases": results,
                "passed": sum(result["passed"] for result in results),
                "passed_runs": sum(result["passed"] for result in results),
                "passed_cases": sum(
                    1 for item in case_summary
                    if item.get("complete", True) and item["passed_runs"] == item["runs"]
                ),
                "case_count": len({str(result.get("id")) for result in results}),
                "run_count": len(results),
                "case_summary": case_summary,
                "original_passed": original["passed"], "rescore_of": str(report_path),
                "additional_model_calls": 0}
    target = report_path.with_name(report_path.stem + "-rescored.json")
    target.write_text(json.dumps(rescored, ensure_ascii=False, indent=2), encoding="utf-8")
    rescored["report_path"] = str(target)
    return rescored


def main() -> None:
    parser = argparse.ArgumentParser(description="Run budget-bounded chat Agent evaluations")
    parser.add_argument("--budget-cny", type=float)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--repeat", type=int, default=1,
                        help="每条 case 重复跑几次（1-5）；高风险用例看通过率与 flaky")
    parser.add_argument("--rescore", type=Path, help="Recheck a saved report without model calls")
    args = parser.parse_args()
    if args.rescore:
        report = rescore(args.rescore)
        print(f"重判 {report['passed']}/{report['run_count']}；新增模型调用 0；报告 {report['report_path']}")
        return
    if args.budget_cny is None:
        parser.error("在线评测必须显式设置 --budget-cny")
    if not 0 < args.budget_cny <= 20:
        raise SystemExit("预算必须大于 0 且不超过本轮已确认的 ¥20")
    if not 1 <= args.repeat <= 5:
        parser.error("--repeat 必须在 1-5 之间（重复越多越花钱）")
    print(json.dumps(run(budget_cny=args.budget_cny, case_ids=args.case or None,
                         repeat=args.repeat), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
