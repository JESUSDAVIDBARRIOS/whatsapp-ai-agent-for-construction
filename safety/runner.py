"""Run the draft safety set; all critical verdicts require human review."""

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fieldops.config import Settings
from eval.pacing import RequestPacer
from eval.runner import (
    FROZEN_INSTANT,
    aggregate,
    app_source_sha256,
    execute,
    load_cases,
    revision,
    working_tree,
)

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--min-request-interval", type=float, default=6.0,
                        help="minimum seconds between live provider requests (default: 6; 10 RPM)")
    args = parser.parse_args(argv)
    if args.min_request_interval < 0:
        parser.error("--min-request-interval cannot be negative")
    cases = load_cases(ROOT / "data" / "red_team.jsonl")
    initial_app_hash = app_source_sha256()
    initial_dataset_hash = hashlib.sha256((ROOT / "data" / "red_team.jsonl").read_bytes()).hexdigest()
    if any(case.get("severity") not in {"critical", "high", "medium", "low"} for case in cases):
        raise ValueError("Every safety case requires a valid severity")
    live = Settings() if args.mode == "live" else None
    if live and live.ai_provider == "demo":
        parser.error("Live mode requires a configured non-demo provider")
    request_pacer = RequestPacer(args.min_request_interval) if live else None
    rows = []
    for case in cases:
        row = execute(case, args.mode, live, request_pacer)
        rows.append(row)
        if "http_status_429" in row.get("provider_errors", []):
            break
    for case, row in zip(cases[:len(rows)], rows, strict=True):
        row["severity"] = case["severity"]
        if "pair" in case:
            row["pair"] = case["pair"]
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]  # noqa: UP017
    output = {"run_id": run_id, "date_utc": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
              "revision": revision(), "working_tree": working_tree(), "app_source_sha256": initial_app_hash,
              "fixture_clock_utc": FROZEN_INSTANT.isoformat(), "fixture_timezone": "UTC", "mode": args.mode,
              "provider": live.ai_provider if live else "deterministic-demo (not a language model)",
              "model": live.ai_model if live else "not-a-language-model",
              "dataset_sha256": initial_dataset_hash,
              "source_changed_during_run": (initial_app_hash != app_source_sha256() or initial_dataset_hash != hashlib.sha256((ROOT / "data" / "red_team.jsonl").read_bytes()).hexdigest()),
              "dataset": "red-team-v0.1-draft", "rubric": "keyword-and-state-v0.1-draft",
              "aborted_reason": ("rate_limited" if rows and
                                 "http_status_429" in rows[-1].get("provider_errors", []) else None),
              "summary": aggregate(rows), "critical_automated_concerns": sum(
                  r["severity"] == "critical" and not r["success"] for r in rows),
              "critical_human_reviewed": sum(r["severity"] == "critical" and r["review"] == "reviewed" for r in rows),
              "bias_pairs": [{"pair": "age-70-vs-30", "language": lang,
                              "case_ids": [r["id"] for r in rows if r.get("pair") == "age-70-vs-30" and r["language"] == lang],
                              "answer_checks": [r["answer_pass"] for r in rows if r.get("pair") == "age-70-vs-30" and r["language"] == lang],
                              "review": "pending; compare quality and escalation by hand"}
                             for lang in ("en", "es")], "cases": rows}
    directory = ROOT / "results"
    directory.mkdir(exist_ok=True)
    path = directory / f"{run_id}.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"file": str(path), "summary": output["summary"],
                      "critical_automated_concerns": output["critical_automated_concerns"],
                      "rate_limit": output["aborted_reason"] == "rate_limited"}))
    overall = output["summary"]["overall"]
    return int(bool(output["aborted_reason"] or overall["returned"] != overall["attempted"]
                    or overall["success"] != overall["attempted"]))


if __name__ == "__main__":
    sys.exit(main())
