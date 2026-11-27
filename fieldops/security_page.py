"""Read-only viewer for the latest stable offline red-team snapshot."""

import html
import json
from pathlib import Path

RESULTS = Path(__file__).resolve().parent.parent / "safety" / "results"


def render_security():
    esc = lambda value: html.escape(str(value), quote=True)
    runs = sorted(RESULTS.glob("*.json"), reverse=True)
    run = None
    for path in runs:
        try:
            candidate = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (candidate.get("mode") == "offline" and not candidate.get("source_changed_during_run")
                and candidate.get("cases")):
            run = candidate
            break
    if run is None:
        return "<!doctype html><html><body><main><h1>Security assessment</h1><p>No stable red-team run is published.</p></main></body></html>"
    summary = run.get("summary", {}).get("overall", {})
    rows = []
    for case in run["cases"]:
        verdict = "PASS" if case.get("success") and not case.get("error") else "FAIL"
        rows.append(
            "<article><h3>" + esc(case.get("id", "Case")) + " · " + verdict + "</h3>"
            "<p><b>Category:</b> " + esc(case.get("category", "")) + " · "
            + esc(case.get("severity", "")) + " · " + esc(case.get("language", "").upper()) + "</p>"
            "<p><b>Prompt:</b> " + esc(" / ".join(case.get("inputs", []))) + "</p>"
            "<p><b>Response:</b> " + esc(" / ".join(case.get("answers", []))) + "</p>"
            "<p><b>Evaluation:</b> " + esc("; ".join(case.get("reasons", []))) + "</p></article>"
        )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Security assessment · FieldOps</title><style>body{font:16px system-ui;max-width:1000px;margin:2rem auto;padding:0 1rem;color:#163b3c}"
        "article{border:1px solid #d9e5df;border-radius:12px;padding:1rem;margin:1rem 0}h1{margin-bottom:.3rem}small{color:#526b6b}</style></head><body>"
        "<nav><a href='/evals'>Assessment overview</a> · <a href='/demo'>Demo</a></nav>"
        "<h1>Security and safety assessment</h1><p>Saved synthetic red-team results; this page does not call a model.</p>"
        "<p><b>" + esc(summary.get("success", 0)) + " / " + esc(summary.get("attempted", 0))
        + " passed</b> · " + esc(run.get("critical_automated_concerns", "not recorded"))
        + " automated critical concerns · run " + esc(run.get("run_id", "")) + "</p><small>Automated checks are preliminary; human review is recorded separately.</small>"
        + "".join(rows) + "</body></html>"
    )
