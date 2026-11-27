"""Durable WhatsApp inbox/outbox. Run one application worker for this SQLite MVP."""

import asyncio
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx

from fieldops.db import now
from fieldops.engine import phone_number

logger = logging.getLogger("fieldops.delivery")


def safe_delivery_error(error):
    """Return allowlisted diagnostics without provider text or request secrets."""
    category, status, code, subcode = "unexpected", None, None, None
    if isinstance(error, httpx.HTTPStatusError):
        category, status = "http", error.response.status_code
        try:
            detail = error.response.json().get("error", {})
            if isinstance(detail, dict):
                code = detail.get("code")
                subcode = detail.get("error_subcode")
                code = code if type(code) is int else None
                subcode = subcode if type(subcode) is int else None
        except (ValueError, AttributeError):
            pass
        if code == 190:
            category = "access_token_expired" if subcode == 463 else "access_token_invalid"
    elif isinstance(error, httpx.TimeoutException):
        category = "timeout"
    elif isinstance(error, httpx.RequestError):
        category = "connection"
    return category, status, code, subcode


def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(expected, signature)


def enqueue(db, payload, phone_id, web_enabled=False):
    messages = []
    if payload.get("object") != "whatsapp_business_account":
        return 0
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            if (
                change.get("field") != "messages"
                or value.get("metadata", {}).get("phone_number_id") != phone_id
            ):
                continue
            for m in value.get("messages", []):
                media_id = None
                if m.get("type") == "audio":
                    media_id = m.get("audio", {}).get("id", "")
                    if not isinstance(media_id, str) or not re.fullmatch(r"[0-9]{1,100}", media_id):
                        continue
                    text = "[audio]"
                elif m.get("type") == "text":
                    text = m.get("text", {}).get("body", "")
                elif m.get("type") == "interactive":
                    interactive = m.get("interactive", {})
                    if interactive.get("type") != "button_reply":
                        continue
                    # Use the ID from the verified webhook, never the visible title.
                    text = interactive.get("button_reply", {}).get("id", "")
                    if not isinstance(text, str) or not text.startswith("fieldops:"):
                        continue
                else:
                    # Status callbacks, media, lists and template buttons are not input choices.
                    continue
                external = m.get("id", "")
                if (
                    not isinstance(text, str)
                    or not 0 < len(text.strip()) <= 4000
                    or not isinstance(external, str)
                    or not 1 <= len(external) <= 256
                ):
                    continue
                try:
                    phone = phone_number(m.get("from", ""))
                except (ValueError, TypeError):
                    continue
                messages.append(("whatsapp", external, phone, text, now(), media_id))
    with db.transaction() as c:
        queued = 0
        for channel, external, phone, text, received, media_id in messages:
            match = re.fullmatch(r"(?:Autorizo acceso a FieldOps web|Authorize FieldOps web access): ([a-f0-9]{32})", text.strip()) if web_enabled and not media_id else None
            if match:
                # Store a redacted message, and process each webhook ID once in the same transaction.
                cursor = c.execute(
                    "INSERT OR IGNORE INTO messages (channel,external_id,phone_number,body,received_at,response) VALUES (?,?,?,?,?,?) RETURNING id",
                    (channel, external, phone, '[web authorization]', received, '[web authorization]'),
                )
                inserted = cursor.fetchone()
                if not inserted:
                    continue
                queued += 1
                token_hash = hashlib.sha256(match.group(1).encode()).hexdigest()
                result = c.execute(
                    "UPDATE web_link_requests SET phone=? WHERE message_hash=? AND phone IS NULL AND consumed=0 AND expires>?",
                    (phone, token_hash, time.time()),
                )
                reply = (
                    "You authorized access to FieldOps on the web. Return to the page to continue. If you did not request this, let us know."
                    if result.rowcount else
                    "This FieldOps web sign-in link has expired or already been used. Request a new one on the page."
                )
                c.execute("INSERT INTO outbox (message_id,phone_number,body) VALUES (?,?,?)", (inserted["id"], phone, reply))
            else:
                cursor = c.execute(
                    "INSERT OR IGNORE INTO messages (channel,external_id,phone_number,body,received_at,audio_media_id) VALUES (?,?,?,?,?,?) RETURNING id",
                    (channel, external, phone, text, received, media_id),
                )
                queued += int(cursor.fetchone() is not None)
        return queued


class WhatsAppSender:
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport

    def typing(self, message_id):
        """Read the inbound message and request native typing feedback (25 seconds)."""
        s = self.settings
        with httpx.Client(timeout=3, transport=self.transport) as client:
            response = client.post(
                f"https://graph.facebook.com/{s.whatsapp_api_version}/{s.whatsapp_phone_number_id}/messages",
                headers={"Authorization": f"Bearer {s.whatsapp_access_token}"},
                json={
                    "messaging_product": "whatsapp", "status": "read",
                    "message_id": message_id, "typing_indicator": {"type": "text"},
                },
            )
            response.raise_for_status()
            if response.json().get("success") is not True:
                raise ValueError("WhatsApp did not acknowledge typing indicator")

    def send(self, phone, text, buttons=None):
        s = self.settings
        # One response per inbox message. Keep below WhatsApp's text body limit.
        if len(text) > 4000:
            text = text[:3900] + "\n… Consulta por persona o estado / Ask by person or status."
        payload = {
            "messaging_product": "whatsapp", "to": phone.lstrip("+"),
            "type": "text", "text": {"body": text},
        }
        # Long action previews retain their complete text and numbered alternatives.
        if buttons and len(text) <= 1024:
            if not 1 <= len(buttons) <= 3 or any(
                not 1 <= len(b["id"]) <= 256 for b in buttons
            ):
                raise ValueError("Invalid reply buttons")
            if all(1 <= len(b["title"]) <= 20 for b in buttons):
                payload = {
                    "messaging_product": "whatsapp", "to": phone.lstrip("+"), "type": "interactive",
                    "interactive": {
                        "type": "button", "body": {"text": text},
                        "action": {"buttons": [{"type": "reply", "reply": b} for b in buttons]},
                    },
                }
        with httpx.Client(timeout=20, transport=self.transport) as client:
            response = client.post(
                f"https://graph.facebook.com/{s.whatsapp_api_version}/{s.whatsapp_phone_number_id}/messages",
                headers={"Authorization": f"Bearer {s.whatsapp_access_token}"},
                json=payload,
            )
            response.raise_for_status()
            if not response.json().get("messages"):
                raise ValueError("WhatsApp did not acknowledge message")

    def send_template(self, phone, text, name, language, parameter_name=""):
        s = self.settings
        parameter = {"type": "text", "text": text}
        if parameter_name:
            parameter["parameter_name"] = parameter_name
        payload = {
            "messaging_product": "whatsapp", "to": phone.lstrip("+"), "type": "template",
            "template": {"name": name, "language": {"code": language}, "components": [
                {"type": "body", "parameters": [parameter]}
            ]},
        }
        with httpx.Client(timeout=20, transport=self.transport) as client:
            response = client.post(
                f"https://graph.facebook.com/{s.whatsapp_api_version}/{s.whatsapp_phone_number_id}/messages",
                headers={"Authorization": f"Bearer {s.whatsapp_access_token}"}, json=payload,
            )
            response.raise_for_status()
            if not response.json().get("messages"):
                raise ValueError("WhatsApp did not acknowledge template")


class DeliveryWorker:
    def __init__(self, db, engine, sender, transcriber=None):
        self.db, self.engine, self.sender = db, engine, sender
        self.transcriber = transcriber
        self.stopped = asyncio.Event()

    @contextmanager
    def processing_indicator(self, message_id):
        typing = getattr(self.sender, "typing", None)
        if typing is None:
            yield
            return

        def indicate():
            try:
                typing(message_id)
                return True
            except Exception as error:
                # Feedback must never interrupt processing or consume queue retries.
                logger.warning(
                    "whatsapp_typing_unavailable category=%s http_status=%s code=%s subcode=%s",
                    *safe_delivery_error(error),
                )
                return False

        stopped = threading.Event()

        def refresh():
            while not stopped.wait(25):
                if not indicate():
                    break

        thread = None
        if indicate():
            thread = threading.Thread(target=refresh, daemon=True)
            thread.start()
        try:
            yield
        finally:
            stopped.set()
            if thread:
                # Finish any in-flight indicator before sending the final response.
                thread.join()

    def tick(self):
        # Scheduled work is independent of incoming messages and must run on
        # every worker tick, including ticks with an empty inbox.
        try:
            from fieldops.routines import (
                process_due_inspection_followups,
                process_due_routines,
            )

            process_due_routines(self.db, self.engine.settings)
            process_due_inspection_followups(self.db, self.engine.settings)
        except Exception as error:
            logger.error("routine_worker_tick_failed error_type=%s", type(error).__name__)
        processed_message_id = None
        with self.db.connect() as c:
            message = c.execute(
                """SELECT m.* FROM messages m
                WHERE m.channel='whatsapp' AND m.response IS NULL AND m.failed=0 AND m.next_attempt<=?
                AND NOT EXISTS (SELECT 1 FROM messages earlier WHERE earlier.channel=m.channel
                  AND earlier.phone_number=m.phone_number AND earlier.id<m.id
                  AND earlier.response IS NULL AND earlier.failed=0)
                ORDER BY m.id LIMIT 1""",
                (time.time(),),
            ).fetchone()
        if message:
            try:
                logger.debug(
                    "queue_item_processing queue=messages id=%s attempt=%s",
                    message["id"], message["attempts"] + 1,
                )
                with self.processing_indicator(message["external_id"]):
                    if message["audio_media_id"] and message["body"] == "[audio]":
                        from fieldops.voice import VoiceInputError

                        try:
                            if not self.transcriber:
                                raise VoiceInputError()
                            transcript = self.transcriber.transcribe(message["audio_media_id"])
                        except VoiceInputError:
                            with self.db.transaction() as c:
                                self.engine.store_response(c, message["phone_number"], message["id"],
                                    "No pude entender el audio. Por favor envíalo de nuevo o escribe tu mensaje. / I couldn't understand the audio. Please resend it or type your message.", "whatsapp")
                            continue_processing = False
                        else:
                            with self.db.transaction() as c:
                                c.execute("UPDATE messages SET body=?,audio_media_id=NULL WHERE id=? AND response IS NULL", (transcript, message["id"]))
                            continue_processing = True
                    else:
                        transcript = message["body"]
                        continue_processing = True
                    if not continue_processing:
                        logger.info("queue_item_processed queue=messages id=%s outcome=audio_unrecognized", message["id"])
                        return
                    self.engine.handle(
                        message["phone_number"], transcript, message["external_id"], "whatsapp"
                    )
                    processed_message_id = message["id"]
                    logger.info("queue_item_processed queue=messages id=%s outcome=processed", message["id"])
            except Exception as error:
                self.retry("messages", message["id"], message["attempts"], error)
        with self.db.transaction() as c:
            c.execute(
                """UPDATE outbox SET cancelled_at=? WHERE sent_at IS NULL AND cancelled_at IS NULL
                AND access_project_id IS NOT NULL AND NOT EXISTS (
                  SELECT 1 FROM memberships m JOIN users u ON u.id=m.user_id
                  WHERE m.project_id=outbox.access_project_id AND m.user_id=outbox.access_user_id
                    AND m.joined_at=outbox.access_joined_at AND u.phone_number=outbox.phone_number)""",
                (now(),),
            )
            # Recheck project access for queued notices, including their sender.
            c.execute(
                """UPDATE outbox SET cancelled_at=?
                WHERE notification_project_id IS NOT NULL AND sent_at IS NULL AND cancelled_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM memberships m JOIN users u ON u.id=m.user_id
                  WHERE m.project_id=outbox.notification_project_id
                    AND (outbox.notification_kind IN ('reminder','task_offer','task_update') OR m.role='admin')
                    AND u.phone_number=outbox.phone_number)
                OR (notification_kind IN ('reminder','task_offer','task_update')
                  AND sent_at IS NULL AND cancelled_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM memberships sender
                    WHERE sender.user_id=outbox.notification_actor_id
                      AND sender.project_id=outbox.notification_project_id))""", (now(),),
            )
            item = c.execute(
                """SELECT o.* FROM outbox o WHERE o.sent_at IS NULL AND o.cancelled_at IS NULL
                AND o.failed=0 AND o.next_attempt<=?
                AND (o.template_name != '' OR o.notification_project_id IS NULL OR EXISTS (
                  SELECT 1 FROM messages contact WHERE contact.channel='whatsapp'
                  AND contact.phone_number=o.phone_number AND contact.received_at>?))
                AND NOT EXISTS (SELECT 1 FROM outbox earlier WHERE earlier.phone_number=o.phone_number
                  AND earlier.id<o.id AND earlier.sent_at IS NULL AND earlier.cancelled_at IS NULL
                  AND (earlier.template_name='' OR earlier.next_attempt<=?))
                ORDER BY o.id LIMIT 1""",
                # A five-minute margin avoids sending on the edge of Meta's 24h window.
                (time.time(), (datetime.now(timezone.utc) - timedelta(hours=23, minutes=55)).isoformat(), time.time()),
            ).fetchone()
        if processed_message_id and (
            item is None or item["message_id"] != processed_message_id
        ):
            self.log_outbox_wait(processed_message_id)
        if item:
            try:
                buttons = json.loads(item["buttons_json"])
                delivery_type = "template" if item["template_name"] else "interactive" if buttons else "text"
                logger.debug(
                    "queue_item_sending queue=outbox id=%s attempt=%s delivery_type=%s",
                    item["id"], item["attempts"] + 1, delivery_type,
                )
                if item["template_name"]:
                    args = (item["phone_number"], item["body"], item["template_name"], item["template_language"])
                    if item["template_parameter_name"]:
                        self.sender.send_template(*args, item["template_parameter_name"])
                    else:
                        self.sender.send_template(*args)
                elif buttons:
                    self.sender.send(item["phone_number"], item["body"], buttons)
                else:
                    self.sender.send(item["phone_number"], item["body"])
                with self.db.transaction() as c:
                    c.execute("UPDATE outbox SET sent_at=? WHERE id=?", (now(), item["id"]))
                logger.info(
                    "queue_item_sent queue=outbox id=%s attempt=%s",
                    item["id"], item["attempts"] + 1,
                )
            except Exception as error:
                self.retry("outbox", item["id"], item["attempts"], error)

    def log_outbox_wait(self, message_id):
        current_time = time.time()
        contact_since = (
            datetime.now(timezone.utc) - timedelta(hours=23, minutes=55)
        ).isoformat()
        with self.db.connect() as c:
            row = c.execute(
                """SELECT o.id, o.failed, o.cancelled_at, o.sent_at,
                    (o.next_attempt > ?) AS retry_pending,
                    (o.template_name != '' OR o.notification_project_id IS NULL OR EXISTS (
                      SELECT 1 FROM messages contact WHERE contact.channel='whatsapp'
                        AND contact.phone_number=o.phone_number AND contact.received_at>?
                    )) AS contact_window_open,
                    (SELECT earlier.id FROM outbox earlier
                      WHERE earlier.phone_number=o.phone_number AND earlier.id<o.id
                        AND earlier.sent_at IS NULL AND earlier.cancelled_at IS NULL
                        AND (earlier.template_name='' OR earlier.next_attempt<=?)
                      ORDER BY earlier.id LIMIT 1) AS blocking_id
                FROM outbox o WHERE o.message_id=?""",
                (current_time, contact_since, current_time, message_id),
            ).fetchone()
        if not row:
            logger.error("outbox_missing_for_message message_id=%s", message_id)
            return
        if row["sent_at"] is not None:
            return
        if row["cancelled_at"] is not None:
            reason = "cancelled"
        elif row["failed"]:
            reason = "dead_letter"
        elif row["retry_pending"]:
            reason = "retry_backoff"
        elif not row["contact_window_open"]:
            reason = "customer_window_closed"
        elif row["blocking_id"] is not None:
            reason = "earlier_outbox_pending"
        else:
            reason = "not_selected"
        logger.warning(
            "outbox_reply_waiting message_id=%s outbox_id=%s reason=%s blocking_outbox_id=%s",
            message_id, row["id"], reason, row["blocking_id"],
        )

    def retry(self, table, entity, attempts, error=None):
        if table not in {"messages", "outbox"}:
            raise ValueError("Unknown queue")
        attempts += 1
        retry_in_seconds = min(2**attempts, 300)
        failed = attempts >= 6
        with self.db.transaction() as c:
            c.execute(
                f"UPDATE {table} SET attempts=?,next_attempt=?,failed=? WHERE id=?",
                (attempts, time.time() + retry_in_seconds, int(failed), entity),
            )
        logger.warning(
            "delivery_retry queue=%s id=%s attempt=%s retry_in_seconds=%s failed=%s category=%s http_status=%s code=%s subcode=%s error_type=%s",
            table, entity, attempts, retry_in_seconds, failed, *safe_delivery_error(error),
            type(error).__name__ if error is not None else "None",
        )

    async def run(self):
        while not self.stopped.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception as error:
                logger.error("delivery_worker_tick_failed error_type=%s", type(error).__name__)
            try:
                await asyncio.wait_for(self.stopped.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
