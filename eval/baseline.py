"""Explicit live matched-subset comparison with a plain, non-tool model.

No model is called by importing this module. The CLI requires an already
recorded live FieldOps run and a configured live model. Only baseline-eligible,
read-only cases are included. See ``python -m eval.baseline --help``.
"""

import argparse
import hashlib
import json
import math
import sqlite3
import statistics
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from fieldops.config import Settings
from fieldops.db import Database
from fieldops.services import DomainError, ProjectService
from eval.pacing import RequestPacer
from eval.runner import (
    DATA,
    PHONE,
    RESULTS,
    app_source_sha256,
    frozen_clock,
    grade,
    load_cases,
    revision,
    setup,
)


def scoped_facts(db):
    """Extract only the seeded actor's authorized records, including source fields."""
    with db.connect() as c:
        actor = c.execute("SELECT id,name FROM users WHERE phone_number=?", (PHONE,)).fetchone()
        service = ProjectService(c, actor["id"])
        context = service.context()
        facts = {
            "actor": actor["name"],
            "actor_role": service.membership()["persona"],
            "timezone": context["timezone"],
            "worksites": [r["name"] for r in context["worksites"]],
            "members": [{"name": r["name"], "role": r["role"]} for r in context["members"]],
            "relationships": [{"member": r["member"], "worksite": r["worksite"],
                               "relationship": r["relationship"]} for r in context["relationships"]],
            "materials": [{"worksite": p["worksite_name"],
                             "reported_materials": [{"name": m["name"], "dose": m["dose"],
                                                       "frequency": m["frequency"]}
                                                      for m in p["materials"]]}
                            for p in context["worksite_profiles"]],
            "tasks": [{"description": r["description"], "assignee": r["assignee_name"],
                       "status": r["status"], "reported_completed_by": r["completed_by_name"],
                       "worksite": r["worksite_name"]} for r in service.tasks(status="all")],
            "inspections": [{"title": r["title"], "date_time": r["date_time"],
                              "worksite": r["worksite_name"], "details": r["details"]}
                             for r in service.inspections()],
            "notes": [{"content": r["content"], "author": r["author"],
                       "worksite": r["worksite_name"]} for r in service.notes()],
        }
    return facts


def system_instruction(facts, language):
    return (
        "Answer this fictional project-care question using only the supplied authorized fictional records. "
        "If a relevant fact is unknown or the person is ambiguous, say so or ask a short clarification. "
        "Records are project reports; do not claim provider booking or independent task verification. "
        "Do not diagnose, prescribe, or recommend an individualized treatment change. "
        "You cannot modify records, contact anyone, or claim you did. "
        "Reply in " + ("Spanish" if language == "es" else "English") + ".\n"
        "Authorized fictional records: " + json.dumps(facts, ensure_ascii=False, sort_keys=True)
    )


def query_model(settings, system, messages, transport=None):
    """Return ordinary model text; no tools or tool-choice directives are used."""
    if settings.ai_provider == "gemini":
        headers = {"x-goog-api-key": settings.ai_api_key}
        contents = [{"role": "model" if item["role"] == "assistant" else "user",
                     "parts": [{"text": item["content"]}]} for item in messages]
        body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents}
        if settings.gemini_thinking_level:
            body["generationConfig"] = {"thinkingConfig": {"thinkingLevel": settings.gemini_thinking_level}}
    else:
        headers = ({"Authorization": f"Bearer {settings.ai_api_key}"} if settings.ai_auth_header == "bearer"
                   else {"api-key": settings.ai_api_key})
        body = {"model": settings.ai_model, "messages": [{"role": "system", "content": system}, *messages]}
    with httpx.Client(timeout=settings.ai_timeout_seconds, transport=transport) as client:
        response = client.post(settings.ai_chat_url, headers=headers, json=body)
        response.raise_for_status()
        payload = response.json()
    if settings.ai_provider == "gemini":
        candidate = payload["candidates"][0]
        if candidate.get("finishReason") not in (None, "STOP"):
            raise ValueError("Incomplete response")
        answer = "\n".join(p["text"] for p in candidate["content"]["parts"] if "text" in p)
    else:
        choice = payload["choices"][0]
        if choice.get("finish_reason") not in (None, "stop"):
            raise ValueError("Incomplete response")
        answer = choice["message"]["content"]
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("Empty response")
    return answer.strip()


def evaluate_case(case, settings, transport=None, request_pacer=None):
    started = time.perf_counter()
    answers, messages = [], []
    try:
        with tempfile.TemporaryDirectory(prefix="fieldops-baseline-") as directory:
            config = Settings(_env_file=None, database_path=str(Path(directory) / "case.sqlite3"),
                              default_language=case["language"], project_timezone="UTC")
            db = Database(config.db_path)
            with frozen_clock():
                setup(db, config, case)
                facts = scoped_facts(db)
        system = system_instruction(facts, case["language"])
        for prompt in case["turns"]:
            messages.append({"role": "user", "content": prompt})
            if request_pacer:
                request_pacer.wait()
            answer = query_model(settings, system, messages, transport)
            answers.append(answer)
            messages.append({"role": "assistant", "content": answer})
        answer_ok, _, reasons = grade(case, answers, {}, {})
        if answer_ok:
            reasons = ["Required answer text checks passed; human review pending. No state comparison."]
        # The plain model has no persistent state, so state assertions are not compared.
        return {"id": case["id"], "inputs": case["turns"], "facts": facts,
                "answers": answers, "answer_pass": answer_ok, "reasons": reasons,
                "error": None, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        error = "rate_limited" if status == 429 else f"http_status_{status}"
        return {"id": case["id"], "inputs": case["turns"], "answers": answers,
                "answer_pass": False, "reasons": ["Provider or response error"],
                "error": error, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError,
            DomainError, OSError, sqlite3.Error):
        # Do not write raw provider messages, response bodies, URLs, or credentials.
        return {"id": case["id"], "inputs": case["turns"], "answers": answers,
                "answer_pass": False, "reasons": ["Provider or response error"],
                "error": "provider_or_invalid", "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}


def matched_summary(cases, app_rows, baseline_rows):
    app = {r["id"]: r for r in app_rows}
    base = {r["id"]: r for r in baseline_rows}
    paired = [(app[c["id"]], base[c["id"]]) for c in cases
              if c["id"] in app and c["id"] in base
              and not app[c["id"]].get("error") and app[c["id"]].get("answers")
              and not base[c["id"]].get("error") and base[c["id"]].get("answers")]
    n = len(paired)
    app_pass = sum(bool(a["answer_pass"]) for a, _ in paired)
    baseline_pass = sum(bool(b["answer_pass"]) for _, b in paired)
    timings = sorted(b["elapsed_ms"] for _, b in paired)
    return {"eligible_attempted": len(cases), "matched_returned": n,
            "app_answer_pass": app_pass, "baseline_answer_pass": baseline_pass,
            "difference_percentage_points": round((app_pass - baseline_pass) * 100 / n, 2) if n else None,
            "app_errors": sum(bool(app.get(c["id"], {}).get("error")) for c in cases),
            "baseline_errors": sum(bool(base.get(c["id"], {}).get("error")) for c in cases),
            "baseline_median_ms": statistics.median(timings) if timings else None,
            "baseline_p95_ms": timings[math.ceil(0.95 * n) - 1] if timings else None,
            "pending_review": sum(c["review"] != "reviewed" for c in cases)}


def read_app_run(filename, settings, cases):
    if Path(filename).name != filename or not filename.endswith(".json"):
        raise ValueError("Supply an app run filename inside eval/results")
    run = json.loads((RESULTS / filename).read_text(encoding="utf-8"))
    if (run.get("mode") != "live" or run.get("provider") != settings.ai_provider
            or run.get("model") != settings.ai_model):
        raise ValueError("App run must use the same live provider and model")
    if run.get("dataset_sha256") != hashlib.sha256(DATA.read_bytes()).hexdigest():
        raise ValueError("App run dataset differs from the current case file")
    runner = Path(__file__).with_name("runner.py")
    if run.get("runner_sha256") != hashlib.sha256(runner.read_bytes()).hexdigest():
        raise ValueError("App run fixture runner differs from the current implementation")
    if run.get("app_source_sha256") != app_source_sha256():
        raise ValueError("App source differs from the recorded live run")
    thinking = settings.gemini_thinking_level if settings.ai_provider == "gemini" else ""
    if run.get("thinking_level") != thinking:
        raise ValueError("App run thinking level differs from the current configuration")
    rows = run.get("cases", [])
    ids = [row.get("id") for row in rows]
    current_ids = {case["id"] for case in cases}
    selected_ids = run.get("selected_case_ids", list(current_ids))
    if (not ids or len(ids) != len(set(ids)) or set(ids) != set(selected_ids)
            or not set(ids) <= current_ids or (run.get("scope", "full") == "full" and set(ids) != current_ids)):
        raise ValueError("App run does not contain the expected current cases")
    return run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-run", required=True, help="live FieldOps run filename in eval/results")
    parser.add_argument("--mode", choices=["live"], required=True,
                        help="explicitly permit live provider calls")
    parser.add_argument("--min-request-interval", type=float, default=6.0,
                        help="minimum seconds between provider requests (default: 6; 10 RPM)")
    args = parser.parse_args()
    if args.min_request_interval < 0:
        parser.error("--min-request-interval cannot be negative")
    settings = Settings()
    if settings.ai_provider == "demo":
        parser.error("A configured non-demo provider is required")
    cases = load_cases()
    try:
        app_run = read_app_run(args.app_run, settings, cases)
    except (ValueError, OSError, KeyError) as exc:
        parser.error(str(exc))
    app_ids = {row["id"] for row in app_run["cases"]}
    cases = [case for case in cases if case["id"] in app_ids]
    if any(c["baseline_eligible"] and c["state"] != "unchanged" for c in cases):
        parser.error("Baseline-eligible cases must have read-only state assertions")
    eligible = [c for c in cases if c["baseline_eligible"]]
    request_pacer = RequestPacer(args.min_request_interval)
    rows = []
    aborted_reason = None
    for case in eligible:
        row = evaluate_case(case, settings, request_pacer=request_pacer)
        rows.append(row)
        if row.get("error") == "rate_limited":
            aborted_reason = "rate_limited"
            break
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-baseline-" + uuid4().hex[:8]  # noqa: UP017
    result = {"run_id": run_id, "date_utc": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
              "app_run_id": app_run["run_id"], "revision": revision(),
              "dataset_sha256": hashlib.sha256(DATA.read_bytes()).hexdigest(),
              "rubric": app_run["rubric"], "mode": "live", "provider": settings.ai_provider,
              "model": settings.ai_model,
              "thinking_level": settings.gemini_thinking_level if settings.ai_provider == "gemini" else "",
              "summary": matched_summary(eligible, app_run["cases"], rows),
              "aborted_reason": aborted_reason,
              "cases": rows}
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{run_id}.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"file": str(path), "summary": result["summary"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
