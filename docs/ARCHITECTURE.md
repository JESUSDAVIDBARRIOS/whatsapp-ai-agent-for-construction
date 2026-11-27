# Architecture

FieldOps is a modular monolith: FastAPI owns HTTP boundaries, the conversation engine coordinates state and confirmations, project services own authorization and persistence, and provider/channel adapters remain replaceable.

```mermaid
flowchart LR
  WA[Signed WhatsApp webhook] --> Inbox[Durable inbox]
  Web[Web simulator] --> Engine[Conversation engine]
  Inbox --> Engine
  Engine --> AI[Interpreter interface]
  AI --> Model[Configured provider or offline demo]
  Engine --> Confirm[Persisted confirmation]
  Confirm --> Services[Project scoped services]
  Services --> DB[(SQLite or PostgreSQL)]
  Engine --> Outbox[Durable outbox]
  Outbox --> WA
```

## Boundaries

- Actor identity comes from the authenticated channel. The interpreter cannot choose project or actor IDs.
- Services scope reads and writes to the active project and validate worksite, assignment, and task references.
- The interpreter proposes structured actions. The engine validates arguments and requires confirmation for writes.
- SQLite migrations and PostgreSQL baseline preserve the same data model. Inbox/outbox records support restart-safe message processing and delivery.
- The simulator uses synthetic project records and a separate browser session.

Each database engine has one fresh-install schema file: `fieldops/migrations/001_initial.sql` for SQLite and `fieldops/postgres_migrations/001_baseline.sql` for PostgreSQL. These baselines are for a new database. Existing databases require a separately reviewed transition; do not apply a fresh-install baseline over an existing schema.

## Extending the template

Implement another interpreter behind the existing protocol, add a channel adapter that authenticates its sender, or add a project operation through a validated action and actor-scoped service. Add draft examples to the eval case authoring tools; generated results should be reviewed before publication.

The app is an educational construction operations example. It is not a certified project control or site safety system. Use qualified personnel for engineering decisions and site safety approvals.
