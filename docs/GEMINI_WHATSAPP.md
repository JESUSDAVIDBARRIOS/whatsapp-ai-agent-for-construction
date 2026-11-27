# AI provider and WhatsApp setup

FieldOps supports a local offline interpreter and configurable hosted providers. Set `AI_PROVIDER`, `AI_MODEL`, `AI_API_KEY`, and optionally `AI_CHAT_URL` in a local ignored `.env` file. Never commit credentials.

To enable the WhatsApp channel, configure the Meta app secret, verify token, access token, phone number ID, API version, and public HTTPS base URL in `.env`. Point the Meta webhook to `/webhook`, subscribe to message events, and set the matching verification token. The app validates webhook signatures and uses a durable inbox/outbox for processing and delivery.

Use Meta test recipients and synthetic project content only. The web simulator and WhatsApp use separate identities. Confirm that the public HTTPS endpoint reaches `/health` and that `WHATSAPP_ENABLED=true` before sending a test message.
