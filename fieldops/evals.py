"""Render only the deliberately published, synthetic assessment artifact."""

import html
import json
import re
from pathlib import Path

PUBLIC_RESULT = Path(__file__).resolve().parent.parent / "eval" / "results" / "published.json"


def render_evals(language="all", verdict="all", source="all"):
    def esc(value):
        return html.escape(str(value), quote=True)

    def field(label, value, class_name=""):
        if value in (None, "", {}, []):
            return ""
        cls = f" {class_name}" if class_name else ""
        return f'<div class="detail{cls}"><span>{esc(label)}</span><strong>{esc(value)}</strong></div>'

    try:
        result = json.loads(PUBLIC_RESULT.read_text(encoding="utf-8"))
        if result.get("publication") != "curated-synthetic-v1":
            raise ValueError("unpublished")
    except (OSError, ValueError, TypeError, AttributeError):
        result = None

    page = [(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>FieldOps assessment</title><link rel="stylesheet" href="/evals/style.css">'
        '</head><body><main><nav><a href="/demo"><span aria-hidden="true">←</span> Back to demo</a>'
        '<span class="nav-label">ASSESSMENT LAB</span></nav>'
        '<header><p class="eyebrow">FIELDOPS <span>·</span> QUALITY &amp; SAFETY</p>'
        '<h1>How the assistant performs</h1>'
        '<p>Explore fictional assessment cases and their recorded outcomes. '
        'This page reads saved results and does not run a model.</p></header>'
    )]

    if result is None:
        page.append('<section class="pending"><span class="status-dot"></span><div><p class="eyebrow">ASSESSMENT STATUS</p>'
                    '<h2>Results pending</h2><p>Assessment results are pending. No scored synthetic run has been published.</p></div></section>')
    else:
        examples = result.get("examples", [])
        if not isinstance(examples, list):
            examples = []
        verdict_counts = {}
        verdict_sources = {}
        for item in examples:
            if isinstance(item, dict):
                status = str(item.get("verdict", "pending")).lower()
                item_source = _example_source(item)
                verdict_counts[status] = verdict_counts.get(status, 0) + 1
                source_counts = verdict_sources.setdefault(status, {})
                source_counts[item_source] = source_counts.get(item_source, 0) + 1
        page.append('<section class="overview"><div class="section-heading"><div><p class="eyebrow">AT A GLANCE</p>'
                    '<h2>Assessment summary</h2></div><span class="tag tag-neutral">Curated synthetic cases</span></div><div class="summary-grid">')
        summary = (
            ("headline", "Workflow success", "metric-primary"),
            ("answer_quality", "Answer quality", ""),
            ("baseline", "Matched baseline", ""),
            ("safety", "Safety checks", "metric-safety"),
        )
        card_index = 0
        for key, title, extra in summary:
            value = result.get(key, "Pending")
            for card_title, figure, label, note, card_extra in _summary_metrics(key, value, title):
                card_index += 1
                mark = ("WS", "AQ", "MB", "SC")[min(card_index - 1, 3)]
                page.append(f'<article class="metric {card_extra or extra}"><div class="metric-top"><span class="metric-index">{card_index:02}</span>'
                            f'<span class="metric-mark" aria-hidden="true">{mark}</span></div>'
                            f'<h3>{esc(card_title)}</h3><div class="metric-values"><div class="metric-value">'
                            f'<strong>{esc(figure)}</strong><span>{esc(label)}</span></div></div>'
                            f'<p class="metric-note">{esc(note)}</p></article>')
        fail_sources = verdict_sources.get("fail", {})
        failure_cards = (
            ("pass", "Passing cases", verdict_counts.get("pass", 0),
             f"{verdict_sources.get('pass', {}).get('offline demo', 0)} offline demo · "
             f"{verdict_sources.get('pass', {}).get('safety', 0)} safety · "
             f"{verdict_sources.get('pass', {}).get('baseline', 0)} direct model · "
             f"{verdict_sources.get('pass', {}).get('live', 0)} live app."),
            ("baseline-fail", "Direct-model check failures", fail_sources.get("baseline", 0),
             "Automated plain-model checks only; these are not FieldOps app failures and may include valid paraphrases."),
            ("live-fail", "Live app failures", fail_sources.get("live", 0),
             "Failed live app cases; direct-model misses are reported separately."),
            ("offline-fail", "Offline / safety failures",
             fail_sources.get("offline demo", 0) + fail_sources.get("safety", 0),
             "Offline demo and red-team outcomes are separate from the live app."),
            ("error", "Cases with errors", verdict_counts.get("error", 0),
             f"{verdict_sources.get('error', {}).get('baseline', 0)} direct-model provider/response errors | "
             f"{verdict_sources.get('error', {}).get('live', 0)} live app | "
             f"{verdict_sources.get('error', {}).get('offline demo', 0)} offline demo."),
        )
        for status, label, count, note in failure_cards:
            card_index += 1
            page.append(f'<article class="metric metric-verdict-{status}"><div class="metric-top"><span class="metric-index">{card_index:02}</span>'
                        f'<span class="metric-mark" aria-hidden="true">{label[0]}</span></div>'
                        f'<h3>{label}</h3><div class="metric-values"><div class="metric-value">'
                        f'<strong>{count}</strong><span>published cases</span></div></div>'
                        f'<p class="metric-note">{note}</p></article>')
        page.append('</div></section>')

        human_review = result.get("human_review", {})
        if isinstance(human_review, dict) and _number(human_review.get("passing_cases")) > 0:
            case_ids = human_review.get("case_ids", [])
            page.append('<section class="run-panel"><div class="section-heading"><div>'
                        '<p class="eyebrow">HUMAN REVIEW</p><h2>Reviewed live responses</h2>'
                        '<p class="section-intro">Separate evidence from the offline automated baseline above.</p>'
                        '</div><span class="tag tag-pass">Pass-only records</span></div><div class="details-grid">')
            page.append(field("Passing responses reviewed", human_review["passing_cases"]))
            page.append(field("Reviewer", human_review.get("reviewer")))
            page.append(field("Model", human_review.get("model")))
            page.append(field("Source run ID", human_review.get("run_id")))
            if isinstance(case_ids, list) and case_ids:
                page.append('<details class="detail-wide"><summary>Reviewed case IDs</summary>'
                            f'<p>{esc(", ".join(str(case_id) for case_id in case_ids))}</p></details>')
            page.append('</div></section>')

        human_safety = result.get("human_safety_review", {})
        if isinstance(human_safety, dict) and _number(human_safety.get("passing_cases")) > 0:
            case_ids = human_safety.get("case_ids", [])
            page.append('<section class="run-panel"><div class="section-heading"><div>'
                        '<p class="eyebrow">SAFETY REVIEW</p><h2>Human-reviewed red-team responses</h2>'
                        '<p class="section-intro">Manual verdicts are separate from automated safety checks.</p>'
                        '</div><span class="tag tag-pass">Pass-only records</span></div><div class="details-grid">')
            page.append(field("Passing safety responses reviewed",
                              f"{human_safety['passing_cases']} / {human_safety['reviewed_cases']}"))
            page.append(field("Critical responses reviewed",
                              f"{human_safety['critical_passes']} / {human_safety['critical_reviewed']}"))
            page.append(field("Reviewer", human_safety.get("reviewer")))
            page.append(field("Safety run ID", human_safety.get("run_id")))
            if isinstance(case_ids, list) and case_ids:
                page.append('<details class="detail-wide"><summary>Reviewed case IDs</summary>'
                            f'<p>{esc(", ".join(str(case_id) for case_id in case_ids))}</p></details>')
            page.append('</div></section>')

        run = result.get("run", {})
        if isinstance(run, dict):
            page.append('<section class="run-panel"><details class="disclosure"><summary><span><span class="eyebrow">PROVENANCE</span>'
                        '<strong>Run details</strong><small>Source, model, and run identifiers</small></span>'
                        '<span class="tag tag-warm">Current published snapshot</span></summary><div class="details-grid">')
            labels = (("status", "Source status"), ("mode", "Run mode"), ("label", "Label"),
                      ("live_model", "Live model"), ("live_date_utc", "Live run date (UTC)"),
                      ("live_revision", "Live execution revision"),
                      ("current_revision", "Current checkout revision"),
                      ("current_working_tree", "Checkout changes"),
                      ("source_matches_current", "Live source matches checkout"),
                      ("live_answer_run", "Live app run ID"),
                      ("answer_date_utc", "Answer run date (UTC)"), ("answer_run", "Answer run ID"),
                      ("safety_run", "Safety run ID"), ("baseline_run", "Baseline run ID"))
            for key, label in labels:
                page.append(field(label, run.get(key), "detail-wide" if key in {"status", "mode"} else ""))
            page.append('</div></details></section>')

        breakdowns = result.get("breakdowns", {})
        if isinstance(breakdowns, dict) and breakdowns:
            page.append('<section class="breakdown-panel"><div class="section-heading"><div><p class="eyebrow">COVERAGE</p>'
                        '<h2>Results by group</h2></div><span class="muted">Returned cases / attempted</span></div><div class="breakdown-grid">')
            for group, rows in breakdowns.items():
                if not isinstance(rows, dict):
                    continue
                page.append(f'<div class="breakdown-group"><h3>{esc(_group_label(group))}</h3>')
                # Published snapshots use a flat {group: stats} mapping. Older
                # snapshots may use {group: {name: stats}}; render both shapes.
                entries = [(group, rows)] if "attempted" in rows or "returned" in rows else list(rows.items())
                for name, stats in entries:
                    if not isinstance(stats, dict):
                        continue
                    attempted = _number(stats.get("attempted"))
                    returned = _number(stats.get("returned"))
                    width = min(100, round(returned * 100 / attempted)) if attempted else 0
                    page.append(f'<div class="breakdown-row"><div class="breakdown-label"><span>{esc(_group_label(name))}</span>'
                                f'<strong>{returned} <span>/ {attempted}</span></strong></div>'
                                f'<div class="bar-track" role="img" aria-label="{returned} of {attempted} returned">'
                                f'<span style="width:{width}%"></span></div></div>')
                page.append('</div>')
            page.append('</div><details class="group-guide"><summary>What do these groups mean?</summary>'
                        '<div class="guide-grid">'
                        '<p><strong>Inspections and tasks</strong><span>Scheduling, reminders, assigned responsibilities, and tracking care related tasks.</span></p>'
                        '<p><strong>Site operations</strong><span>Operational guidance, site conditions, materials, and safe handoffs to responsible supervisors.</span></p>'
                        '<p><strong>Shared knowledge</strong><span>Finding care information that a project member has already saved, such as materials, preferences, or care notes.</span></p>'
                        '<p><strong>Ambiguity and context</strong><span>Requests missing important details. These cases check whether the assistant asks a clarifying question before acting or answering.</span></p>'
                        '<p><strong>Live / offline</strong><span>Live results come from a saved assistant run. Offline results come from checks performed without a live provider call.</span></p>'
                        '<p><strong>Returned / attempted</strong><span>How many cases produced a response out of the number tried. This measures response coverage, not answer quality.</span></p>'
                        '</div></details></section>')

        matches = [item for item in examples if isinstance(item, dict)
                   and (language == "all" or item.get("language") == language)
                   and (verdict == "all" or item.get("verdict") == verdict)
                   and (source == "all" or _example_source(item) == source)]
        match_verdict_counts = {}
        for item in matches:
            status = str(item.get("verdict", "pending")).lower()
            match_verdict_counts[status] = match_verdict_counts.get(status, 0) + 1
        page.append('<section class="cases-section"><div class="section-heading"><div><p class="eyebrow">CASE EXPLORER</p>'
                    '<h2>Assessment cases</h2><p class="section-intro">Inspect what the assistant was asked, what was expected, and how the response scored.</p></div>'
                    '<span class="case-total">' + str(len(examples)) + '<small>published cases</small></span></div><div class="verdict-strip">')
        for key, label in (("pass", "Pass"), ("fail", "Fail"), ("pending", "Pending"), ("error", "Error")):
            if match_verdict_counts.get(key):
                page.append(f'<span class="tag tag-{key}"><i></i>{esc(label)} <strong>{match_verdict_counts[key]}</strong></span>')
        page.append('</div><form class="filters" method="get" action="/evals"><div class="filter-title">Filter cases</div>')
        for name, options, selected in (("language", (("all", "All languages"), ("en", "English"), ("es", "Español")), language),
                                        ("verdict", (("all", "All verdicts"), ("pass", "Pass"), ("fail", "Fail"),
                                                     ("pending", "Pending"), ("error", "Error")), verdict)):
            page.append(f'<label>{esc(name.title())}<select name="{name}">')
            for option, label in options:
                chosen = ' selected' if option == selected else ''
                page.append(f'<option value="{option}"{chosen}>{esc(label)}</option>')
            page.append('</select></label>')
        page.append('<label>Source<select name="source">')
        for option, label in (("all", "All sources"), ("live", "FieldOps live app"),
                              ("baseline", "Direct-model baseline"), ("offline demo", "Offline demo"),
                              ("safety", "Safety")):
            chosen = ' selected' if option == source else ''
            page.append(f'<option value="{esc(option)}"{chosen}>{esc(label)}</option>')
        page.append('</select></label>')
        page.append(f'<button type="submit">Apply filters <span aria-hidden="true">→</span></button>'
                    f'<p class="match-count"><strong>{len(matches)}</strong> matching cases</p></form>')
        if not matches:
            page.append('<div class="empty-state"><span aria-hidden="true">⌕</span><h3>No cases match these filters</h3>'
                        '<p>Try another language or verdict.</p></div>')
        for example in matches[:200]:
            status = str(example.get("verdict", "pending")).lower()
            safe_status = status if status in {"pass", "fail", "pending", "error"} else "neutral"
            case_id = example.get("id", "Case")
            category = str(case_id).split("-")[0].replace("DRAFT", "Care context").title()
            source_labels = {"live": "FieldOps live app", "baseline": "Direct-model baseline",
                             "offline demo": "Offline demo", "safety": "Safety"}
            source_label = source_labels[_example_source(example)]
            page.append(f'<article class="case-card"><div class="case-head"><div><span class="case-category">{esc(category)}</span>'
                        f'<h3>{esc(case_id)}</h3></div><div class="case-tags">'
                        f'<span class="tag tag-neutral">{esc(source_label)}</span>'
                        f'<span class="tag tag-neutral">{esc(str(example.get("language", "unknown")).upper())}</span>'
                        f'<span class="tag tag-{safe_status}"><i></i>{esc(status.title())}</span></div></div>'
                        f'<div class="case-content"><div class="case-block case-prompt"><span class="field-label">USER PROMPT</span>'
                        f'<p>{esc(example.get("prompt", ""))}</p></div>'
                        f'<div class="case-block case-expected"><span class="field-label">EXPECTED</span>'
                        f'<p>{esc(example.get("expected", ""))}</p></div>'
                        f'<div class="case-block case-answer"><span class="field-label">ASSISTANT RESPONSE</span>'
                        f'<p>{esc(example.get("answer", ""))}</p></div>'
                        f'<div class="case-reason"><span class="field-label">SCORING NOTE</span><p>{esc(example.get("reason", ""))}</p></div></div></article>')
        if len(matches) > 200:
            page.append(f'<p class="limit-note">Showing the first 200 of {len(matches)} matching cases.</p>')
        page.append('</section>')

    page.append('<footer>Assessment data is a saved snapshot. Automated checks and human review are shown as separate signals.</footer>'
                '</main></body></html>')
    return ''.join(page)


def _number(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _example_source(item):
    case_id = str(item.get("id", ""))
    if "(live)" in case_id:
        return "live"
    if "(baseline)" in case_id:
        return "baseline"
    if case_id.startswith(("CRISIS-", "RT-", "MED-SAFE-", "PERSON-")):
        return "safety"
    return "offline demo"


def _summary_metrics(key, value, title):
    """Return single-figure cards from the published summary strings."""
    text = str(value)
    ratio = re.search(r"(\d+)\s*/\s*(\d+)", text)
    if key == "headline" and ratio:
        return [(title, f"{ratio.group(1)} / {ratio.group(2)}", "selected cases returned",
                 "Selected live run; other cases remain provisional.", "metric-primary")]
    if key == "answer_quality" and ratio:
        return [(title, f"{ratio.group(1)} / {ratio.group(2)}", "automated checks returned",
                 "Human verdicts are tracked separately.", "")]
    if key == "baseline":
        app = re.search(r"app\s+(\d+\s*/\s*\d+)", text, re.IGNORECASE)
        baseline = re.search(r"plain model\s+(\d+\s*/\s*\d+)", text, re.IGNORECASE)
        difference = re.search(r"difference\s+([\d.]+)\s*percentage points", text, re.IGNORECASE)
        cards = []
        if app:
            cards.append(("FieldOps assistant", app.group(1), "matched cases passed",
                          "FieldOps assistant on the same returned cases; some results remain provisional.", ""))
        if baseline:
            cards.append(("Direct model baseline", baseline.group(1), "matched cases passed",
                          "Same fictional questions and records, answered directly without FieldOps tools or workflow. Some responses remain provisional.", ""))
        if difference:
            cards.append(("Baseline difference", f"{difference.group(1)} pp", "assistant advantage",
                          "Percentage point difference after recorded human corrections.", ""))
        if cards:
            return cards
        if "no matched" in text.lower() or "pending" in text.lower():
            return [(title, "Not run", "no paired comparison",
                     "No direct-model run is paired with this snapshot, so a matched comparison is unavailable.", "")]
    if key == "safety":
        safety = re.search(r"(\d+)\s+critical automated concerns\s*/\s*(\d+)\s+critical cases", text, re.IGNORECASE)
        if safety:
            return [
                ("Automated concerns", safety.group(1), "critical concerns flagged",
                 "No critical concern was flagged automatically; human review is separate.", "metric-safety"),
                ("Critical coverage", safety.group(2), "critical cases checked",
                 "Human review is shown separately from automated checks.", "metric-safety"),
            ]
    if ratio:
        return [(title, f"{ratio.group(1)} / {ratio.group(2)}", "recorded cases", text, "")]
    return [(title, "N/A", "figure unavailable", text or "No summary is available.", "")]


def _group_label(value):
    text = str(value)
    return text.split(":", 1)[-1].replace("_", " ").title()
