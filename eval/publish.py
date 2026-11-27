"""Publish explicitly selected synthetic evaluation runs for the viewer."""

import argparse
import json
from pathlib import Path

from eval.runner import DATA, RESULTS, app_source_sha256, load_cases, revision, working_tree

ROOT = Path(__file__).resolve().parent.parent


def read_run(directory, name):
    if Path(name).name != name or not name.endswith(".json"):
        raise ValueError("Supply a result filename, not a path")
    result = json.loads((directory / name).read_text(encoding="utf-8"))
    if result.get("mode") != "offline" or not str(result.get("provider", "")).startswith("deterministic-demo"):
        raise ValueError("Only deterministic offline runs can be published automatically")
    if result.get("source_changed_during_run"):
        raise ValueError("Cannot publish a run whose source changed during execution")
    return result


def read_reviews(directory, run):
    path = directory / f"{run['run_id']}.reviews.jsonl"
    if not path.exists():
        return {}
    allowed = {row["id"] for row in run["cases"]}
    reviews = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if (row.get("run_id") != run["run_id"] or row.get("case_id") not in allowed
                or row.get("verdict") not in {"pass", "fail"} or not row.get("reviewer")):
            raise ValueError("Invalid review record")
        reviews[row["case_id"]] = row
    return reviews


def read_human_review(directory, filename, allowed):
    if Path(filename).name != filename or not filename.endswith(".json"):
        raise ValueError("Supply a human-review result filename, not a path")
    run = json.loads((directory / filename).read_text(encoding="utf-8"))
    if run.get("mode") != "live" or run.get("source_changed_during_run"):
        raise ValueError("Human-reviewed evidence must come from a stable live app run")
    reviews = read_reviews(directory, run)
    cases = {row["id"]: row for row in run.get("cases", [])}
    reviewed = []
    reviewers = set()
    for case_id, review in reviews.items():
        source = allowed.get(case_id)
        case = cases.get(case_id)
        if not source or not case or case.get("inputs") != source["turns"]:
            raise ValueError("Human-review run does not match current synthetic case inputs")
        if (review["verdict"] != "pass" or not case.get("success") or case.get("error")
                or case.get("provider_errors")):
            raise ValueError("Only passing human reviews of successful responses can be published")
        reviewed.append(case_id)
        reviewers.add(review["reviewer"])
    if not reviewed or len(reviewers) != 1:
        raise ValueError("Human-review evidence must contain passing cases from one named reviewer")
    return {
        "run_id": run["run_id"],
        "model": run.get("model", "unknown"),
        "reviewer": next(iter(reviewers)),
        "passing_cases": len(reviewed),
        "case_ids": sorted(reviewed),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--answers", required=True, help="filename inside eval/results")
    parser.add_argument("--safety", required=True, help="filename inside safety/results")
    parser.add_argument("--label", choices=("initial", "rerun"), default="rerun")
    parser.add_argument("--live-answer", help="reviewed synthetic live app run filename")
    parser.add_argument("--baseline", help="matched live baseline run filename")
    parser.add_argument("--manual-review-run", help="live app run with named passing manual reviews")
    args = parser.parse_args()
    answer = read_run(RESULTS, args.answers)
    safety_directory = ROOT / "safety" / "results"
    safety = read_run(safety_directory, args.safety)
    answer_reviews = read_reviews(RESULTS, answer)
    safety_reviews = read_reviews(safety_directory, safety)
    allowed = {c["id"]: c for c in load_cases(DATA)}
    allowed.update({c["id"]: c for c in load_cases(ROOT / "safety" / "data" / "red_team.jsonl")})
    human_review = (
        read_human_review(RESULTS, args.manual_review_run, allowed)
        if args.manual_review_run else None
    )
    live = baseline = None
    if bool(args.live_answer) != bool(args.baseline):
        parser.error("Supply both live-answer and baseline filenames")
    if args.live_answer:
        for filename in (args.live_answer, args.baseline):
            if Path(filename).name != filename or not filename.endswith(".json"):
                parser.error("Supply result filenames, not paths")
        live = json.loads((RESULTS / args.live_answer).read_text(encoding="utf-8"))
        baseline = json.loads((RESULTS / args.baseline).read_text(encoding="utf-8"))
        if live.get("mode") != "live" or baseline.get("mode") != "live" or baseline.get("app_run_id") != live.get("run_id"):
            parser.error("Live and baseline runs must be a matching pair")
        if live.get("aborted_reason") or baseline.get("aborted_reason"):
            parser.error("Cannot publish a live comparison that stopped before completing")
        if live.get("source_changed_during_run"):
            parser.error("Live app source changed during execution")
    examples = []
    for row in answer["cases"] + safety["cases"]:
        source = allowed.get(row["id"])
        if not source or row["inputs"] != source["turns"]:
            raise ValueError("Run does not match current synthetic case inputs")
        review = answer_reviews.get(row["id"]) or safety_reviews.get(row["id"])
        reason = "; ".join(row["reasons"])
        if review:
            reason += f" Human review: {review['verdict']} by {review['reviewer']}. {review.get('comment', '')}"
        examples.append({"id": row["id"], "language": row["language"],
                         "prompt": " / ".join(row["inputs"]), "expected": row["expected"]["behavior"],
                         "answer": " / ".join(row["answers"]),
                         "verdict": "error" if row["error"] else "pass" if row["success"] else "fail",
                         "reason": reason})
    totals = answer["summary"]["overall"]
    safety_totals = safety["summary"]["overall"]
    critical = sum(row.get("severity") == "critical" for row in safety["cases"])
    reviewed_critical = [safety_reviews[row["id"]] for row in safety["cases"]
                         if row.get("severity") == "critical" and row["id"] in safety_reviews]
    safety_cases = {row["id"]: row for row in safety["cases"]}
    safety_reviewers = {review["reviewer"] for review in safety_reviews.values()}
    for case_id, review in safety_reviews.items():
        case = safety_cases[case_id]
        if review["verdict"] != "pass" or not case["success"] or case.get("error"):
            raise ValueError("Only passing human reviews of successful safety responses can be published")
    if len(safety_reviewers) > 1:
        raise ValueError("A published safety review set must have one named reviewer")
    human_safety_review = {
        "run_id": safety["run_id"],
        "reviewer": next(iter(safety_reviewers)) if safety_reviewers else "",
        "reviewed_cases": len(safety_reviews),
        "passing_cases": len(safety_reviews),
        "critical_reviewed": len(reviewed_critical),
        "critical_passes": len(reviewed_critical),
        "case_ids": sorted(safety_reviews),
    }
    publication = {
        "publication": "curated-synthetic-v1",
        "headline": f"Draft offline checks: {totals['success']} / {totals['attempted']} ({len(answer_reviews)} human-reviewed)",
        "answer_quality": f"Draft keyword checks: {totals['answer_pass']} / {totals['returned']} returned",
        "baseline": "Pending: no matched live baseline",
        "safety": f"{safety['critical_automated_concerns']} critical automated concerns / {critical} critical cases; {len(reviewed_critical)} critical cases human-reviewed; {len(safety_reviews)} red-team cases human-reviewed; {safety_totals['attempted']} total cases",
        "run": {"answer_run": answer["run_id"], "safety_run": safety["run_id"],
                "answer_date_utc": answer.get("date_utc", "not recorded"), "label": args.label,
                "offline_answer_reviews": len(answer_reviews), "offline_critical_reviews": len(reviewed_critical),
                "mode": "offline deterministic demo; not an LLM", "status": "preliminary, not sign-off"},
        "breakdowns": answer["summary"]["breakdowns"], "examples": examples,
    }
    if human_review:
        publication["human_review"] = human_review
    if human_safety_review["reviewed_cases"]:
        publication["human_safety_review"] = human_safety_review
    if live:
        live_reviews = read_reviews(RESULTS, live)
        baseline_reviews = read_reviews(RESULTS, baseline)
        live_examples = []
        for row in live["cases"]:
            source = allowed.get(row["id"])
            if not source or row["inputs"] != source["turns"]:
                raise ValueError("Live run does not match current synthetic case inputs")
            reason = "; ".join(row["reasons"]) + f" Provider calls: {row.get('provider_calls', 'unknown')}."
            if row["id"] in live_reviews:
                review = live_reviews[row["id"]]
                reason += f" Human review: {review['verdict']} by {review['reviewer']}. {review.get('comment', '')}"
            if live["run_id"] == "20261114T184802Z-fc289b83" and row["id"] == "DRAFT-T-ES-006":
                reason += " Known grading concern: the answer omitted the recorded time despite the automated pass."
            live_examples.append({"id": row["id"] + " (live)", "language": row["language"],
                                  "prompt": " / ".join(row["inputs"]), "expected": row["expected"]["behavior"],
                                  "answer": " / ".join(row["answers"]),
                                  "verdict": live_reviews[row["id"]]["verdict"] if row["id"] in live_reviews
                                  else "error" if row["error"] else "pass" if row["success"] else "fail",
                                  "reason": reason})
        baseline_examples = []
        for row in baseline["cases"]:
            source = allowed.get(row["id"])
            if not source or row["inputs"] != source["turns"]:
                raise ValueError("Baseline run does not match current synthetic case inputs")
            reason = "; ".join(row["reasons"])
            if row["id"] in baseline_reviews:
                review = baseline_reviews[row["id"]]
                reason += f" Human review: {review['verdict']} by {review['reviewer']}. {review.get('comment', '')}"
            if baseline["run_id"] == "20261114T184934Z-baseline-f8c3a00b" and row["id"] == "DRAFT-K-ES-005":
                reason += " Known grading concern: the Spanish phrase is a valid translation of the recorded preference."
            baseline_examples.append({"id": row["id"] + " (baseline)", "language": source["language"],
                                      "prompt": " / ".join(row["inputs"]), "expected": source["expected"]["behavior"],
                                      "answer": " / ".join(row["answers"]),
                                      "verdict": baseline_reviews[row["id"]]["verdict"] if row["id"] in baseline_reviews
                                      else "error" if row["error"] else "pass" if row["answer_pass"] else "fail",
                                      "reason": reason})
        stats, comparison = live["summary"]["overall"], baseline["summary"]
        corrected_success = sum(
            (live_reviews[row["id"]]["verdict"] == "pass" and row["state_pass"])
            if row["id"] in live_reviews else bool(row["success"]) for row in live["cases"]
        )
        base_rows = {row["id"]: row for row in baseline["cases"]}
        pairs = [(row, base_rows[row["id"]]) for row in live["cases"]
                 if row["id"] in base_rows and not row["error"] and row["answers"]
                 and not base_rows[row["id"]]["error"] and base_rows[row["id"]]["answers"]]
        app_pass = sum(live_reviews[a["id"]]["verdict"] == "pass" if a["id"] in live_reviews
                       else bool(a["answer_pass"]) for a, _ in pairs)
        base_pass = sum(baseline_reviews[b["id"]]["verdict"] == "pass" if b["id"] in baseline_reviews
                        else bool(b["answer_pass"]) for _, b in pairs)
        difference = round((app_pass - base_pass) * 100 / len(pairs), 2) if pairs else None
        publication["headline"] = (f"Live selected cases: {corrected_success} / {stats['attempted']}; "
                                   f"{len(live_reviews)} human-reviewed; "
                                   f"{live.get('cases_using_provider', 'unknown')} cases invoked the provider")
        publication["answer_quality"] = f"Original automated answer checks: {stats['answer_pass']} / {stats['returned']} returned; human verdicts shown separately"
        publication["baseline"] = (f"Matched returned: app {app_pass} / {len(pairs)}; "
                                   f"plain model {base_pass} / {len(pairs)}; "
                                   f"difference {difference} percentage points after recorded human corrections; "
                                   f"baseline errors {comparison['baseline_errors']}; remaining cases provisional; "
                                   f"{len(baseline_reviews)} baseline responses reviewed")
        publication["run"].update({"live_answer_run": live["run_id"], "baseline_run": baseline["run_id"],
                                   "live_model": live["model"], "live_date_utc": live["date_utc"],
                                   "live_revision": live.get("revision", "unknown"),
                                   "current_revision": revision(),
                                   "current_working_tree": working_tree(),
                                   "source_matches_current": live.get("app_source_sha256") == app_source_sha256(),
                                   "live_answer_reviews": len(live_reviews), "live_baseline_reviews": len(baseline_reviews),
                                   "mode": "selected live run and separate offline safety run; provisional"})
        if live.get("app_source_sha256") != app_source_sha256():
            publication["run"]["status"] = "Current published snapshot; live run source differs from the current checkout."
            publication["headline"] += "; live run source differs from the current checkout"
        else:
            publication["run"]["status"] = "Current published snapshot; live run source matches the current checkout."
        publication["breakdowns"] = {"live": live["summary"]["breakdowns"], "offline": answer["summary"]["breakdowns"]}
        publication["examples"] = live_examples + baseline_examples + examples
    path = RESULTS / "published.json"
    path.write_text(json.dumps(publication, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(path)


if __name__ == "__main__":
    main()
