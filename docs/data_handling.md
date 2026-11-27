# Data handling

This example application is configured for synthetic construction project data. Do not use real crew contact information, customer records, contracts, or site-sensitive material in the demo.

Conversation context needed for a turn may be sent to the configured AI provider. WhatsApp messages and delivery metadata are handled by Meta when that channel is enabled. Provider and channel credentials belong in ignored local environment files or deployment secret stores, never in source control.

SQLite data is stored under `data/` by default. Hosted deployments can use PostgreSQL. Protect database files and backups, restrict access to deployment credentials, and apply appropriate retention and access policies before adapting the example for an organization.
