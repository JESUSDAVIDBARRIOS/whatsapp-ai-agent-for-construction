# FieldOps - Construction Operations Coordination Template

A starter implementation for coordinating construction operations across projects and worksites. It uses a modular monolith with a FastAPI web app, WhatsApp transport, replaceable AI interpreter, transactional persistence, confirmation flows, deployment infrastructure, and an offline evaluation framework.

## Architecture

```mermaid
flowchart LR
  WA[WhatsApp webhook] --> Inbox[Durable inbox]
  Web[Web app and simulator] --> Engine[Conversation engine]
  Inbox --> Engine
  Engine --> AI[Replaceable interpreter]
  Engine --> Confirm[Confirmation gate]
  Confirm --> Services[Actor scoped services]
  Services --> DB[(SQLite or PostgreSQL)]
  Engine --> Outbox[Durable outbox]
  Outbox --> WA
```

The example workflows cover worksites, crew coordination, inspections, materials, site notes, and tasks. The central workflow remains confirmation based: proposed changes are reviewed before persistence, and services apply actor scoped authorization.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m uvicorn fieldops.app:create_app --factory --reload
```

Open `http://127.0.0.1:8000/demo` for the web simulator. Configure WhatsApp credentials in a local ignored `.env` to connect a Meta test number. Provider settings support offline demo mode and configurable hosted interpreters; no API credentials belong in source control.

## Infrastructure and evaluation

`infra/aws` contains the deployment example. `eval/` and `safety/` retain the evaluation runners, case expansion, review, and publishing workflows. New domain fixtures are in `eval/data/construction_operations.jsonl`; draft examples are included for further development and have not been evaluated.

## Scope

This is a starter template, not a ready to deploy construction management product. Use synthetic data. Review authentication, tenant isolation, privacy, and operational controls before adapting it to real organizations. External booking, payment, and worksite safety decisions are outside the assistant's authority.
