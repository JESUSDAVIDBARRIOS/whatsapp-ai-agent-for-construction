"""Explicit live provider check using fictional context; never changes the database."""

import sys

import httpx

from fieldops.config import Settings
from fieldops.providers import InterpretationError, build_interpreter


def failure_message(exc, settings):
    """Actionable diagnostics without exposing provider payloads, headers or credentials."""
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        status = cause.response.status_code
        if status in {500, 502, 503, 504}:
            return f"Provider temporarily unavailable: HTTP {status}. Retry later or check the provider's service status. No data changed."
        if status == 429:
            return "Provider rate/quota limit: HTTP 429. Check project quota and retry after the limit resets. No data changed."
        return f"Provider check failed: HTTP {status}. Check key, model access, quota and endpoint."
    if isinstance(cause, httpx.TimeoutException):
        phase = (
            "waiting for the model response"
            if isinstance(cause, httpx.ReadTimeout)
            else "connecting or communicating with the provider"
        )
        return (
            f"Provider check timed out {phase} (AI_TIMEOUT_SECONDS={settings.ai_timeout_seconds:g}). "
            "Check connectivity and model availability; an overloaded model can also time out. "
            "For Gemini 3, consider GEMINI_THINKING_LEVEL=low or an available Flash-Lite model. No data changed."
        )
    if isinstance(cause, httpx.ConnectError):
        if "certificate_verify_failed" in str(cause).lower():
            return "Provider connection failed: TLS certificate validation. Check your proxy/certificate configuration. No data changed."
        return "Provider connection failed. Check DNS, firewall, proxy and internet access. No data changed."
    if isinstance(cause, httpx.HTTPError):
        return "Provider communication failed before a complete response was received. No data changed."
    return "Provider responded, but its tool response was blocked, incomplete or invalid. No data changed."


def main():
    s = Settings()
    if s.ai_provider == "demo":
        print("Offline demo is selected. Configure AI_PROVIDER and AI_API_KEY in .env for a live check.")
        return
    context = {
        "project": "Familia de prueba",
        "timezone": s.project_timezone,
        "worksite": "Perfil ficticio",
        "members": [
            {"id": "demo-user", "name": "Usuario ficticio", "role": "admin", "persona": "project_member"}
        ],
        "actor_id": "demo-user",
        "tasks": [],
    }
    try:
        action = build_interpreter(s).interpret("Consulta mis tareas pendientes.", context, "es")
    except InterpretationError as exc:
        print(failure_message(exc, s), file=sys.stderr)
        raise SystemExit(1) from None
    if action["name"] != "list_tasks":
        print(
            "Provider responded, but the task-query check returned an unexpected operation. No data changed.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    print(
        f"PASS: {s.ai_provider} / {s.ai_model} returned a validated list_tasks proposal. No database changes."
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
