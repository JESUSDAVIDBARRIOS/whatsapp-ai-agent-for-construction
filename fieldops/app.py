import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from fieldops.admin import project_detail_page, overview_page
from fieldops.channels import DeliveryWorker, WhatsAppSender, enqueue, verify_signature
from fieldops.config import ASSETS, Settings
from fieldops.db import Database, now
from fieldops.demo_data import DEMO_PROFILES as PERSISTENT_DEMO_PROFILES, ensure_demo_data
from fieldops.engine import ConversationEngine
from fieldops.evals import render_evals
from fieldops.providers import build_interpreter
from fieldops.research import render_research_page
from fieldops.voice import VoiceTranscriber
from fieldops.web import create_web_router

logger = logging.getLogger("fieldops.app")
DEMO_COOKIE = "fieldops_demo_session"
DEMO_SESSION_TTL = 7 * 86400
DEMO_PROFILES = {profile: values[1] for profile, values in PERSISTENT_DEMO_PROFILES.items()}


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str = Field(min_length=8, max_length=16)
    text: str = Field(min_length=1, max_length=4000)
    message_id: str = Field(min_length=1, max_length=100)


class DemoChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: str = Field(pattern=r"^(jordan|taylor|site_lead|visitor)$")
    text: str = Field(min_length=1, max_length=4000)
    message_id: str = Field(pattern=r"^[a-f0-9-]{36}$")


def create_app(settings=None, interpreter=None, sender=None, researcher=None):
    settings = settings or Settings()
    db = Database(settings.db_path, database_url=settings.database_url)
    if settings.simulator_enabled:
        ensure_demo_data(db, settings.project_timezone)
    engine = ConversationEngine(db, interpreter or build_interpreter(settings), settings, researcher)
    worker = DeliveryWorker(db, engine, sender or WhatsAppSender(settings),
                            VoiceTranscriber(settings) if settings.voice_enabled else None)

    @asynccontextmanager
    async def lifespan(app):
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        logging.getLogger().setLevel(logging.INFO)
        logging.getLogger("fieldops").setLevel(settings.log_level)
        logger.info(
            "application_started ai_provider=%s whatsapp_enabled=%s voice_enabled=%s research_enabled=%s",
            settings.ai_provider,
            settings.whatsapp_enabled,
            settings.voice_enabled,
            settings.research_enabled,
        )
        task = asyncio.create_task(worker.run()) if settings.whatsapp_enabled else None
        try:
            yield
        finally:
            logger.info("application_stopping")
            worker.stopped.set()
            if task:
                await task

    app = FastAPI(
        title="FieldOps", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.db, app.state.engine, app.state.worker = db, engine, worker
    app.include_router(create_web_router(settings, db, engine))
    admin_security = HTTPBasic(auto_error=False)

    def demo_enabled():
        if not settings.simulator_enabled:
            raise HTTPException(404)

    def demo_session(request, response):
        token = request.cookies.get(DEMO_COOKIE, "")
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        current = time.time()
        with db.transaction() as c:
            c.execute("DELETE FROM demo_sessions WHERE expires<=?", (current,))
            row = c.execute(
                "SELECT token_hash FROM demo_sessions WHERE token_hash=? AND expires>?",
                (token_hash, current),
            ).fetchone() if token else None
            if row:
                return row["token_hash"]
            token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            c.execute(
                "INSERT INTO demo_sessions(token_hash,expires,created_at) VALUES (?,?,?)",
                (token_hash, current + DEMO_SESSION_TTL, now()),
            )
        response.set_cookie(
            DEMO_COOKIE,
            token,
            max_age=DEMO_SESSION_TTL,
            httponly=True,
            secure=bool(settings.public_base_url) or request.url.scheme == "https",
            samesite="strict",
            path="/",
        )
        return token_hash

    def current_demo_session(request):
        token = request.cookies.get(DEMO_COOKIE, "")
        if not token:
            raise HTTPException(401, "Please refresh the demo.")
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with db.connect() as c:
            row = c.execute(
                "SELECT token_hash FROM demo_sessions WHERE token_hash=? AND expires>?",
                (token_hash, time.time()),
            ).fetchone()
        if not row:
            raise HTTPException(401, "Please refresh the demo.")
        return row["token_hash"]

    def demo_phone(token_hash, profile):
        with db.connect() as c:
            row = c.execute(
                "SELECT phone_number FROM demo_catalog_profiles WHERE profile=?", (profile,)
            ).fetchone()
        if not row:
            raise HTTPException(404, "Demo profile is not initialized")
        return row["phone_number"]

    def demo_origin(request):
        supplied = request.headers.get("origin")
        expected = urlparse(settings.public_base_url) if settings.public_base_url else request.url
        actual = urlparse(supplied) if supplied else None
        matches_public = actual and (actual.scheme, actual.netloc) == (expected.scheme, expected.netloc)
        local_hosts = {"localhost", "127.0.0.1", "::1"}
        matches_local = (
            actual
            and request.url.hostname in local_hosts
            and (actual.scheme, actual.netloc) == (request.url.scheme, request.url.netloc)
        )
        if supplied and not (matches_public or matches_local):
            raise HTTPException(403, "Untrusted origin")

    @app.middleware("http")
    async def headers_and_limit(request: Request, call_next):
        length = request.headers.get("content-length", "0")
        if not length.isdigit() or int(length) > 262144:
            return PlainTextResponse("Request too large", status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        if request.url.path.startswith("/research/"):
            # Google suggestions render unchanged in an opaque, script-disabled frame.
            response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; frame-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    def simulator_access(request: Request):
        if not settings.simulator_enabled:
            raise HTTPException(404)
        # Never trust a phone number supplied to the simulator on a public interface.
        if not request.client or request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            raise HTTPException(403, "Simulator is local-only")
        allowed_hosts = {"localhost", "127.0.0.1", "::1", "testserver"}
        if request.url.hostname not in allowed_hosts:
            raise HTTPException(403, "Untrusted host")
        origin = request.headers.get("origin")
        if origin and (
            urlparse(origin).netloc != request.url.netloc or urlparse(origin).scheme != request.url.scheme
        ):
            raise HTTPException(403, "Untrusted origin")

    def simulator_auth(request: Request):
        simulator_access(request)
        if settings.simulator_token and not hmac.compare_digest(
            request.headers.get("x-simulator-token", ""), settings.simulator_token
        ):
            raise HTTPException(401, "Enter the simulator token")

    def admin_auth(credentials: HTTPBasicCredentials | None = Depends(admin_security)):
        """Authenticate the separately configured internal console.

        The console intentionally has no fallback to simulator or WhatsApp identities.
        Deploy it behind HTTPS; HTTP Basic credentials are not safe over plain HTTP.
        """
        if not settings.admin_enabled:
            raise HTTPException(404)
        valid = credentials is not None and secrets.compare_digest(
            credentials.username.encode(), settings.admin_username.encode()
        ) and secrets.compare_digest(credentials.password.encode(), settings.admin_password.encode())
        if not valid:
            raise HTTPException(
                401,
                "Admin authentication required",
                headers={"WWW-Authenticate": 'Basic realm="FieldOps admin"'},
            )

    @app.get("/health")
    def health():
        with db.connect() as c:
            c.execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @app.get("/research/{token}", response_class=HTMLResponse)
    def research_result(token: str):
        if not re.fullmatch(r"[a-f0-9]{32}", token):
            raise HTTPException(404)
        with db.connect() as c:
            row = c.execute("SELECT * FROM research_pages WHERE id=? AND expires_at>?", (token, now())).fetchone()
        if not row:
            raise HTTPException(404, "Result expired or unavailable; request a new search in WhatsApp")
        return render_research_page(row)

    @app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(admin_auth)])
    def admin_overview():
        with db.connect() as c:
            return overview_page(c)

    @app.get("/admin/static/{filename}", dependencies=[Depends(admin_auth)])
    def admin_static(filename: str):
        if filename != "admin.css":
            raise HTTPException(404)
        return FileResponse(ASSETS / "static" / filename)

    @app.get("/admin/projects/{project_id}", response_class=HTMLResponse, dependencies=[Depends(admin_auth)])
    def admin_project(project_id: str):
        with db.connect() as c:
            page = project_detail_page(c, project_id)
        if page is None:
            raise HTTPException(404)
        return page

    @app.get("/")
    def home(request: Request):
        if settings.web_enabled:
            return FileResponse(ASSETS / "static" / "web.html")
        simulator_access(request)
        return FileResponse(ASSETS / "static" / "index.html")

    @app.get("/demo")
    def simulator():
        demo_enabled()
        return FileResponse(ASSETS / "static" / "index.html")

    @app.get("/evals", response_class=HTMLResponse)
    def evaluations(language: str = "all", verdict: str = "all", source: str = "all"):
        if (language not in {"all", "en", "es"}
                or verdict not in {"all", "pass", "fail", "pending", "error"}
                or source not in {"all", "live", "baseline", "offline demo", "safety"}):
            raise HTTPException(400, "Invalid assessment filter")
        return render_evals(language, verdict, source)

    @app.get("/evals/style.css")
    def evaluations_style():
        return FileResponse(ASSETS / "static" / "evals.css", media_type="text/css")

    @app.get("/security", response_class=HTMLResponse)
    def security_assessment():
        from fieldops.security_page import render_security
        return render_security()

    @app.get("/demo/assets/{filename}")
    def demo_static(filename: str):
        demo_enabled()
        if filename not in {"app.js", "style.css"}:
            raise HTTPException(404)
        return FileResponse(ASSETS / "static" / filename)

    @app.get("/static/{filename}", dependencies=[Depends(simulator_access)])
    def static(filename: str):
        if filename not in {"app.js", "style.css"}:
            raise HTTPException(404)
        return FileResponse(ASSETS / "static" / filename)

    @app.get("/api/demo/config")
    def demo_config():
        demo_enabled()
        return {"provider": settings.ai_provider, "synthetic_only": True}

    @app.get("/api/demo/session")
    def demo_session_info(request: Request, response: Response):
        demo_enabled()
        demo_session(request, response)
        return {"profiles": [{"id": key, "name": name} for key, name in DEMO_PROFILES.items()]}

    @app.get("/api/demo/messages")
    def demo_history(profile: str, request: Request):
        demo_enabled()
        if profile not in DEMO_PROFILES:
            raise HTTPException(422, "Unknown demo profile")
        token_hash = current_demo_session(request)
        phone = demo_phone(token_hash, profile)
        prefix = "demo:" + hashlib.sha256(phone.encode()).hexdigest()[:16] + ":"
        with db.connect() as c:
            rows = c.execute(
                "SELECT body,response,received_at FROM messages "
                "WHERE channel='simulator' AND phone_number=? AND external_id LIKE ? "
                "AND response IS NOT NULL ORDER BY id DESC LIMIT 100",
                (phone, prefix + "%"),
            ).fetchall()
            notifications = c.execute(
                "SELECT n.body,n.created_at FROM demo_notifications n "
                "JOIN users u ON u.id=n.recipient_user_id "
                "WHERE u.phone_number=? ORDER BY n.created_at,n.id",
                (phone,),
            ).fetchall()
        return {
            "messages": [
                {"text": row["body"], "reply": row["response"], "time": row["received_at"]}
                for row in reversed(rows)
            ],
            "notifications": [
                {"text": row["body"], "time": row["created_at"]}
                for row in notifications
            ],
        }

    @app.post("/api/demo/messages")
    def demo_message(body: DemoChatRequest, request: Request):
        demo_enabled()
        demo_origin(request)
        token_hash = current_demo_session(request)
        phone = demo_phone(token_hash, body.profile)
        external_id = (
            "demo:" + hashlib.sha256(phone.encode()).hexdigest()[:16] + ":" + body.message_id
        )
        try:
            reply = engine.handle(phone, body.text, external_id, "simulator")
            return {"reply": reply}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/simulator/config", dependencies=[Depends(simulator_auth)])
    def simulator_config():
        return {"provider": settings.ai_provider, "synthetic_only": True}

    @app.post("/api/simulator/messages", dependencies=[Depends(simulator_auth)])
    def simulator_message(body: ChatRequest):
        try:
            return {"reply": engine.handle(body.phone, body.text, body.message_id)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/webhooks/whatsapp")
    def verification(request: Request):
        q = request.query_params
        if not settings.whatsapp_enabled:
            raise HTTPException(404)
        if q.get("hub.mode") != "subscribe" or not hmac.compare_digest(
            q.get("hub.verify_token", ""), settings.whatsapp_verify_token
        ):
            raise HTTPException(403)
        return PlainTextResponse(q.get("hub.challenge", ""))

    @app.post("/webhooks/whatsapp")
    async def whatsapp(request: Request):
        if not settings.whatsapp_enabled:
            raise HTTPException(404)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 262144:
                raise HTTPException(413)
        if not verify_signature(
            bytes(raw), request.headers.get("x-hub-signature-256", ""), settings.whatsapp_app_secret
        ):
            logger.warning("whatsapp_webhook_rejected reason=invalid_signature")
            raise HTTPException(403, "Invalid signature")
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError()
            queued = await run_in_threadpool(enqueue, db, payload, settings.whatsapp_phone_number_id, settings.web_enabled)
        except (ValueError, TypeError, AttributeError, KeyError):
            logger.warning("whatsapp_webhook_rejected reason=invalid_payload")
            raise HTTPException(400, "Invalid webhook") from None
        logger.info("whatsapp_webhook_accepted queued_messages=%s", queued)
        return {"status": "accepted"}

    return app
