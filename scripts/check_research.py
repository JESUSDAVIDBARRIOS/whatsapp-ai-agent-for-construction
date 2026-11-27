"""Explicit one-request public research check; never opens the project database."""

import httpx
import argparse

from fieldops.config import Settings
from fieldops.research import GeminiResearcher, ResearchError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", help="Check a different search-capable Gemini model without editing configuration")
    args = parser.parse_args()
    settings = Settings()
    if args.model:
        settings = settings.model_copy(update={"research_model": args.model})
    if not settings.research_enabled:
        print("Research is disabled. Set RESEARCH_ENABLED=true and PUBLIC_BASE_URL first.")
        return 1
    try:
        result = GeminiResearcher(settings).research(
            "?Qu? controles requiere una inspecci?n de andamio? Resumen general con fuentes p?blicas.", "es", "general"
        )
    except ResearchError as exc:
        cause = exc.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            print(f"Research check failed: HTTP {cause.response.status_code}. Check model, quota and Google Search grounding access.")
            if cause.response.status_code == 429:
                try:
                    data = cause.response.json().get("error", {})
                    message = str(data.get("message", "")).lower()
                    if "high demand" in message or "overload" in message or "capacity" in message:
                        print("Reason: model capacity/high demand; try a different research model or retry later.")
                    elif "quota" in message or "exceed" in message:
                        print("Reason: quota exhausted or unavailable; review Google AI Studio usage and billing.")
                    for detail in data.get("details", []):
                        for violation in detail.get("violations", []):
                            metric = violation.get("quotaMetric", "")
                            if isinstance(metric, str) and metric.startswith("generativelanguage.googleapis.com/"):
                                print("Quota metric: " + metric)
                except (ValueError, TypeError, AttributeError):
                    pass
        elif isinstance(cause, httpx.TimeoutException):
            print("Research check timed out. No database changes.")
        else:
            print("Research check failed: connectivity or missing grounded sources/search suggestions. No database changes.")
        return 1
    print(f"Research check passed: {len(result.sources)} verified source references; Google search suggestions received.")
    print("No project records read, no database changes and no WhatsApp messages sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
