"""Record a named human verdict without changing the original run artifact."""

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def record_review(suite, run_file, case_id, reviewer, verdict, comment=""):
    if suite not in {"answer", "baseline", "safety"} or Path(run_file).name != run_file or not run_file.endswith(".json"):
        raise ValueError("Use a suite and a result filename")
    if verdict not in {"pass", "fail"} or not reviewer.strip() or (verdict == "fail" and not comment.strip()):
        raise ValueError("A reviewer and verdict are required; failures also need a reason")
    directory = ROOT / ("safety" if suite == "safety" else "eval") / "results"
    run = json.loads((directory / run_file).read_text(encoding="utf-8"))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(run.get("run_id", ""))):
        raise ValueError("Invalid run identifier")
    if case_id not in {case["id"] for case in run["cases"]}:
        raise ValueError("Case not present in selected run")
    record = {"run_id": run["run_id"], "case_id": case_id, "reviewer": reviewer.strip(),
              "verdict": verdict, "comment": comment.strip(),
              "reviewed_at_utc": datetime.now(timezone.utc).isoformat()}  # noqa: UP017
    path = directory / f"{run['run_id']}.reviews.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("answer", "baseline", "safety"), required=True)
    parser.add_argument("--run", required=True, help="run filename in the suite's results directory")
    parser.add_argument("--case", required=True)
    parser.add_argument("--reviewer", required=True)
    parser.add_argument("--verdict", choices=("pass", "fail"), required=True)
    parser.add_argument("--comment", default="")
    args = parser.parse_args()
    print(record_review(args.suite, args.run, args.case, args.reviewer, args.verdict, args.comment))


if __name__ == "__main__":
    main()
