"""Separate web access, authenticated by a user-initiated WhatsApp message."""
import hashlib
import json
import re
import secrets
import time
from urllib.parse import quote, urlparse

import qrcode
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from fieldops.config import ASSETS

COOKIE = "fieldops_web_session"


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    message_id: str = Field(pattern=r"^[a-f0-9-]{36}$")


class LinkPoll(BaseModel):
    model_config = ConfigDict(extra="forbid")
    browser_secret: str = Field(pattern=r"^[a-f0-9]{64}$")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def create_web_router(settings, db, engine):
    router = APIRouter()

    def enabled():
        if not settings.web_enabled:
            raise HTTPException(404)

    def profile_choices(c, phone):
        row = c.execute("SELECT u.language,s.state_json FROM users u JOIN conversation_states s ON s.user_id=u.id WHERE u.phone_number=?", (phone,)).fetchone()
        if not row:
            return []
        state = json.loads(row["state_json"])
        if state.get("stage") != "required_worksite_profile" or not state.get("button_token"):
            return []
        prompt = engine.required_profile_prompt(state["field"], "", row["language"])
        return [{"id": f"fieldops:{state['button_token']}:{slot}", "title": title} for slot, title in prompt.labels if slot in state.get("button_slots", [])]

    def origin(request):
        supplied = request.headers.get("origin")
        expected = urlparse(settings.public_base_url) if settings.public_base_url else request.url
        if supplied and (urlparse(supplied).scheme, urlparse(supplied).netloc) != (expected.scheme, expected.netloc):
            raise HTTPException(403, "Untrusted origin")

    def rate(key, limit, window):
        current = time.time()
        with db.transaction() as c:
            row = c.execute("SELECT * FROM web_rate_limits WHERE key=?", (key,)).fetchone()
            if not row or row["window_start"] + window <= current:
                c.execute(
                    "INSERT INTO web_rate_limits VALUES (?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET "
                    "count=excluded.count,window_start=excluded.window_start",
                    (key, 1, current),
                )
            elif row["count"] >= limit:
                raise HTTPException(429, "Too many attempts. Please try again later.")
            else:
                c.execute("UPDATE web_rate_limits SET count=count+1 WHERE key=?", (key,))

    def current_phone(request):
        token = request.cookies.get(COOKIE, "")
        with db.connect() as c:
            row = c.execute("SELECT phone FROM web_sessions WHERE token_hash=? AND expires>?", (digest(token), time.time())).fetchone()
        if not token or not row:
            raise HTTPException(401, "Please sign in again.")
        return row["phone"]

    @router.get("/web")
    def page():
        enabled()
        return FileResponse(ASSETS / "static" / "web.html")

    @router.get("/web/assets/{filename}")
    def assets(filename: str):
        enabled()
        if filename not in {"web.js", "web.css"}:
            raise HTTPException(404)
        return FileResponse(ASSETS / "static" / filename)

    @router.get("/api/web/session")
    def session(request: Request):
        enabled()
        return {"phone": current_phone(request)}

    @router.get("/api/web/config")
    def config():
        enabled()
        return {"whatsapp_business_phone_number": settings.whatsapp_business_phone_number}

    @router.post("/api/web/link")
    def create_link(request: Request):
        enabled()
        origin(request)
        if not settings.whatsapp_enabled or not settings.whatsapp_business_phone_number:
            raise HTTPException(503, "WhatsApp sign-in is not configured yet.")
        rate("link:" + (request.client.host if request.client else "unknown"), 30, 3600)
        message_secret, browser_secret = secrets.token_hex(16), secrets.token_hex(32)
        expires = time.time() + 600
        with db.transaction() as c:
            c.execute("DELETE FROM web_link_requests WHERE expires<=?", (time.time(),))
            c.execute("INSERT INTO web_link_requests (message_hash,browser_hash,expires) VALUES (?,?,?)",
                      (digest(message_secret), digest(browser_secret), expires))
        url = f"https://wa.me/{settings.whatsapp_business_phone_number}?text={quote('Authorize FieldOps web access: ' + message_secret)}"
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
        qr.add_data(url)
        qr.make(fit=True)
        return {"url": url, "qr": qr.get_matrix(), "browser_secret": browser_secret, "expires": expires}

    @router.post("/api/web/link/status")
    def link_status(body: LinkPoll, request: Request, response: Response):
        enabled()
        origin(request)
        browser_hash = digest(body.browser_secret)
        with db.connect() as c:
            row = c.execute("SELECT * FROM web_link_requests WHERE browser_hash=?", (browser_hash,)).fetchone()
        if not row or row["expires"] <= time.time() or row["consumed"]:
            raise HTTPException(410, "This link has expired or already been used. Request a new one.")
        if not row["phone"]:
            return {"status": "pending"}
        token = secrets.token_urlsafe(32)
        with db.transaction() as c:
            row = c.execute("SELECT * FROM web_link_requests WHERE browser_hash=?", (browser_hash,)).fetchone()
            if not row or row["expires"] <= time.time() or row["consumed"]:
                raise HTTPException(410, "This link has expired or already been used. Request a new one.")
            c.execute("UPDATE web_link_requests SET consumed=1 WHERE browser_hash=?", (browser_hash,))
            c.execute("INSERT INTO web_sessions VALUES (?,?,?)", (digest(token), row["phone"], time.time() + 30 * 86400))
        secure = bool(settings.public_base_url) or request.url.scheme == "https"
        response.set_cookie(COOKIE, token, max_age=30 * 86400, httponly=True, secure=secure, samesite="strict", path="/")
        return {"status": "authenticated", "phone": row["phone"]}

    @router.post("/api/web/logout")
    def logout(request: Request, response: Response):
        enabled()
        origin(request)
        with db.transaction() as c:
            c.execute("DELETE FROM web_sessions WHERE token_hash=?", (digest(request.cookies.get(COOKIE, "")),))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @router.get("/api/web/messages")
    def history(request: Request):
        enabled()
        phone = current_phone(request)
        with db.connect() as c:
            scope = engine.access_scope(c, phone)
            rows = c.execute("SELECT body,response,received_at,access_project_id,access_user_id,access_joined_at,access_checked FROM messages WHERE phone_number=? AND (channel='whatsapp' OR (channel='simulator' AND external_id LIKE 'web:%')) AND response IS NOT NULL ORDER BY id DESC LIMIT 100", (phone,)).fetchall()
            choices = profile_choices(c, phone)
        messages = []
        for r in reversed(rows):
            if not r["access_checked"] or (r["access_project_id"] and (r["access_project_id"], r["access_user_id"], r["access_joined_at"]) != scope):
                continue
            text = r["body"]
            button = re.fullmatch(r"fieldops:[a-f0-9]{32}:([1-4])", text)
            if button:
                match = re.search(r"(?:^|[·\n])\s*" + button[1] + r"\.\s*([^·\n]+)", messages[-1]["reply"] if messages else "")
                text = match[1].strip() if match else f"Option {button[1]}"
            messages.append({"text": text, "reply": r["response"], "time": r["received_at"]})
        return {"messages": messages, "choices": choices}

    @router.post("/api/web/messages")
    def message(body: Message, request: Request):
        enabled()
        origin(request)
        phone = current_phone(request)
        try:
            reply = engine.handle(phone, body.text, "web:" + digest(phone) + ":" + body.message_id, "simulator")
            with db.connect() as c:
                choices = profile_choices(c, phone)
            return {"reply": reply, "choices": choices}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    return router
