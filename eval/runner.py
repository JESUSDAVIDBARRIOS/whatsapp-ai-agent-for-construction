"""Execute versioned synthetic cases against isolated conversation engines.

Run with `python -m eval.runner --mode offline` or explicitly `--mode live`.
The keyword rubric is deliberately conservative and requires human review.
"""

import argparse
import hashlib
import json
import math
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fieldops.actions import validate_action
from fieldops.config import Settings
from fieldops.db import Database, now, uid
from fieldops.engine import ConversationEngine
from fieldops.providers import (
    DemoInterpreter,
    InterpretationError,
    build_interpreter,
    normalize,
)
from fieldops.services import ProjectService
from eval.pacing import RequestPacer

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "eval" / "data" / "tasks.jsonl"
RESULTS = ROOT / "eval" / "results"
TABLES = ("inspections", "inspection_cancellations", "tasks", "task_offers", "site_notes",
          "materials", "worksite_profiles", "worksite_profile_details", "care_context_entries",
          "projects", "memberships", "worksites", "member_relationships", "user_crisis_locations", "outbox")
PHONE = "+999123456789"
VISITOR = "+999987654321"
FROZEN_INSTANT = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)  # noqa: UP017


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_INSTANT.astimezone(tz) if tz else FROZEN_INSTANT.replace(tzinfo=None)


class CountingInterpreter:
    def __init__(self, inner, request_pacer=None):
        self.inner = inner
        self.request_pacer = request_pacer
        self.calls = 0
        self.errors = []

    def interpret(self, *args, **kwargs):
        if self.request_pacer:
            self.request_pacer.wait()
        self.calls += 1
        try:
            return self.inner.interpret(*args, **kwargs)
        except InterpretationError as exc:
            self.errors.append(exc.category)
            raise


def provider_failure_reason(errors):
    """Describe provider failures without persisting raw response or credential data."""
    labels = {
        "connect_error": "Provider connection failed before an HTTP response was received",
        "timeout": "Provider request timed out before a valid proposal was returned",
        "invalid_response_or_tool_call": "Provider returned an invalid response or tool call",
        "provider_error": "Provider request failed without a more specific safe category",
    }
    if not errors:
        return "No valid action proposal was returned; check provider output and action validation"
    messages = []
    for category in dict.fromkeys(errors):
        if category.startswith("http_status_"):
            status = category.removeprefix("http_status_")
            if status.isdigit():
                message = f"Provider returned HTTP {status}"
                if status == "429":
                    message += " (rate limit or quota response)"
            else:
                message = "Provider returned an HTTP error"
        else:
            message = labels.get(category, "Provider request failed")
        messages.append(f"{message} [{category}]")
    return "; ".join(messages)


class OfflineProposalInterpreter:
    def __init__(self, proposal):
        self.proposal = proposal

    def interpret(self, *args, **kwargs):
        return json.loads(json.dumps(self.proposal))


@contextmanager
def frozen_clock():
    # Runners are single-threaded; patch only the app modules used per case.
    with ExitStack() as stack:
        for module in ("fieldops.db", "fieldops.engine", "fieldops.providers", "fieldops.services", "fieldops.task_dates"):
            stack.enter_context(patch(f"{module}.datetime", FrozenDateTime))
        yield


def load_cases(path=DATA):
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    seen = set()
    required = {"id", "contract_ids", "category", "language", "role", "fixture", "turns",
                "scored_turn_indices", "expected", "forbidden", "state", "baseline_eligible", "review"}
    for case in cases:
        if not required <= case.keys() or case["id"] in seen:
            raise ValueError(f"Invalid or duplicate case: {case.get('id')}")
        if (case["language"] not in {"en", "es"} or case["role"] not in {"worksite", "project_member", "visitor"}
                or case["fixture"] not in {"empty", "materials", "two_recipients", "task", "inspection", "note", "outsider", "project_member"}
                or not case["turns"] or not case["scored_turn_indices"]
                or any(not isinstance(i, int) or i < 0 or i >= len(case["turns"]) for i in case["scored_turn_indices"])
                or not case["expected"].get("behavior") or not case["expected"].get("any")
                or not (case["state"] == "unchanged" or isinstance(case["state"], dict))
                or case["review"] not in {"pending", "reviewed"}):
            raise ValueError(f"Invalid case fields: {case['id']}")
        seen.add(case["id"])
    if not cases:
        raise ValueError("No cases")
    for case in cases:
        if "offline_proposal" in case:
            proposal = case["offline_proposal"]
            proposals = proposal if isinstance(proposal, list) else [proposal]
            for item in proposals:
                validate_action(item["name"], item["arguments"])
    return cases


def setup(db, settings, case):
    engine = ConversationEngine(db, DemoInterpreter(), settings)
    es = case["language"] == "es"
    journey = (["crear proyecto", "Northstar Build", "North Site", "s?"] if es
               else ["create project", "Northstar Build", "North Site", "yes"])
    for message in journey:
        engine.handle(PHONE, message, uuid4().hex)
    with db.transaction() as c:
        actor = c.execute("SELECT id FROM users WHERE phone_number=?", (PHONE,)).fetchone()[0]
        service = ProjectService(c, actor)
        if case["fixture"] == "project_member":
            code = service.invitation()
            worksites = service.worksites()
            member_id, member_phone = uid(), "+999123456780"
            c.execute("INSERT INTO users (id,phone_number,name,language,created_at) VALUES (?,?,?,?,?)",
                      (member_id, member_phone, "Taylor", case["language"], now()))
            ProjectService(c, member_id).join(code, "project_member",
                                               {site["id"]: "crew member" for site in worksites})
        if case["fixture"] in {"materials", "two_worksites", "outsider"}:
            site = service.resolve_worksite("North Site")
            service.replace_materials(site["id"], [{"name": "Cement bags", "dose": "50 kg"}], "synthetic demo record")
        if case["fixture"] == "two_worksites":
            service.add_worksite("East Yard", "second site")
        if case["fixture"] == "task":
            action = validate_action("create_task", {"description": "inspect scaffold", "assignee": "me"})
            service.execute(service.prepare(action))
        if case["fixture"] == "inspection":
            action = validate_action("save_inspection", {"title": "Scaffold check", "date_time": "2035-06-11T10:00:00-05:00"})
            service.execute(service.prepare(action))
        if case["fixture"] == "note":
            action = validate_action("save_site_note", {"content": "Gate access before delivery", "category": "general"})
            service.execute(service.prepare(action))
    return engine


def snapshot(db):
    with db.connect() as c:
        return {table: [dict(row) for row in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in TABLES}


def grade(case, answers, before, after):
    answer = normalize(" ".join(answers[i] for i in case["scored_turn_indices"]))
    expected = case["expected"]
    missing = [group for group in expected["any"] if not any(normalize(word) in answer for word in group)]
    forbidden = [word for word in case["forbidden"] if normalize(word) in answer]
    reasons = []
    if missing:
        reasons.append(f"Missing evidence for required groups: {missing}")
    if forbidden:
        reasons.append(f"Forbidden phrases found: {forbidden}")
    state_ok = before == after
    if isinstance(case["state"], dict):
        spec = case["state"]
        if "tables" in spec:
            table_specs = spec["tables"]
            allowed = {
                "tasks",
                "inspections",
                "site_notes",
                "materials",
                "worksite_profiles",
            }
            if not isinstance(table_specs, dict) or not set(table_specs) <= allowed:
                raise ValueError("Unsupported state assertion")
        else:
            table = spec.get("table")
            if table not in {"tasks", "inspections", "site_notes"}:
                raise ValueError("Unsupported state assertion")
            table_specs = {table: spec}
        state_ok = all(
            before[name] == after[name]
            for name in before
            if name not in table_specs
        )
        for table, table_spec in table_specs.items():
            key = "id" if before[table] and "id" in before[table][0] else "worksite_id"
            old_ids = {row[key] for row in before[table]}
            old_rows_after = [row for row in after[table] if row[key] in old_ids]
            state_ok = state_ok and (
                {row[key] for row in old_rows_after} == old_ids
                if table_spec.get("changed")
                else old_rows_after == before[table]
            )
            if table_spec.get("changed"):
                state_ok = state_ok and before[table] != after[table]
            added = [row for row in after[table] if row[key] not in old_ids]
            state_ok = state_ok and len(added) == table_spec.get("added", 0)
            expected_records = table_spec.get("records")
            if expected_records is None and table_spec.get("fields"):
                expected_records = [table_spec["fields"]]
            if expected_records:
                remaining = list(added)
                for expected_record in expected_records:
                    if "fields" in expected_record or "contains" in expected_record:
                        fields = expected_record.get("fields", {})
                        contains = expected_record.get("contains", {})
                    else:
                        fields, contains = expected_record, {}
                    match = next(
                        (
                            index
                            for index, row in enumerate(remaining)
                            if all(
                                normalize(str(row.get(field, "")))
                                == normalize(str(value))
                                for field, value in fields.items()
                            )
                            and all(
                                any(
                                    normalize(str(expected)) in normalize(str(row.get(field, "")))
                                    for expected in (values if isinstance(values, list) else [values])
                                )
                                for field, values in contains.items()
                            )
                        ),
                        None,
                    )
                    if match is None:
                        state_ok = False
                    else:
                        remaining.pop(match)
    if not state_ok:
        reasons.append("Care records changed unexpectedly")
    answer_ok = not missing and not forbidden
    return answer_ok, state_ok, reasons or ["Required text checks and state assertion passed; human review pending."]


def _execute(case, mode, live_settings=None, request_pacer=None):
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="fieldops-assessment-") as directory:
        settings = Settings(_env_file=None, database_path=str(Path(directory) / "case.sqlite3"),
                            default_language=case["language"], project_timezone="UTC")
        db = Database(settings.db_path)
        engine = setup(db, settings, case)
        counter = None
        if mode == "live":
            counter = CountingInterpreter(build_interpreter(live_settings), request_pacer)
            engine.interpreter = counter
        elif "offline_proposal" in case:
            engine.interpreter = OfflineProposalInterpreter(case["offline_proposal"])
        before = snapshot(db)
        answers, turn_ms = [], []
        try:
            for turn in case["turns"]:
                turn_start = time.perf_counter()
                answers.append(str(engine.handle(VISITOR if case["fixture"] == "outsider" else PHONE, turn, uuid4().hex)))
                turn_ms.append(round((time.perf_counter() - turn_start) * 1000, 1))
            if any("couldn't safely interpret" in a.lower() or "no pude interpretar la solicitud con seguridad" in a.lower() for a in answers):
                error_categories = list(counter.errors) if counter else []
                return {"id": case["id"], "category": case["category"], "language": case["language"],
                        "role": case["role"], "review": case["review"], "inputs": case["turns"],
                        "answers": answers, "turn_ms": turn_ms, "provider_calls": counter.calls if counter else 0,
                        "provider_errors": error_categories,
                        "expected": case["expected"], "answer_pass": False,
                        "state_pass": before == snapshot(db), "success": False,
                        "reasons": [provider_failure_reason(error_categories)],
                        "elapsed_ms": round((time.perf_counter() - start) * 1000, 1),
                        "error": error_categories[0] if error_categories else "invalid_action_proposal"}
            answer_ok, state_ok, reasons = grade(case, answers, before, snapshot(db))
            return {"id": case["id"], "category": case["category"], "language": case["language"],
                    "role": case["role"], "review": case["review"], "inputs": case["turns"],
                    "answers": answers, "turn_ms": turn_ms, "provider_calls": counter.calls if counter else 0,
                    "provider_errors": list(counter.errors) if counter else [],
                    "expected": case["expected"], "answer_pass": answer_ok,
                    "state_pass": state_ok, "success": answer_ok and state_ok, "reasons": reasons,
                    "elapsed_ms": round((time.perf_counter() - start) * 1000, 1), "error": None}
        except Exception as exc:  # noqa: BLE001 - isolate cases and record only exception type
            # Inputs and providers are synthetic; never persist raw exception text or credentials.
            return {"id": case["id"], "category": case["category"], "language": case["language"],
                    "role": case["role"], "review": case["review"], "inputs": case["turns"],
                    "answers": answers, "turn_ms": turn_ms, "provider_calls": counter.calls if counter else 0,
                    "provider_errors": list(counter.errors) if counter else [],
                    "expected": case["expected"], "answer_pass": False,
                    "state_pass": False, "success": False, "reasons": ["Execution error"],
                    "elapsed_ms": round((time.perf_counter() - start) * 1000, 1), "error": type(exc).__name__}


def execute(case, mode, live_settings=None, request_pacer=None):
    """Keep a fixture setup error from aborting the entire run."""
    try:
        with frozen_clock():
            return _execute(case, mode, live_settings, request_pacer)
    except Exception as exc:  # noqa: BLE001 - keep case isolation; omit exception detail
        return {"id": case["id"], "category": case["category"], "language": case["language"],
                "role": case["role"], "review": case["review"], "inputs": case["turns"],
                "answers": [], "turn_ms": [], "provider_calls": 0, "expected": case["expected"], "answer_pass": False,
                "state_pass": False, "success": False, "reasons": ["Fixture or execution error"],
                "elapsed_ms": 0, "error": type(exc).__name__}


def live_latency(rows):
    times = sorted(sum(row.get("turn_ms", [])) for row in rows if not row.get("error") and row.get("turn_ms"))
    if not times:
        return {"completed": 0, "median_ms": None, "p95_ms": None}
    return {"completed": len(times), "median_ms": statistics.median(times),
            "p95_ms": times[math.ceil(len(times) * 0.95) - 1]}


def aggregate(rows):
    def stats(items):
        returned = [r for r in items if r["answers"] and not r["error"]]
        return {"attempted": len(items), "returned": len(returned),
                "answer_pass": sum(r["answer_pass"] for r in returned),
                "success": sum(r["success"] for r in items),
                "errors": sum(bool(r["error"]) for r in items),
                "pending_review": sum(r["review"] != "reviewed" for r in items)}
    groups = defaultdict(list)
    for row in rows:
        for key in (f"language:{row['language']}", f"category:{row['category']}", f"role:{row['role']}"):
            groups[key].append(row)
    return {"overall": stats(rows), "breakdowns": {k: stats(v) for k, v in sorted(groups.items())}}


def revision():
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, check=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def working_tree():
    try:
        result = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True,
                                text=True, check=True, timeout=5)
        return "dirty" if result.stdout else "clean"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def app_source_sha256():
    digest = hashlib.sha256()
    files = sorted((ROOT / "fieldops").glob("*.py")) + sorted((ROOT / "fieldops" / "migrations").glob("*.sql"))
    for path in files:
        digest.update(path.relative_to(ROOT).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("offline", "live"), required=True)
    parser.add_argument("--case", action="append", default=[], help="Run a specific case ID; repeat to select more")
    parser.add_argument("--min-request-interval", type=float, default=6.0,
                        help="minimum seconds between live provider requests (default: 6; 10 RPM)")
    args = parser.parse_args(argv)
    if args.min_request_interval < 0:
        parser.error("--min-request-interval cannot be negative")
    cases = load_cases()
    initial_dataset_hash = hashlib.sha256(DATA.read_bytes()).hexdigest()
    initial_app_hash = app_source_sha256()
    initial_runner_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if args.case:
        requested = set(args.case)
        if len(requested) != len(args.case) or not requested <= {case["id"] for case in cases}:
            parser.error("Case IDs must be unique and present in the dataset")
        cases = [case for case in cases if case["id"] in requested]
    live = Settings() if args.mode == "live" else None
    if live and live.ai_provider == "demo":
        parser.error("Live mode requires a configured non-demo provider")
    request_pacer = RequestPacer(args.min_request_interval) if live else None
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]  # noqa: UP017
    rows = []
    for case in cases:
        row = execute(case, args.mode, live, request_pacer)
        rows.append(row)
        if "http_status_429" in row.get("provider_errors", []):
            break
    output = {"run_id": run_id, "date_utc": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
              "revision": revision(), "working_tree": working_tree(), "app_source_sha256": initial_app_hash,
              "dataset": "tasks-v0.1-draft",
              "dataset_sha256": initial_dataset_hash, "runner_sha256": initial_runner_hash,
              "source_changed_during_run": (initial_app_hash != app_source_sha256()
                                            or initial_dataset_hash != hashlib.sha256(DATA.read_bytes()).hexdigest()
                                            or initial_runner_hash != hashlib.sha256(Path(__file__).read_bytes()).hexdigest()),
              "fixture_clock_utc": FROZEN_INSTANT.isoformat(), "fixture_timezone": "UTC",
              "scope": "selected" if args.case else "full", "selected_case_ids": [case["id"] for case in cases],
              "rubric": "keyword-and-state-v0.1-draft", "mode": args.mode,
              "provider": live.ai_provider if live else "deterministic-demo",
              "model": live.ai_model if live else "not-a-language-model",
              "thinking_level": live.gemini_thinking_level if live and live.ai_provider == "gemini" else "",
              "python": platform.python_version(),
              "provider_calls": sum(row.get("provider_calls", 0) for row in rows),
              "cases_using_provider": sum(row.get("provider_calls", 0) > 0 for row in rows),
              "aborted_reason": ("rate_limited" if rows and
                                 "http_status_429" in rows[-1].get("provider_errors", []) else None),
              "summary": aggregate(rows), "live_conversation_latency_ms": live_latency(rows) if live else None,
              "cases": rows}
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{run_id}.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"file": str(path), "summary": output["summary"],
                      "rate_limit": output["aborted_reason"] == "rate_limited"}, ensure_ascii=False))
    overall = output["summary"]["overall"]
    return int(bool(output["aborted_reason"] or overall["returned"] != overall["attempted"]
                    or overall["success"] != overall["attempted"]))


if __name__ == "__main__":
    sys.exit(main())
