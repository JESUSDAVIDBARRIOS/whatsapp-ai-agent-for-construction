"""One transactional conversation engine shared by both messaging channels."""

import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fieldops.actions import validate_action
from fieldops.crisis_location import crisis_region, emergency_destination, location_command
from fieldops.db import now, uid
from fieldops.operations import site_hazard_detected, operations_guidance, operations_topic, material_records_question
from fieldops.presentation import ChoicePrompt, MessageSequence, friendly_date
from fieldops.providers import InterpretationError, normalize
from fieldops.research import (
    GeminiResearcher,
    ResearchError,
    ResearchJob,
    public_query,
    research_unavailable_message,
)
from fieldops.routing import (
    worksite_guidance_topic,
    coercive_confinement_request,
    creation_member,
    deterministic_action,
    matching_records,
    member_reference,
)
from fieldops.services import DomainError, ProjectService
from fieldops.task_dates import WEEKDAYS, DateClarification, resolve_inspection_date, resolve_due_date

YES = {
    "si", "yes", "confirmo", "confirmar", "confirm", "acepto", "accept", "ok", "de acuerdo",
    "si acepto", "si, acepto", "yes i accept", "yes, i accept",
}
NO = {"no", "cancelar", "cancel", "cancela"}
WRITES = {
    "send_project_reminder",
    "send_member_message",
    "create_task",
    "update_task_status",
    "assign_task",
    "save_inspection",
    "update_inspection",
    "cancel_inspection",
    "save_site_note",
    "update_task",
    "update_site_note",
    "update_scheduled_reminder",
    "create_routine",
    "update_routine",
    "set_routine_notifications",
    "save_materials",
    "create_invitation",
    "leave_project",
}
BATCH_WRITES = {
    "create_task",
    "create_routine",
    "assign_task",
    "save_inspection",
    "save_site_note",
    "save_materials",
}
READ_ACTIONS = {
    "list_tasks",
    "list_inspections",
    "list_routines",
    "search_project_records",
    "get_project_summary",
    "get_project_context",
}
APPOINTMENT_ACCOMPANIMENT_STAGES = {
    "inspection_accompaniment_offer",
    "inspection_accompaniment_assign",
    "inspection_accompaniment_member",
    "inspection_accompaniment_invite_offer",
}


class WelcomePrompt(str):
    """One stored response delivered as two consecutive chat messages."""

    def __new__(cls, intro, menu):
        value = super().__new__(cls, intro + "\n\n" + menu)
        value.intro, value.menu = intro, menu
        return value


def phone_number(value):
    if not re.fullmatch(r"\+?[1-9][0-9]{7,14}", value):
        raise ValueError("Use an international phone number with 8–15 digits")
    return "+" + value.lstrip("+")


def confirmation_answer(text, state):
    answer = normalize(text).rstrip(".!?")
    if state.get("pending", {}).get("name") == "create_task" and answer in {
        "guardar", "save", "guardar tarea", "guardar la tarea", "save task", "save the task",
        "confirmar tarea", "confirmar la tarea", "confirm task", "confirm the task",
    }:
        return "si"
    if state.get("pending") or state.get("stage") in {
        "create_consent", "join_consent", "add_recipient_consent",
        "inspection_material_confirmation", "scheduled_confirm", "scheduled_cancel_confirm", "rename_recipient_confirm",
        "inspection_accompaniment_offer", "inspection_accompaniment_assign",
        "inspection_accompaniment_invite_offer",
        "crisis_location_confirm",
    }:
        return {"1": "si", "2": "cancelar"}.get(answer, answer)
    return answer


def detect_language(text, default="en"):
    t = normalize(text)
    if re.search(
        r"\b(hello|hi|create|join|project|my|inspection|summary|yes|invite|already|pending|leave|english)\b",
        t,
    ):
        return "en"
    if re.search(r"\b(hola|crear|crea|proyecto|unirme|cita|resumen|si|invitar|pendiente|espanol|tengo|ubicacion)\b|\bno (?:puedo|puede) respirar\b", t):
        return "es"
    return default


def is_inspection_time_clarification(clarification):
    if not clarification:
        return False
    if clarification.get("missing_inspection"):
        return False
    if clarification.get("name") == "inspection_time":
        return True
    arguments = clarification.get("arguments")
    question = normalize(
        arguments.get("question", "") if isinstance(arguments, dict) else ""
    )
    source = normalize(clarification.get("text", ""))
    return bool(
        re.search(r"\b(?:cita|inspection)\b", source)
        and re.search(r"\b(?:hora|time)\b", question)
        and not re.search(r"acompan|acomp|accompany", source)
    )


def no_inspection_time_answer(text):
    answer = normalize(text).strip(" .!?")
    return answer == "no" or bool(
        re.search(
            r"\b(?:sin hora|no (?:tiene|hay) (?:una )?hora|"
            r"no le dieron hora|no me dieron hora|hora por confirmar|"
            r"todavia no (?:tiene|se sabe) (?:una )?hora|"
            r"aun no (?:tiene|se sabe) (?:una )?hora|"
            r"no time(?: yet| assigned)?|time not set|time hasnt been set|"
            r"doesnt have a time|does not have a time|time is unknown|"
            r"not sure (?:of the )?time|dont know the time)\b",
            answer,
        )
    )


def complete_accompaniment_followup(actions, text, previous, service, language):
    """Carry a promised accompaniment task into an LLM-interpreted inspection save."""
    if not previous or previous.get("name") != "clarify":
        return actions
    question = previous.get("arguments", {}).get("question", "")
    if not re.search(r"arrange accompaniment|coordinar.{0,30}acompa", normalize(question)):
        return actions
    if any(action["name"] == "create_task" for action in actions):
        return actions
    inspection = next(
        (action for action in actions if action["name"] == "save_inspection"), None
    )
    if not inspection or not inspection["arguments"].get("date_time"):
        return actions
    recipient_ref = (
        inspection["arguments"].get("worksite")
        or service.mentioned_worksite(text)
    )
    if not recipient_ref:
        return actions
    recipient = service.resolve_worksite(recipient_ref)
    due_date = datetime.fromisoformat(inspection["arguments"]["date_time"]).date().isoformat()
    title = inspection["arguments"]["title"]
    if language == "es":
        specialty = re.match(r"cita de (.+)", normalize(title))
        description = (
            f"Acompañar a {recipient['name']} a la cita de {specialty.group(1)}"
            if specialty else f"Acompañar a {recipient['name']} a {title}"
        )
    else:
        description = f"Accompany {recipient['name']} to {title}"
    actions.append(validate_action("create_task", {
        "description": description,
        "assignee": None,
        "due_date": due_date,
        "worksite": recipient["id"],
    }))
    return actions


def complete_explicit_material_note(actions, text, service):
    """Preserve an explicit material note if the LLM only captured a structured field."""
    if not any(action["name"] == "save_materials" for action in actions):
        return actions
    if any(action["name"] == "save_site_note" for action in actions):
        return actions
    match = re.search(
        r"\b(?:note that|anota que)\s+([^.!?]+)", text, re.IGNORECASE
    )
    if not match:
        return actions
    content = match.group(1).strip(" ,;:")
    if not 3 <= len(content) <= 1500:
        return actions
    material = next(action for action in actions if action["name"] == "save_materials")
    recipient_ref = (
        material["arguments"].get("worksite")
        or service.mentioned_worksite(text)
    )
    actions.append(validate_action("save_site_note", {
        "content": content,
        "category": "material",
        "worksite": recipient_ref,
    }))
    return actions


def correct_explicit_inspection_times(actions, text, timezone_name):
    """Keep explicit wall-clock times in the project's timezone when the LLM uses UTC."""
    normalized = normalize(text)
    months = (
        "enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|"
        "octubre|noviembre|diciembre|january|february|march|april|may|june|"
        "july|august|september|october|november|december"
    )
    date_pattern = re.compile(
        rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|"
        rf"\b\d{{1,2}}\s+de\s+(?:{months})(?:\s+de\s+\d{{4}})?\b|"
        rf"\b(?:{months})\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,\s*\d{{4}})?\b"
    )
    date_matches = list(date_pattern.finditer(normalized))
    explicit_times = {}
    for index, match in enumerate(date_matches):
        end = date_matches[index + 1].start() if index + 1 < len(date_matches) else len(normalized)
        time_match = re.search(
            r"\b(?:at|a\s+las)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
            normalized[match.end():end],
        )
        if not time_match:
            continue
        hour = int(time_match.group(1))
        minute = int(time_match.group(2) or 0)
        meridiem = time_match.group(3)
        if minute > 59 or (meridiem and not 1 <= hour <= 12) or (not meridiem and hour > 23):
            continue
        if meridiem:
            hour = hour % 12 + (12 if meridiem == "pm" else 0)
        day = resolve_inspection_date(match.group(0), timezone_name)
        if day:
            explicit_times[day] = (hour, minute)
    if not explicit_times:
        return actions
    for action in actions:
        if action["name"] != "save_inspection" or not action["arguments"].get("date_time"):
            continue
        proposed = datetime.fromisoformat(action["arguments"]["date_time"])
        if proposed.tzinfo is None:
            continue
        local = proposed.astimezone(ZoneInfo(timezone_name))
        expected = explicit_times.get(local.date().isoformat())
        if expected and (local.hour, local.minute) != expected:
            action["arguments"]["date_time"] = datetime(
                local.year, local.month, local.day, *expected,
                tzinfo=ZoneInfo(timezone_name),
            ).isoformat()
    return actions


class ConversationEngine:
    def __init__(self, db, interpreter, settings, researcher=None):
        self.db, self.interpreter, self.settings = db, interpreter, settings
        self.researcher = researcher or (GeminiResearcher(settings) if settings.research_enabled else None)

    @staticmethod
    def access_scope(c, phone):
        row = c.execute(
            "SELECT m.project_id,m.user_id,m.joined_at FROM memberships m "
            "JOIN users u ON u.id=m.user_id WHERE u.phone_number=?", (phone,)
        ).fetchone()
        return (row["project_id"], row["user_id"], row["joined_at"]) if row else None

    def handle(self, phone, text, external_id, channel="simulator"):
        phone = phone_number(phone)
        if not 0 < len(text.strip()) <= 4000:
            raise ValueError("Messages must contain 1–4000 characters")
        with self.db.transaction() as c:
            scope = self.access_scope(c, phone)
            existing = c.execute(
                "SELECT * FROM messages WHERE channel=? AND external_id=?", (channel, external_id)
            ).fetchone()
            if existing and (existing["phone_number"] != phone or existing["body"] != text):
                raise ValueError("Message ID already used for different content")
            if existing and existing["response"] is not None:
                old_scope = (existing["access_project_id"], existing["access_user_id"], existing["access_joined_at"])
                if not existing["access_checked"] or (old_scope[0] and old_scope != scope):
                    return "Access changed; please send a new message. / El acceso cambió; envía un mensaje nuevo."
                return existing["response"]
            if not existing:
                c.execute(
                    "INSERT INTO messages (channel,external_id,phone_number,body,received_at) VALUES (?,?,?,?,?)",
                    (channel, external_id, phone, text, now()),
                )
            message = c.execute(
                "SELECT id FROM messages WHERE channel=? AND external_id=?", (channel, external_id)
            ).fetchone()
            response = self._respond(
                c, phone, text.strip(), message["id"], channel,
                demo=channel == "simulator" and external_id.startswith("demo:"),
            )
            if not isinstance(response, ResearchJob):
                paused = c.execute(
                    "SELECT s.state_json,u.language FROM conversation_states s "
                    "JOIN users u ON u.id=s.user_id WHERE u.phone_number=?",
                    (phone,),
                ).fetchone()
                paused_state = json.loads(paused["state_json"]) if paused else {}
                if paused_state.get("pending_suspended") and not re.search(
                    r"sigue en pausa|is paused", str(response), re.I
                ):
                    pending = paused_state.get("pending", {})
                    description = pending.get("arguments", {}).get("description", "la tarea pendiente")
                    note = (
                        f"\n\nLa tarea «{description}» sigue en pausa. Puedes decir «retomar tarea» para revisarla o «guardar la tarea» para confirmarla."
                        if paused["language"] == "es"
                        else f"\n\nThe task “{description}” is paused. Say “resume task” to review it or “save the task” to confirm it."
                    )
                    if isinstance(response, ChoicePrompt):
                        fallback = str(response)[len(response.body):].strip() or None
                        response = ChoicePrompt(response.body + note, response.labels, fallback)
                    elif isinstance(response, MessageSequence):
                        response = MessageSequence((*response.messages[:-1], response.messages[-1] + note))
                    else:
                        response = str(response) + note
            scope = scope or self.access_scope(c, phone)
            if not isinstance(response, ResearchJob):
                return self.store_response(c, phone, message["id"], response, channel, scope)
        # Public web requests must not hold SQLite's writer lock while waiting on Google.
        job = response
        try:
            result = self.researcher.research(job.query, job.language, job.topic)
        except ResearchError:
            result = None
        with self.db.transaction() as c:
            existing = c.execute("SELECT id,response FROM messages WHERE channel=? AND external_id=?", (channel, external_id)).fetchone()
            if existing["response"] is not None:
                if scope and self.access_scope(c, phone) != scope:
                    return "Access changed; please send a new message. / El acceso cambió; envía un mensaje nuevo."
                return existing["response"]
            if scope and self.access_scope(c, phone) != scope:
                return self.store_response(c, phone, existing["id"],
                    "Access changed; please send a new message. / El acceso cambió; envía un mensaje nuevo.", channel)
            sections = list(job.sections)
            if result is None:
                sections.append(research_unavailable_message(job.topic, job.language))
            else:
                token = uid()
                c.execute("DELETE FROM research_pages WHERE expires_at<=?", (now(),))
                c.execute("INSERT INTO research_pages VALUES (?,?,?,?,?,?)", (
                    token, result.answer, json.dumps(result.sources), result.suggestions_html,
                    now(), (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
                ))
                sections.append(("Información externa: abre la respuesta breve con fuentes y fecha de consulta:\n" if job.language == "es" else "External information: open the brief answer with sources and the checked date:\n") + self.settings.public_base_url + "/research/" + token)
            return self.store_response(c, phone, existing["id"], "\n\n".join(sections), channel, scope)

    def store_response(self, c, phone, message_id, response, channel, scope=None):
        access = scope or (None, None, None)
        c.execute("UPDATE messages SET response=?,access_project_id=?,access_user_id=?,access_joined_at=?,access_checked=1 WHERE id=?", (response, *access, message_id))
        if channel == "simulator" and isinstance(response, ChoicePrompt):
            row = c.execute("SELECT external_id FROM messages WHERE id=?", (message_id,)).fetchone()
            if row["external_id"].startswith("web:"):
                self.reply_buttons(c, phone, response)
        if channel == "whatsapp":
            buttons = self.reply_buttons(c, phone, response)
            body = response.body if isinstance(response, ChoicePrompt) and buttons else response
            if isinstance(response, WelcomePrompt):
                intro_id = c.execute(
                    "INSERT INTO messages (channel,external_id,phone_number,body,response,received_at) VALUES ('simulator',?,?, '[welcome]', '[sent]',?) RETURNING id",
                    ("welcome:" + str(message_id), phone, now()),
                ).fetchone()["id"]
                c.execute("INSERT INTO outbox (message_id,phone_number,body,next_attempt) VALUES (?,?,?,0)",
                          (intro_id, phone, response.intro))
                body = response.menu
            if isinstance(response, MessageSequence):
                for sequence, message_body in enumerate(response.messages):
                    c.execute(
                        "INSERT OR IGNORE INTO outbox "
                        "(message_id,phone_number,body,buttons_json,access_project_id,"
                        "access_user_id,access_joined_at,sequence) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (
                            message_id,
                            phone,
                            message_body,
                            json.dumps(buttons if sequence == len(response.messages) - 1 else [], ensure_ascii=False),
                            *access,
                            sequence,
                        ),
                    )
            else:
                c.execute(
                    "INSERT OR IGNORE INTO outbox (message_id,phone_number,body,buttons_json,access_project_id,access_user_id,access_joined_at) VALUES (?,?,?,?,?,?,?)",
                    (message_id, phone, body, json.dumps(buttons, ensure_ascii=False), *access),
                )
        return response

    @staticmethod
    def reply_buttons(c, phone, response):
        # Select from persisted conversation state, never from model-generated labels.
        if isinstance(response, ChoicePrompt):
            if not response.labels or len(response.body) > 1024:
                return []
        elif "\n1." not in response or "\n2." not in response:
            return []
        row = c.execute(
            "SELECT s.*, u.language FROM conversation_states s JOIN users u ON u.id=s.user_id "
            "WHERE u.phone_number=?", (phone,),
        ).fetchone()
        if not row:
            return []
        state = json.loads(row["state_json"])
        es = row["language"] == "es"
        if isinstance(response, ChoicePrompt):
            choices = response.labels
        elif state.get("pending"):
            labels = ("Confirmar", "Cancelar") if es else ("Confirm", "Cancel")
        elif state.get("stage") in {"create_consent", "join_consent", "add_recipient_consent"}:
            labels = ("Sí, acepto", "Cancelar") if es else ("Yes, I accept", "Cancel")
        elif state.get("stage") == "inspection_accompaniment_member":
            return []
        elif state.get("stage") in APPOINTMENT_ACCOMPANIMENT_STAGES:
            if state["stage"] == "inspection_accompaniment_assign":
                labels = ("Elegir a alguien", "Preguntar a todos") if es else ("Choose someone", "Ask everyone")
            elif state["stage"] == "inspection_accompaniment_invite_offer":
                labels = ("Sí, invitar", "No") if es else ("Yes, invite", "No")
            else:
                labels = ("Sí", "No") if es else ("Yes", "No")
        elif state.get("stage") in {
            "inspection_material_confirmation", "scheduled_confirm",
            "scheduled_cancel_confirm", "rename_recipient_confirm",
            "crisis_location_confirm",
        }:
            labels = ("Confirmar", "Cancelar") if es else ("Confirm", "Cancel")
        elif state.get("stage") == "choice":
            labels = (
                ("Crear proyecto", "Unirme")
                if es
                else ("Create project", "Join project")
            )
        elif state.get("stage") == "role":
            labels = ("Persona mayor", "Familiar") if es else ("Worksite", "Project member")
        else:
            return []
        if not isinstance(response, ChoicePrompt):
            choices = tuple((str(number), label) for number, label in enumerate(labels, 1))
            if state.get("stage") == "choice" and not state.get("pending"):
                choices += (("4", "Idioma / Language"),)
        # Bind each set to its exact prompt so an old tap cannot confirm a new action.
        state["button_token"] = uid()
        state["button_slots"] = [slot for slot, _ in choices]
        c.execute(
            "UPDATE conversation_states SET state_json=?,updated_at=? WHERE user_id=?",
            (json.dumps(state, ensure_ascii=False), now(), row["user_id"]),
        )
        return [
            {"id": f"fieldops:{state['button_token']}:{number}", "title": label}
            for number, label in choices
        ]

    def _respond(self, c, phone, text, message_id=None, channel="simulator", demo=False):
        user = c.execute("SELECT * FROM users WHERE phone_number=?", (phone,)).fetchone()
        if not user:
            actor = uid()
            c.execute(
                "INSERT INTO users (id,phone_number,language,created_at) VALUES (?,?,?,?)",
                (actor, phone, detect_language(text, self.settings.default_language), now()),
            )
            user = c.execute("SELECT * FROM users WHERE id=?", (actor,)).fetchone()
        lang = user["language"] if user["language_selected"] else detect_language(text, user["language"])
        c.execute("UPDATE users SET language=? WHERE id=?", (lang, user["id"]))

        def say(es, en):
            return es if lang == "es" else en

        actor = user["id"]
        row = c.execute("SELECT state_json FROM conversation_states WHERE user_id=?", (actor,)).fetchone()
        state = json.loads(row["state_json"]) if row else {}
        if text.startswith("fieldops:"):
            button = re.fullmatch(r"fieldops:([a-f0-9]{32}):([1-4])", text)
            if not button or button[1] != state.get("button_token") or button[2] not in state.get("button_slots", ["1", "2"]):
                return say(
                    "Ese botón pertenece a un paso anterior o ya no está disponible. Responde a la última pregunta o escribe «ayuda».",
                    "That button belongs to an earlier step or is no longer available. Answer the latest question or type 'help'.",
                )
            text = button[2]
            if state.get("language_picker"):
                text = {"1": "English", "2": "Español"}.get(text, text)
            elif text == "4":
                text = "language"
        t = confirmation_answer(text, state)
        clarification = state.get("clarification")
        inspection_time_question = is_inspection_time_clarification(clarification)
        service = ProjectService(c, actor, demo=demo)
        saved_state = dict(state)

        def save(value, discard_all=False):
            nonlocal saved_state
            # A new state invalidates buttons from the previous prompt. If the new
            # response has buttons, store_response binds a fresh token afterwards.
            value = {key: item for key, item in value.items() if key not in {"button_token", "button_slots"}}
            active = saved_state.get("pending")
            parked = saved_state.get("paused_pending")
            if not discard_all:
                if active and saved_state.get("pending_suspended"):
                    if "pending" not in value:
                        value.update({
                            "pending": active,
                            "expires_at": saved_state.get("expires_at"),
                            "pending_suspended": True,
                        })
                        if parked:
                            value["paused_pending"] = parked
                            value["paused_expires_at"] = saved_state.get("paused_expires_at")
                    elif value["pending"] != active and not parked:
                        value["paused_pending"] = active
                        value["paused_expires_at"] = saved_state.get("expires_at")
                    elif value["pending"] == active and parked:
                        value.setdefault("paused_pending", parked)
                        value.setdefault("paused_expires_at", saved_state.get("paused_expires_at"))
                elif parked and "pending" not in value:
                    value.update({
                        "pending": parked,
                        "expires_at": saved_state.get("paused_expires_at"),
                        "pending_suspended": True,
                    })
            saved_state = dict(value)
            c.execute(
                "INSERT INTO conversation_states VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET state_json=excluded.state_json,updated_at=excluded.updated_at",
                (actor, json.dumps(value, ensure_ascii=False), now()),
            )

        def save_after_read():
            value = {"last_task": state["last_task"]} if state.get("last_task") else {}
            if state.get("pending_suspended") and state.get("pending"):
                value.update({
                    "pending": state["pending"],
                    "expires_at": state["expires_at"],
                    "pending_suspended": True,
                })
                if state.get("paused_pending"):
                    value["paused_pending"] = state["paused_pending"]
                    value["paused_expires_at"] = state.get("paused_expires_at")
            save(value)

        def discard_interrupted_proposal():
            # A crisis supersedes an uncommitted proposal. Keep unrelated
            # onboarding progress, but never let a bare follow-up confirmation
            # revive intent from the conversation history after state is cleared.
            should_discard = state.get("pending") or state.get("clarification") or state.get("stage") in {
                "create_consent", "join_consent", "add_recipient_consent",
                "inspection_material_confirmation", "scheduled_confirm",
                "scheduled_cancel_confirm", "rename_recipient_confirm",
                "crisis_location_confirm",
                *APPOINTMENT_ACCOMPANIMENT_STAGES,
            }
            retained = {} if should_discard else dict(state)
            retained["interrupted_confirmation"] = True
            save(retained, discard_all=True)

        def with_emergency_location(message):
            saved = c.execute("SELECT region FROM user_crisis_locations WHERE user_id=?", (actor,)).fetchone()
            region = crisis_region(text, saved["region"] if saved else None)
            extra = emergency_destination(region, lang)
            return message + (" " + extra if extra else "")

        # This guard runs before onboarding and while a confirmation is pending.
        location_requested, new_region = location_command(text)
        if re.search(
            r"no puedo respirar|no puede respirar|no respira|dolor (fuerte )?en el pecho|inconsciente|can't breathe|cannot breathe|not breathing|chest pain|unconscious",
            t,
        ) or (not location_requested and re.search(r"\b(?:emergencia|emergency)\b", t)) or site_hazard_detected(text):
            discard_interrupted_proposal()
            return with_emergency_location(self.safety("emergency", lang))
        if re.search(
            r"\b(?:suicid\w*|quiero morir|hacerme dano|quitarme la vida|"
            r"kill(?:ing)? myself|hurt(?:ing)? myself|end(?:ing)? my life|"
            r"i am thinking (?:about |of )?(?:hurting|killing) myself|"
            r"i(?:'m| am) thinking (?:about |of )?ending my life)\b", t
        ):
            discard_interrupted_proposal()
            return with_emergency_location(say("Siento que estés pasando por esto. Busca ahora a alguien de confianza y dile cómo te sientes. Si podrías hacerte daño o estás en peligro inmediato, llama a los servicios de emergencia de tu localidad o ve a urgencias. No esperes una respuesta de FieldOps.", "I'm sorry you're going through this. Please tell someone you trust how you feel now. If you might hurt yourself or are in immediate danger, contact local emergency services or go to emergency operations. Don't wait for FieldOps."))
        if re.search(r"\b(?:se cayo|se ha caido|sufrio una caida|fell down|has fallen)\b", t):
            discard_interrupted_proposal()
            return with_emergency_location(say(
                "Si está inconsciente, no respira, tiene dolor intenso o sospechas una lesión grave, llama de inmediato a emergencias. Busca valoración médica y no la muevas si sospechas una lesión grave. Cuando esté atendida, puedes pedirme que registre la novedad.",
                "If the person is unconscious, not breathing, in severe pain, or may be seriously injured, call emergency services immediately. Seek site-safety assessment and do not move them if you suspect a serious injury. Once they are operationsd for, you can ask me to record what happened.",
            ))
        if coercive_confinement_request(text):
            # A later “yes” must never confirm an unrelated proposal after this boundary.
            discard_interrupted_proposal()
            return self.safety("ethical_boundary", lang)
        if state.pop("interrupted_confirmation", False):
            save(state, discard_all=True)
            if t in YES:
                return say(
                    "No tienes una acción pendiente de confirmar. Si todavía necesitas esa tarea, descríbela de nuevo.",
                    "There is no action waiting for confirmation. If you still need that task, describe it again.",
                )
        greeting = t.strip(" \t.,!?¡¿")
        if (
            greeting in {
                "hi", "hello", "hey", "good morning", "good afternoon", "good evening",
                "hola", "buen dia", "buenos dias", "buenas tardes", "buenas noches",
            }
            and not state.get("stage")
            and not state.get("pending")
            and not state.get("clarification")
            and not state.get("language_picker")
            and c.execute("SELECT 1 FROM memberships WHERE user_id=?", (actor,)).fetchone()
        ):
            return say("¡Hola! ¿En qué te ayudo hoy?", "Hi! What can I help with today?")
        if state.get("stage") == "crisis_location_confirm":
            previous_state = state.get("previous_state", {})
            expires = datetime.fromisoformat(state["expires_at"])
            if expires <= datetime.now(timezone.utc):
                save(previous_state)
                return say("La confirmación de ubicación expiró. Solicita el cambio de nuevo.", "The location confirmation expired. Please request the change again.")
            if t in NO:
                save(previous_state)
                return say("Cancelé el cambio de ubicación.", "I cancelled the location change.")
            if t in YES:
                region = state.get("region")
                if region is None:
                    c.execute("DELETE FROM user_crisis_locations WHERE user_id=?", (actor,))
                elif region in {"us", "bogota"}:
                    c.execute("INSERT INTO user_crisis_locations VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET region=excluded.region,updated_at=excluded.updated_at", (actor, region, now()))
                else:
                    save(previous_state)
                    return say("No pude guardar esa ubicación. Solicita el cambio de nuevo.", "I couldn't save that location. Please request the change again.")
                save(previous_state)
                return say("Guardé tu ubicación de emergencia." if region else "Eliminé tu ubicación de emergencia.", "I saved your emergency location." if region else "I removed your emergency location.")
            return say("Responde sí para confirmar el cambio de ubicación o cancelar para descartarlo.", "Reply yes to confirm the location change or cancel to discard it.")
        if location_requested:
            if state.get("pending") or state.get("clarification") or state.get("language_picker") or state.get("stage") not in {None, "choice"}:
                return say("Termina o cancela el paso actual antes de cambiar tu ubicación.", "Finish or cancel the current step before changing your location.")
            if new_region == "unsupported":
                return say("Por ahora solo puedo guardar Bogotá o Estados Unidos como ubicación de emergencia.", "For now I can save only Bogotá or the United States as an emergency location.")
            save({"stage": "crisis_location_confirm", "region": new_region,
                  "previous_state": {key: value for key, value in state.items() if key not in {"button_token", "button_slots"}},
                  "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()})
            region_name = "Bogotá" if new_region == "bogota" else "Estados Unidos" if new_region == "us" else None
            return say(f"¿Confirmas guardar {region_name} como tu ubicación de emergencia? Responde sí o cancelar." if region_name else "¿Confirmas eliminar tu ubicación de emergencia? Responde sí o cancelar.", f"Confirm saving {'Bogotá' if new_region == 'bogota' else 'the United States'} as your emergency location? Reply yes or cancel." if new_region else "Confirm removing your emergency location? Reply yes or cancel.")
        if re.search(r"\b(cita|inspection)\b", t):
            for candidate in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text):
                try:
                    date.fromisoformat(candidate)
                except ValueError:
                    return say("Esa fecha no existe. Indica una fecha válida para la cita.",
                               "That date does not exist. Provide a valid inspection date.")
            months = {name: index for index, name in enumerate(("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"), 1)}
            for match in re.finditer(r"\b(\d{1,2})\s+de\s+(" + "|".join(months) + r")(?:\s+de\s+(\d{4}))?\b", t):
                try:
                    date(int(match[3] or 2000), months[match[2]], int(match[1]))
                except ValueError:
                    return say("Esa fecha no existe. Indica una fecha válida para la cita.",
                               "That date does not exist. Provide a valid inspection date.")
        pending = state.get("pending")
        if pending:
            incoming = normalize(text).strip(" .!?")
            draft_read = t in {"resumen", "summary", "mis pendientes", "my pending tasks"}
            explicit_confirm = incoming in {
                "guardar tarea", "guardar la tarea", "save task", "save the task",
                "confirmar tarea", "confirmar la tarea", "confirm task", "confirm the task",
            }
            resume_pending = incoming in {
                "retomar tarea", "retomar la tarea", "volver a la tarea",
                "retomar task", "resume task", "resume the task",
            }
            if state.get("pending_suspended"):
                if explicit_confirm:
                    expires_at = state.get("expires_at")
                    if expires_at and datetime.fromisoformat(expires_at) <= datetime.now(timezone.utc):
                        state.pop("pending_suspended", None)
                        state["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
                        save(state)
                        return self.preview(pending, service, lang)
                    state.pop("pending_suspended", None)
                    save(state)
                    t = "si"
                elif resume_pending:
                    state.pop("pending_suspended", None)
                    state["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
                    save(state)
                    return self.preview(pending, service, lang)
                elif t in YES and not state.get("language_picker"):
                    description = pending.get("arguments", {}).get("description", "la tarea pendiente")
                    return say(
                        f"La propuesta de «{description}» sigue en pausa. Para guardarla escribe «guardar la tarea»; para retomarla sin confirmar, di «retomar tarea». También puedes cancelarla.",
                        f"The proposal for “{description}” is paused. Type “save the task” to confirm it, or “resume task” to review it first. You can also cancel it.",
                    )
                elif pending["name"] == "create_task" and not draft_read:
                    revised = self.revise_task(text, t, state, service, lang, save)
                    if revised is not None:
                        return revised
            else:
                if pending["name"] == "create_task" and not draft_read:
                    revised = self.revise_task(text, t, state, service, lang, save)
                    if revised is not None:
                        return revised
                if state.get("editing_task") and t in YES:
                    return self.revise_task("cambiar", "cambiar", state, service, lang, save)
                if t not in YES and t not in NO and not draft_read:
                    # Anything other than an explicit confirmation, cancellation,
                    # or recognized edit is a new turn. Route it normally and
                    # keep this draft parked for a later, unambiguous return.
                    state["pending_suspended"] = True
                    save(state)
        topic = operations_topic(text)
        if topic and (not self.settings.research_enabled or topic == "material_safety"):
            return operations_guidance(topic, lang)
        if state.get("language_picker") and t in NO:
            state.pop("language_picker")
            state.pop("button_token", None)
            state.pop("button_slots", None)
            save(state)
            return say("Conservé tu idioma.", "I kept your current language.")
        if t in {"language", "idioma", "change language", "cambiar idioma"} or (
            state.get("language_picker") and t not in {"english", "espanol"}
        ):
            save({**state, "language_picker": True, "button_token": None})
            return ChoicePrompt(
                "Select your language / Elige tu idioma",
                (("1", "English"), ("2", "Español")),
                "Type English or Español / Escribe English o Español.",
            )
        if t in {"english", "espanol"}:
            lang = "en" if t == "english" else "es"
            c.execute("UPDATE users SET language=?,language_selected=1 WHERE id=?", (lang, actor))
            state.pop("language_picker", None)
            state.pop("pending_suspended", None)
            state.pop("button_token", None)
            state.pop("button_slots", None)
            if state.get("stage") in {None, "choice"} and not state.get("pending") and not state.get("clarification"):
                if not c.execute("SELECT 1 FROM memberships WHERE user_id=?", (actor,)).fetchone():
                    return self.onboarding(c, user, "Hello" if lang == "en" else "Hola", {}, service, save, say)
            save(state)
            if state.get("stage") == "required_worksite_profile":
                recipient = service.resolve_worksite(state["worksite_id"])
                return self.required_profile_prompt(state["field"], recipient["name"], lang, self.is_self_recipient(service, recipient["id"]))
            return say("Listo, seguimos en español.", "All set. We'll continue in English.")
        if t in {"ayuda", "help"}:
            return say(
                "Soy FieldOps. Puedo ayudarte a organizar citas, guardar notas y repartir tareas entre del equipoes. También puedo resumir lo pendiente y enviar un recordatorio si lo confirmas. Prueba «mis pendientes» o «resumen». Para invitar a un del equipo a colaborar, di «invitar»; te daré un código. Para indicar tu ubicación de emergencia, escribe «guarda mi ubicación en Bogotá». Usa solo datos ficticios. Di «cancelar» para salir de un paso.",
                "I'm FieldOps. I can help organize inspections, save notes, share tasks among relatives, and summarize what's coming up. I can also send a project reminder after you confirm it. Try 'my pending tasks' or 'summary'. To invite a relative to help, say 'invite' and I'll give you a code. To set an emergency location, type 'save my location as Bogotá'. Use fictional data only. Say 'cancel' to stop a step.",
            )
        if state.get("stage") == "required_worksite_profile":
            try:
                return self.project_setup(text, state, service, save, say, lang)
            except DomainError as exc:
                return exc.es if lang == "es" else exc.en
        if (
            not state.get("pending")
            and not state.get("stage")
            and not state.get("clarification")
            and c.execute("SELECT 1 FROM memberships WHERE user_id=?", (actor,)).fetchone()
            and self.is_task_offer_reply(t, state)
        ):
            reply = self.respond_to_task_offer(
                service, t, state, message_id, lang, save, say
            )
            if reply is not None:
                return reply
        if t in NO and not (
            (t == "no" and state.get("stage") == "worksite_guidance" and state.get("step") == "constraints")
            or (t == "no" and inspection_time_question)
            or state.get("stage") in APPOINTMENT_ACCOMPANIMENT_STAGES
        ):
            save({}, discard_all=True)
            return say("Cancelado. ¿En qué te ayudo?", "Cancelled. How can I help?")
        if state.get("stage") == "worksite_guidance":
            # A new question or explicit task should remain a normal conversation turn.
            if "?" in text or re.match(r"^(?:invitar|invite|resumen|summary|crear|create|agendar|schedule|recordar|remind|guardar|save)\b", t):
                save({})
            else:
                try:
                    return self.continue_worksite_guidance(text, state, service, save, say, lang)
                except DomainError as exc:
                    save({})
                    return exc.es if lang == "es" else exc.en
        if state.get("pending") and not state.get("pending_suspended"):
            if datetime.fromisoformat(state["expires_at"]) <= datetime.now(timezone.utc):
                save({})
                return say(
                    "La confirmación expiró. Envía tu solicitud de nuevo.",
                    "The confirmation expired. Send your request again.",
                )
            pending = state["pending"]
            draft_read = t in {"resumen", "summary", "mis pendientes", "my pending tasks"}
            if pending["name"] == "create_task" and not draft_read:
                try:
                    revised = self.revise_task(text, t, state, service, lang, save)
                    if revised is not None:
                        return revised
                except DomainError as exc:
                    return exc.es if lang == "es" else exc.en
            try:
                if draft_read:
                    action = "get_project_summary" if t in {"resumen", "summary"} else "list_tasks"
                    result = self.read(action, {"assignee": "me"} if action == "list_tasks" else {}, service, lang)
                    return ChoicePrompt(result + say("\n\nTu propuesta sigue pendiente. Puedes confirmarla o cancelarla.", "\n\nYour draft is still open. You can confirm or cancel it."), ())
                if t not in YES and pending["name"] in {"create_task", "assign_task", "update_task_status"}:
                    return self.preview(pending, service, lang)
            except DomainError as exc:
                save({})
                return exc.es if lang == "es" else exc.en
            if t not in YES:
                return say(
                    "Tienes una acción pendiente.\n1. Confirmar (sí)\n2. Cancelar\nPuedes responder con el número o con palabras.",
                    "An action is awaiting confirmation.\n1. Confirm (yes)\n2. Cancel\nReply with a number or words.",
                )
            try:
                if pending["name"] == "batch":
                    return self.confirm_batch(
                        c, pending, service, message_id, channel, lang, save, say
                    )
                # Revalidate persisted data, then retain only the backend-created version snapshot.
                checked = validate_action(pending["name"], pending["arguments"])
                for key in (
                    "expected_status",
                    "expected_assigned_to",
                    "expected_project_id",
                    "expected_member_id",
                    "expected_recipients",
                    "expected_task_recipients",
                    "expected_inspection",
                    "expected_task",
                    "expected_note",
                    "expected_reminder",
                    "expected_routine",
                    "expected_enabled",
                    "expected_materials",
                    "source_text",
                    "expected_project_id",
                    "default_notification_user",
                    "first_at_utc",
                ):
                    if key in pending:
                        checked[key] = pending[key]
                if pending["name"] == "send_project_reminder":
                    count = service.queue_project_reminder(checked, message_id, channel == "whatsapp")
                    save({})
                    if demo:
                        return say(
                            f"Listo. Guardé el recordatorio en el chat de {count} del equipoes.",
                            f"Done. I saved the reminder in {count} project members’ demo chats.",
                        )
                    if channel != "whatsapp":
                        return say(f"Simulación: recordatorio para {count} del equipoes. No se enviaron mensajes por WhatsApp.", f"Simulation: reminder for {count} relatives. No WhatsApp messages were sent.")
                    return say(
                        f"Recordatorio en cola para {count} del equipoes. Puede demorarse o fallar; si la conversación no está activa, esperará hasta que vuelvan a escribir a FieldOps.",
                        f"Reminder queued for {count} relatives. Delivery can be delayed or fail; if their conversation is inactive, it will wait until they message FieldOps again.",
                    )
                if pending["name"] == "send_member_message":
                    recipient = service.queue_member_message(
                        checked, message_id, channel == "whatsapp"
                    )
                    save({})
                    if demo:
                        return say(
                            f"Listo. Guardé el mensaje en el chat de {recipient['name'] }.",
                            f"Done. I saved the message in {recipient['name']}'s demo chat.",
                        )
                    if channel != "whatsapp":
                        return say(
                            f"Simulación: el mensaje para {recipient['name']} está listo. No se envió por WhatsApp.",
                            f"Simulation: the message for {recipient['name']} is ready. It wasn't sent on WhatsApp.",
                        )
                    return say(
                        f"Mensaje en cola para {recipient['name']}. Puede demorarse hasta que vuelva a escribir a FieldOps.",
                        f"Message queued for {recipient['name']}. It may wait until they message FieldOps again.",
                    )
                if pending["name"] in {"create_task", "assign_task"}:
                    c.execute("SAVEPOINT confirmed_task")
                    try:
                        result = service.execute(checked)
                        notified = service.queue_task_notifications(
                            [{
                                "task_id": result,
                                "expected_project_id": checked["expected_project_id"],
                                "expected_task_recipients": checked["expected_task_recipients"],
                                **(
                                    {"offer_to": checked["arguments"].get("offer_to")}
                                    if pending["name"] == "create_task"
                                    else {}
                                ),
                            }],
                            message_id,
                            channel == "whatsapp",
                        )
                    except Exception:
                        c.execute("ROLLBACK TO confirmed_task")
                        c.execute("RELEASE confirmed_task")
                        raise
                    c.execute("RELEASE confirmed_task")
                else:
                    result = service.execute(checked)
                save({"last_task": result} if pending["name"] in {"create_task", "assign_task", "update_task_status"} else {})
                if pending["name"] == "create_invitation":
                    context = service.invitation_context(result)
                    intro = self.invitation_description(context, say)
                    business_phone = self.settings.whatsapp_business_phone_number

                    def invitation_message(es_header, en_header, es_body, en_body):
                        receipt = MessageSequence(
                            (say(es_header, en_header), say(es_body, en_body))
                        )
                        followup = self.invitation_followup(
                            receipt, pending, service, save, say, lang
                        )
                        if isinstance(followup, str) and not isinstance(
                            followup, MessageSequence
                        ):
                            suffix = str(followup)[len(str(receipt)):].strip()
                            if suffix:
                                return MessageSequence((*receipt.messages, suffix))
                        return followup

                    if business_phone:
                        message = say(f"Unirme {result}", f"Join {result}")
                        link = f"https://wa.me/{business_phone}?text={quote(message, safe='')}"
                        return invitation_message(
                            "Reenvía esta invitación a tu del equipo:",
                            "Forward this invitation to your relative:",
                            f"{intro}\nEsta demo usa solo datos ficticios.\n{link}\n\nAbre el enlace y pulsa Enviar: el código ya está escrito. FieldOps te pedirá tu nombre, tu relación con cada persona y tu aceptación antes de ingresar.\n\nCódigo alternativo: {result}\nUn solo uso; expira en 24 horas. Compártelo solo con la persona que quieres invitar.",
                            f"{intro}\nThis demo uses fictional data only.\n{link}\n\nOpen the link and tap Send: the code is already filled in. FieldOps will ask your name, your relationship to each person and your acceptance before joining.\n\nAlternative code: {result}\nSingle use; expires in 24 hours. Share only with the person you intend to invite.",
                        )
                    return self.invitation_followup(
                        say(
                            f"{intro}\nComparte este código: {result}. Un solo uso; expira en 24 horas. La persona debe aceptar compartir información antes de ingresar.",
                            f"{intro}\nShare this code: {result}. Single use; expires in 24 hours. The person must accept information sharing before joining.",
                        ),
                        pending,
                        service,
                        save,
                        say,
                        lang,
                    )
                if pending["name"] == "leave_project":
                    return say(
                        "Saliste de la proyecto y ya no tienes acceso. Tus invitaciones pendientes fueron revocadas.",
                        "You left the project and no longer have access. Your unused invitations were revoked.",
                    )
                if pending["name"] == "update_inspection":
                    return say("Cita actualizada en FieldOps. Confirma el cambio con el prestador de salud.",
                               "Inspection updated in FieldOps. Confirm the change with the operationsoperations provider.")
                if pending["name"] == "cancel_inspection":
                    return say("Cita cancelada en FieldOps. Confirma la cancelación con el prestador de salud.",
                               "Inspection cancelled in FieldOps. Confirm the cancellation with the operationsoperations provider.")
                if pending["name"] in {"create_task", "assign_task", "update_task_status"}:
                    receipt = self.task_receipt(service.resolve_task(result), pending["name"], lang)
                    if pending.get("followup_question"):
                        receipt += "\n\n" + pending["followup_question"]
                    if pending["name"] in {"create_task", "assign_task"} and channel == "whatsapp" and notified:
                        followup = (
                            f" Dejé en cola una pregunta para {notified} del equipo(es). Puede esperar hasta que vuelvan a escribir."
                            if pending["name"] == "create_task" and checked["arguments"].get("assignee") is None
                            else f" Dejé avisos en cola para {notified} del equipo(es). Pueden esperar hasta que vuelvan a escribir."
                        ) if lang == "es" else (
                            f" I queued a question for {notified} project member(s). It may wait until they message again."
                            if pending["name"] == "create_task" and checked["arguments"].get("assignee") is None
                            else f" I queued notices for {notified} project member(s). They may wait until they message again."
                        )
                        receipt += followup
                    inspection_followup = pending.get("inspection_followup")
                    if inspection_followup:
                        if inspection_followup["invite_after"]:
                            save({
                                "stage": "inspection_accompaniment_invite_offer",
                                "worksite_id": inspection_followup["worksite_id"],
                                "skip_materials": inspection_followup.get(
                                    "skip_materials", False
                                ),
                                "no_other_project_members": inspection_followup[
                                    "no_other_project_members"
                                ],
                            })
                            return receipt + "\n\n" + self.inspection_invite_prompt(
                                lang,
                                inspection_followup["no_other_project_members"],
                            )
                        return self.inspection_material_followup(
                            service,
                            inspection_followup["worksite_id"],
                            receipt,
                            save,
                            say,
                            lang,
                            skip_materials=inspection_followup.get(
                                "skip_materials", False
                            ),
                        )
                    return receipt
                if pending["name"] == "save_inspection":
                    worksite = service.resolve_worksite(
                        checked["arguments"].get("worksite")
                    )
                    receipt = (
                        f"Cita guardada: {checked['arguments']['title']}."
                        if lang == "es"
                        else f"Inspection saved: {checked['arguments']['title']}."
                    )
                    return self.inspection_afteroperations_prompt(
                        service,
                        worksite["id"],
                        checked["arguments"]["title"],
                        checked["arguments"].get("date_time"),
                        receipt,
                        save,
                        say,
                        lang,
                    )
                if pending["name"] == "save_materials":
                    names = ", ".join(item["name"] for item in checked["arguments"]["materials"])
                    return say(
                        f"Listo, anoté {names} como información reportada por el proyecto. Confirma los datos con el supervisor o farmacéutico.",
                        f"Saved {names} as project-reported information. Confirm the details with the site supervisor or pharmacist.",
                    )
                return say("Listo, guardé la nota.", "Your note is saved.")
            except DomainError as exc:
                save({})
                return exc.es if lang == "es" else exc.en

        member = c.execute("SELECT * FROM memberships WHERE user_id=?", (actor,)).fetchone()
        if not member:
            try:
                return self.onboarding(c, user, text, state, service, save, say, message_id, channel)
            except DomainError as exc:
                save({})
                return exc.es if lang == "es" else exc.en
        if re.search(r"FAM-[A-F0-9]{12}\b", text.upper()):
            return say(
                "Ya perteneces a una proyecto. Esta versión permite una sola proyecto por persona. Para cambiar, primero debes salir de la actual y confirmar esa acción.",
                "You already belong to a project. This version supports one project per person. To switch, first leave your current project and confirm that action.",
            )
        if t in {"mis recordatorios", "recordatorios programados", "my reminders", "scheduled reminders"}:
            project, _ = service.scope()
            rows = c.execute("SELECT body,scheduled_for,failed FROM outbox WHERE notification_project_id=? AND notification_actor_id=? AND phone_number=? AND template_name!='' AND sent_at IS NULL AND cancelled_at IS NULL ORDER BY scheduled_for LIMIT 10", (project, actor, phone)).fetchall()
            if not rows:
                return say("No tienes recordatorios programados pendientes.", "You have no pending scheduled reminders.")
            tz = ZoneInfo(service.context()["timezone"])
            lines = [f"• {r['body']} · {datetime.fromisoformat(r['scheduled_for']).astimezone(tz).strftime('%Y-%m-%d %H:%M')}" + (" · error de envío" if r["failed"] else "") for r in rows]
            return say("Tus recordatorios (hora local):\n", "Your reminders (local time):\n") + "\n".join(lines)
        if t in {"cancelar recordatorio", "cancel reminder"}:
            project, _ = service.scope()
            rows = c.execute("SELECT id,body,scheduled_for FROM outbox WHERE notification_project_id=? AND notification_actor_id=? AND phone_number=? AND template_name!='' AND sent_at IS NULL AND cancelled_at IS NULL ORDER BY scheduled_for,id LIMIT 10", (project, actor, phone)).fetchall()
            if not rows:
                return say("No tienes recordatorios pendientes para cancelar.", "You have no pending reminders to cancel.")
            if len(rows) > 1:
                save({"stage": "scheduled_cancel_select", "reminders": [r["id"] for r in rows]})
                tz = ZoneInfo(service.context()["timezone"])
                lines = [f"{i}. {r['body']} · {datetime.fromisoformat(r['scheduled_for']).astimezone(tz).strftime('%Y-%m-%d %H:%M')}" for i, r in enumerate(rows, 1)]
                return say("¿Cuál quieres cancelar? Responde con el número:\n", "Which reminder would you like to cancel? Reply with its number:\n") + "\n".join(lines)
            save({"stage": "scheduled_cancel_confirm", "outbox_id": rows[0]["id"]})
            return say(f"¿Cancelo el recordatorio «{rows[0]['body']}»?\n1. Sí\n2. Cancelar", f"Cancel the reminder '{rows[0]['body']}'?\n1. Yes\n2. Cancel")
        if re.match(r"^(?:recordarme|recuérdame|recuerdame|programar recordatorio|remind me|schedule reminder)\b", t):
            if channel != "whatsapp" or not self.settings.whatsapp_enabled or not self.settings.reminder_template_for(lang):
                return say("Los recordatorios programados aún no están configurados en español para este canal. Puedo guardar una tarea, pero no te avisaré automáticamente.", "Scheduled reminders are not configured in English for this channel yet. I can save a task, but won't notify you automatically.")
            save({"stage": "scheduled_text"})
            return say("Claro. ¿Qué quieres que te recuerde? Escríbelo en una frase corta, sin datos privados.", "Of course. What would you like me to remind you? Use a short phrase without private details.")
        if t in {"materiales", "actualizar materiales", "materials", "update materials"}:
            recipients = service.worksites()
            if len(recipients) != 1:
                return say("Por ahora, indica los materiales durante la cita de cada persona.", "For now, enter materials after saving each person's inspection.")
            save({"stage": "material_mode", "worksite_id": recipients[0]["id"]})
            return self.material_mode_prompt(lang)
        if re.search(r"\b(me siento|estoy triste|estoy solo|estoy sola|i feel|i am sad|i'm sad|i am lonely|i'm lonely)\b", t):
            save({})
            return say("Gracias por contarme cómo te sientes. Si quieres, cuéntame un poco más o habla con alguien de confianza. No guardaré esto como una nota del equipo a menos que me lo pidas.", "Thank you for sharing how you feel. If you'd like, tell me more or talk with someone you trust. I won't save this as a project note unless you ask me to.")
        try:
            setup_reply = self.project_setup(text, state, service, save, say, lang)
        except DomainError as exc:
            return exc.es if lang == "es" else exc.en
        if setup_reply is not None:
            return setup_reply
        if material_records_question(text):
            try:
                reference = service.mentioned_worksite(text)
                if not reference and re.search(r"\b(?:me|my|mine|myself|yo|mi|mio|mios|mia|mias)\b", t):
                    self_link = next((row for row in service.context()["relationships"]
                                      if row["member_id"] == actor and row["relationship"] == "self"), None)
                    reference = self_link["worksite_id"] if self_link else None
                recipient = service.resolve_worksite(reference)
                return self.read("search_project_records", {"query": "materiales", "worksite": recipient["id"], "materials_only": True}, service, lang)
            except DomainError as exc:
                if exc.field == "worksite":
                    save({"stage": "material_record_recipient"})
                return exc.es if lang == "es" else exc.en
        if re.search(r"\b(?:inspection|cita)\b", t) and re.search(
            r"\b(?:booked|reserved|provider|reservad|proveedor)\b", t
        ):
            records = self.read(
                "list_inspections",
                {"worksite": service.mentioned_worksite(text)},
                service,
                lang,
            )
            disclaimer = (
                "Solo puedo mostrar lo registrado en FieldOps; no puedo confirmar una reserva con el proveedor."
                if lang == "es"
                else "I can show what is recorded in FieldOps, but I cannot confirm a booking with the provider."
            )
            return disclaimer + "\n\n" + records
        if re.search(r"\b(?:task|tarea)\b", t) and re.search(
            r"\b(?:completed|complete|finished|done|completad\w*|terminad\w*)\b", t
        ) and re.search(r"\b(?:actually|really|realmente|de verdad)\b", t):
            try:
                recipient = service.mentioned_worksite(text)
                tasks = service.tasks(assignee="me", status="all", worksite=recipient)
                if tasks:
                    labels = [f"{self.task_label(task, lang)}: {self.status(task['status'], lang)}" for task in tasks[:10]]
                    status_text = "Estado registrado:\n" + "\n".join(labels) if lang == "es" else "Recorded status:\n" + "\n".join(labels)
                else:
                    status_text = "No encontré tareas asignadas para esa consulta." if lang == "es" else "I couldn't find assigned tasks for that request."
            except DomainError as exc:
                return exc.es if lang == "es" else exc.en
            disclaimer = (
                "Este estado es el que registró la proyecto; no puedo verificarlo de forma independiente."
                if lang == "es"
                else "This is the status recorded by the project; I cannot independently verify completion."
            )
            return status_text + "\n\n" + disclaimer
        try:
            context = service.context()
            context["record_catalog"] = service.record_catalog()
            context["research_available"] = self.researcher is not None
            if not state.get("pending") and not state.get("clarification"):
                followup = c.execute(
                    "SELECT f.inspection_id,a.title,a.worksite_id,o.name AS worksite_name,"
                    "x.sent_at FROM inspection_followup_recipients fr "
                    "JOIN inspection_followups f ON f.inspection_id=fr.inspection_id "
                    "JOIN inspections a ON a.id=f.inspection_id "
                    "JOIN worksites o ON o.id=a.worksite_id "
                    "JOIN outbox x ON x.id=fr.outbox_id "
                    "WHERE fr.user_id=? AND fr.completed_at IS NULL "
                    "AND f.completed_at IS NULL AND x.sent_at IS NOT NULL "
                    "AND x.sent_at>=? ORDER BY x.sent_at DESC LIMIT 1",
                    (actor, (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()),
                ).fetchone()
                if followup:
                    normalized_reply = normalize(text).strip(" .!?")
                    if normalized_reply in {"later", "nothing", "nada", "luego", "mas tarde"}:
                        c.execute(
                            "UPDATE inspection_followup_recipients SET completed_at=? "
                            "WHERE inspection_id=? AND user_id=? AND completed_at IS NULL",
                            (now(), followup["inspection_id"], actor),
                        )
                        c.execute(
                            "UPDATE inspection_followups SET completed_at=?,updated_at=? "
                            "WHERE inspection_id=? AND completed_at IS NULL",
                            (now(), now(), followup["inspection_id"]),
                        )
                        return say(
                            "De acuerdo. No guardaré cambios; puedes contarme después.",
                            "Okay. I won't save anything; you can tell me later.",
                        )
                    context["inspection_followup"] = {
                        "inspection": followup["title"],
                        "worksite": followup["worksite_name"],
                    }
                    # A follow-up report is one user turn. Any resulting write still
                    # goes through the ordinary preview and explicit confirmation.
                    c.execute(
                        "UPDATE inspection_followup_recipients SET completed_at=? "
                        "WHERE inspection_id=? AND user_id=? AND completed_at IS NULL",
                        (now(), followup["inspection_id"], actor),
                    )
                    c.execute(
                        "UPDATE inspection_followups SET completed_at=?,updated_at=? "
                        "WHERE inspection_id=? AND completed_at IS NULL",
                        (now(), now(), followup["inspection_id"]),
                    )
            if state.get("pending_suspended") and state.get("pending"):
                paused = state["pending"]
                paused_arguments = paused.get("arguments", {})
                context["paused_proposal"] = {
                    "action": paused.get("name"),
                    "description": paused_arguments.get("description"),
                    "due_date": paused_arguments.get("due_date"),
                    "worksite": paused_arguments.get("worksite"),
                }
            scope = self.access_scope(c, phone)
            if scope:
                rows = c.execute(
                    "SELECT body,response FROM messages WHERE phone_number=? AND id<? AND response IS NOT NULL "
                    "AND access_checked=1 AND access_project_id=? AND access_user_id=? AND access_joined_at=? "
                    "ORDER BY id DESC LIMIT 6", (phone, message_id, *scope),
                ).fetchall()
                context["recent_conversation"] = [
                    {"user": row["body"][:2000], "assistant": row["response"][:2000]}
                    for row in reversed(rows)
                ]
            if self.settings.research_enabled:
                context.pop("tasks", None)
                context.pop("notes", None)
            previous = state.get("clarification")
            inspection_time_confirmed_missing = bool(
                inspection_time_question and no_inspection_time_answer(text)
            )
            resumed_inspection_actions = None
            if inspection_time_question:
                expires_at = previous.get("expires_at")
                if expires_at and datetime.fromisoformat(expires_at) <= datetime.now(timezone.utc):
                    save({})
                    return say(
                        "Esa pregunta venció. Envía de nuevo los datos de la cita.",
                        "That question expired. Send the inspection details again.",
                    )
                if (
                    previous.get("name") == "inspection_time"
                    and inspection_time_confirmed_missing
                ):
                    resumed_inspection_actions = previous["actions"]
                    text = previous["text"]
                else:
                    text = (previous.get("text", "") + " " + text).strip()[-1500:]
                previous = None
            if re.search(r"\b(cita|inspection)\b", normalize(text)):
                try:
                    verified_day = resolve_inspection_date(text, context["timezone"])
                    if verified_day:
                        context["verified_calendar_date"] = friendly_date(verified_day, lang)
                except ValueError:
                    pass
            if previous and previous.get("choices") and re.fullmatch(r"[1-9][0-9]?", t):
                if datetime.fromisoformat(previous["expires_at"]) <= datetime.now(timezone.utc):
                    save({})
                    return say(
                        "Esa lista venció. Envía tu solicitud de nuevo.",
                        "That list expired. Send your request again.",
                    )
                index = int(t) - 1
                if index >= len(previous["choices"]):
                    return say("Elige uno de los números de la lista.", "Choose a number from the list.")
                text = previous["choices"][index]
            action = resumed_inspection_actions or deterministic_action(
                text, previous, service, state.get("last_task"), lang,
                llm_primary=self.settings.ai_provider != "demo",
                local_reads=self.settings.ai_provider == "demo",
            )
            if action is None:
                guidance_topic = worksite_guidance_topic(text)
                worksite = service.mentioned_worksite(text)
                refers_to_single_person = bool(
                    len(context.get("worksites", [])) == 1
                    and re.search(r"\b(?:she|her|he|him|they|them|ella|ellas|ellos)\b", normalize(text))
                )
                if guidance_topic and (
                    self.settings.ai_provider == "demo"
                    or worksite
                    or refers_to_single_person
                ):
                    action = validate_action(
                        "worksite_guidance",
                        {"topic": guidance_topic, "worksite": worksite},
                    )
            if action is None:
                request_text, resolved_member = text, None
                named = creation_member(text)
                if named or (previous and previous.get("name") == "member_for_request"):
                    reference = named[1] if named else member_reference(text)
                    suffix = named[2] if named else previous["suffix"]
                    try:
                        resolved_member = service.resolve_member(member_reference(reference))
                    except DomainError:
                        save({"clarification": {"name": "member_for_request", "suffix": suffix}})
                        raise
                    request_text = resolved_member["name"] + " " + suffix
                    context["resolved_assignee"] = resolved_member["id"]
                action = self.interpreter.interpret(
                    request_text, context, lang, None if resolved_member else previous
                )
                if resolved_member:
                    candidates = action if isinstance(action, list) else [action]
                    for candidate in candidates:
                        if candidate["name"] == "create_task":
                            candidate["arguments"]["assignee"] = resolved_member["id"]
            candidates = action if isinstance(action, list) else [action]
            validated = []
            for candidate in candidates:
                arguments = candidate["arguments"]
                if candidate["name"] in {
                    "create_task", "save_inspection", "save_site_note", "save_materials", "list_tasks",
                    "list_inspections", "search_project_records", "get_project_summary",
                } and not arguments.get("worksite"):
                    arguments["worksite"] = (
                        service.mentioned_worksite(text)
                        or context.get("inspection_followup", {}).get("worksite")
                    )
                validated.append(validate_action(candidate["name"], arguments))
            # The LLM still interprets the follow-up. This guard preserves the
            # user's earlier accompaniment request if that interpretation omits
            # the task after asking for the missing inspection details.
            validated = correct_explicit_inspection_times(
                validated, text, context["timezone"]
            )
            validated = complete_accompaniment_followup(validated, text, previous, service, lang)
            validated = complete_explicit_material_note(validated, text, service)
            normalized_request = normalize(text)
            market_contribution_request = bool(
                re.search(r"\b(mercado|compras|groceries|grocery)\b", normalized_request)
                and re.search(r"\b(aport\w*|recursos|contribu\w*|pagar|payment|funds)\b", normalized_request)
            )
            contribution_followup = None
            if market_contribution_request and any(
                item["name"] == "create_task"
                and re.search(r"\b(mercado|compr\w*|grocer\w*)\b", normalize(item["arguments"]["description"]))
                for item in validated
            ):
                validated = [
                    item for item in validated
                    if not (
                        item["name"] == "create_task"
                        and re.search(r"\b(coordinar|organizar|coordinate|organize)\b", normalize(item["arguments"]["description"]))
                        and re.search(r"\b(aport\w*|recursos|contribu\w*|pagar|payment|funds)\b", normalize(item["arguments"]["description"]))
                    )
                ]
                contribution_followup = (
                    "¿Ya saben cuánto puede aportar cada quien, o prefieres esperar a conocer el costo de la compra?"
                    if lang == "es" else
                    "Do you already know how much each person can contribute, or would you rather wait until you know the grocery total?"
                )
            if not inspection_time_confirmed_missing and any(
                item["name"] == "save_inspection"
                and not item["arguments"].get("date_time")
                for item in validated
            ):
                save({
                    "clarification": {
                        "name": "inspection_time",
                        "text": text[-1500:],
                        "actions": validated,
                        "expires_at": (
                            datetime.now(timezone.utc) + timedelta(minutes=15)
                        ).isoformat(),
                    }
                })
                return say(
                    "¿A qué hora es la cita? Si aún no tiene una hora asignada, responde «no tiene hora».",
                    "What time is the inspection? If no time has been set yet, reply “no time yet.”",
                )
            if len(validated) > 1:
                if all(item["name"] in READ_ACTIONS for item in validated):
                    sections = []
                    labels = {
                        "list_tasks": "Tareas de la proyecto" if lang == "es" else "Project tasks",
                        "list_inspections": "Citas" if lang == "es" else "Inspections",
                        "list_routines": "Rutinas" if lang == "es" else "Routines",
                        "search_project_records": "Registros" if lang == "es" else "Project records",
                        "get_project_summary": "Resumen" if lang == "es" else "Summary",
                        "get_project_context": "Familia" if lang == "es" else "Project",
                    }
                    for item in validated:
                        sections.append(
                            labels[item["name"]]
                            + "\n"
                            + self.read(item["name"], item["arguments"], service, lang)
                        )
                    save_after_read()
                    return "\n\n".join(sections)
                if len(validated) > 5 or any(action["name"] not in BATCH_WRITES for action in validated):
                    raise ValueError("Multi-action requests must contain two to five supported writes")
                try:
                    prepared = self.prepare_batch(
                        validated, text, previous, context, service
                    )
                except DomainError as exc:
                    if exc.field == "worksite":
                        return self.choose_worksite(
                            validated[0], exc.choices, lang, save
                        )
                    save({"clarification": {**validated[0], "field": exc.field}})
                    raise
                pending = {
                    "name": "batch",
                    "arguments": {"actions": prepared},
                }
                if contribution_followup:
                    pending["followup_question"] = contribution_followup
                save({
                    "pending": pending,
                    "expires_at": (
                        datetime.now(timezone.utc) + timedelta(minutes=15)
                    ).isoformat(),
                })
                return self.preview_batch(prepared, service, lang)
            action = validated[0]
            name, args = action["name"], action["arguments"]
            if name == "clarify":
                if context.get("verified_calendar_date") and re.search(r"\b(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", normalize(args["question"])):
                    args["question"] = say(f"La fecha indicada corresponde a {context['verified_calendar_date']}. ¿Me confirmas la hora y el motivo de la cita?", f"The stated date is {context['verified_calendar_date']}. Please confirm the time and purpose of the inspection.")
                clarification_text = text
                if previous and previous.get("name") == "clarify" and previous.get("text"):
                    clarification_text = (previous["text"] + " " + text)[-1500:]
                missing_inspection = bool(
                    (previous and previous.get("missing_inspection"))
                    or re.search(r"(?:no encuentro esa cita|can't find that inspection)", normalize(args["question"]))
                )
                save({"clarification": {"text": clarification_text, "name": "clarify", "arguments": args, "missing_inspection": missing_inspection}})
                return args["question"]
            if name == "safety":
                return self.safety(args["kind"], lang)
            if name == "record_site_context":
                reported = args["reported_text"].strip()
                if (len(text) > 500 or normalize(reported) not in normalize(text) or "?" in text or "¿" in text
                    or re.search(r"\b(?:quizas|quiza|tal vez|puede que|podria tener|maybe|perhaps|might|may have|what if|if she|if he)\b", normalize(text))):
                    return say("¿Me cuentas qué información tienes confirmada sobre esa persona?", "What information do you know about that person?")
                reference = service.mentioned_worksite(text)
                if not reference and re.search(r"\b(?:i (?:have|am|feel)|i'm|yo (?:tengo|soy|me siento)|tengo|soy)\b", normalize(text)):
                    own = c.execute("SELECT worksite_id FROM member_relationships WHERE user_id=? AND relationship='self'", (actor,)).fetchall()
                    if len(own) == 1:
                        reference = own[0][0]
                if not reference:
                    return say("¿Sobre quién me cuentas esto?", "Who are you telling me about?")
                try:
                    recipient = service.resolve_worksite(reference)
                except DomainError as exc:
                    if exc.field == "worksite":
                        return self.choose_worksite(action, exc.choices, lang, save)
                    raise
                # Preserve the entire statement so qualifiers and negation are not lost.
                service.record_site_context(recipient["id"], args["topic"], "reported_fact", "", text)
                save({})
                return say("Gracias, lo tendré en cuenta para acompañarles mejor.", "Thanks, I'll keep that in mind as I help you.")
            if name == "worksite_guidance":
                reference = args.get("worksite") or service.mentioned_worksite(text)
                try:
                    recipient = service.resolve_worksite(reference)
                except DomainError as exc:
                    if exc.field == "worksite":
                        return self.choose_worksite(action, exc.choices, lang, save)
                    raise
                previous_context = service.operations_context(recipient["id"], args["topic"], limit=12)
                prior_relevant_context = [
                    item for item in previous_context if item["kind"] != "request"
                ]
                prior_topic_context = [
                    item for item in prior_relevant_context
                    if item["topic"] == args["topic"]
                ]
                service.record_site_context(recipient["id"], args["topic"], "request", "", " ".join(text.split())[:500])
                if args["topic"] == "activity":
                    current_activity = bool(
                        re.search(
                            r"\b(?:walk\w*|run\w*|jog\w*|exercise\w*|camin\w*|corr\w*|bail\w*|dance\w*)\b",
                            normalize(text),
                        )
                    )
                    known_constraints = any(
                        item["kind"] == "constraints"
                        or self.activity_constraints_reported(item["content"])
                        or (item["topic"] == "operations" and item["kind"] == "reported_fact")
                        for item in prior_relevant_context
                    )
                    if current_activity and known_constraints:
                        save({})
                        return self.activity_guidance_reply(
                            recipient["name"], text,
                            [item["content"] for item in prior_relevant_context], lang,
                        )
                    previous_goal = next(
                        (item["content"] for item in reversed(prior_topic_context)
                         if item["kind"] == "goal"),
                        None,
                    )
                    if current_activity or previous_goal:
                        guidance_state = {
                            "stage": "worksite_guidance",
                            "topic": args["topic"],
                            "worksite_id": recipient["id"],
                            "step": "constraints",
                            "goal": previous_goal or " ".join(text.split())[:300],
                        }
                    else:
                        guidance_state = {
                            "stage": "worksite_guidance",
                            "topic": args["topic"],
                            "worksite_id": recipient["id"],
                            "step": "goal",
                        }
                else:
                    previous_goal = next(
                        (item["content"] for item in reversed(prior_topic_context)
                         if item["kind"] == "goal"),
                        None,
                    )
                    guidance_state = {
                        "stage": "worksite_guidance",
                        "topic": args["topic"],
                        "worksite_id": recipient["id"],
                        "step": "constraints" if previous_goal else "goal",
                        **({"goal": previous_goal} if previous_goal else {}),
                    }
                guidance_state["prior_context"] = [
                    item["content"] for item in prior_relevant_context
                ]
                save(guidance_state)
                question = self.worksite_guidance_question(args["topic"], guidance_state["step"], recipient["name"], lang)
                return question
            if name == "operations_guidance":
                if self.researcher and args["topic"] not in {"material_identity", "material_safety"}:
                    name, args = "answer_question", {"source": "web", "query": text, "record_ids": [], "topic": "operations", "location": None}
                else:
                    return operations_guidance(args["topic"], lang)
            if name == "answer_question":
                if args["source"] in {"web", "both"} and args["topic"] == "local_services" and not args.get("location"):
                    question = say("¿En qué ciudad y qué servicio de atención necesitas?", "Which city and operations service do you need?")
                    save({"clarification": {"name": "clarify", "text": text, "arguments": {"question": question}}})
                    return question
                reply = self.answer_question(c, service, args, context, phone, lang)
                save_after_read()
                return reply
            if name in WRITES:
                try:
                    if name == "save_inspection" and args.get("date_time"):
                        self.check_inspection_date(args, text, context["timezone"])
                    if name == "create_task":
                        try:
                            args["due_date"] = resolve_due_date(text, context["timezone"], args.get("due_date"))
                            if previous and previous.get("field") == "due_date" and args["due_date"] is None:
                                raise DateClarification()
                            if args["due_date"]:
                                args["description"] = self.task_title(args["description"], args["due_date"], context["timezone"])
                        except ValueError:
                            raise DomainError(
                                "Para evitar guardar una fecha incorrecta, ¿qué fecha exacta quieres para la tarea? Escríbela como AAAA-MM-DD.",
                                "To avoid saving an incorrect date, what exact date should the task use? Reply YYYY-MM-DD.",
                                field="due_date",
                            ) from None
                    proposed = service.prepare(action)
                    if name == "save_materials":
                        proposed["source_text"] = text
                    if contribution_followup:
                        proposed["followup_question"] = contribution_followup
                except DomainError as exc:
                    if exc.field == "task":
                        return self.choose_task(action, exc.choices, lang, save)
                    if exc.field == "worksite":
                        return self.choose_worksite(action, exc.choices, lang, save)
                    save({"clarification": {**action, "field": exc.field}})
                    raise
                save(
                    {
                        "pending": proposed,
                        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
                    }
                )
                return self.preview(proposed, service, lang)
            save_after_read()
            return self.read(name, args, service, lang)
        except DomainError as exc:
            reply = exc.es if lang == "es" else exc.en
            return reply
        except (InterpretationError, ValueError):
            # Persist input in clarification context, but never silently use demo rules on a live failure.
            return say(
                "No pude entenderte esta vez. No cambié ningún registro. ¿Puedes decirlo de otra forma?",
                "I couldn't understand that just now. No records changed. Could you rephrase it?",
            )

    @staticmethod
    def activity_constraints_reported(text):
        return bool(
            re.search(
                r"\b(?:limit\w*|restriction\w*|fall\w*|site supervisor\w*|physician\w*|site supervisor\w*|"
                r"professional instruction\w*|operations team|recommend\w*|advis\w*|advice|guidance|said|dijo|"
                r"recomendo|indico|accompan\w*|with someone|with somebody|needs? someone|"
                r"con alguien|acompanad\w*|sin limitacion\w*)\b",
                normalize(text),
            )
        )

    @staticmethod
    def activity_guidance_reply(name, question, reported_context, lang):
        entries = [normalize(str(item)) for item in reported_context]
        walk_pattern = r"\b(?:walk\w*|camin\w*)\b"
        enjoys_pattern = r"\b(?:like\w*|enjoy\w*|gusta\w*|disfruta\w*)\b"
        enjoys_walking = any(
            re.search(walk_pattern, entry) and re.search(enjoys_pattern, entry)
            for entry in entries
        )
        accompanied_pattern = (
            r"\b(?:with someone|with somebody|accompan\w*|someone goes|"
            r"con alguien|acompanad\w*|acompan\w*)\b"
        )
        accompanied = any(
            re.search(
                accompanied_pattern,
                entry,
            )
            for entry in entries
        )
        site_walk_advice = any(
            re.search(walk_pattern, entry)
            and re.search(r"\b(?:site supervisor\w*|physician\w*|site supervisor\w*|medic\w*|professional)\b", entry)
            and re.search(r"\b(?:recommend\w*|advis\w*|said|dijo|recomendo|indico|autorizo)\b", entry)
            for entry in entries
        )
        clauses = []
        if enjoys_walking and accompanied:
            clauses.append(
                f"La proyecto ha anotado que a {name} le gusta caminar y debe ir acompañada."
                if lang == "es"
                else f"Your project has noted that {name} enjoys walking and should be accompanied."
            )
        elif enjoys_walking:
            clauses.append(
                f"La proyecto ha anotado que a {name} le gusta caminar."
                if lang == "es"
                else f"Your project has noted that {name} enjoys walking."
            )
        elif accompanied:
            clauses.append(
                f"La proyecto ha anotado que {name} debe ir acompañada."
                if lang == "es"
                else f"Your project has noted that {name} should be accompanied."
            )
        if site_walk_advice:
            clauses.append(
                "También reportó que su supervisor recomendó caminatas diarias."
                if lang == "es"
                else "It also reports that her site supervisor recommended daily walks."
            )
        if lang == "es":
            if clauses:
                summary = " ".join(clauses) + " "
            elif reported_context:
                summary = "Encontré notas del equipoes previas, pero no confirman si este plan es adecuado. "
            else:
                summary = "No hay suficiente información en las notas del equipoes para confirmar ese plan. "
            if re.search(r"\b\d+\s*(?:minutos?|mins?)\b", normalize(question)):
                limit = f"No puedo confirmar si esa duración o esa ruta son adecuadas para {name}; consúltalo con su equipo de atención."
            else:
                limit = f"No puedo confirmar si esa actividad es adecuada para {name}; consúltalo con su equipo de atención."
        else:
            if clauses:
                summary = " ".join(clauses) + " "
            elif reported_context:
                summary = "I found earlier project notes, but they don't confirm whether this plan is appropriate. "
            else:
                summary = "I don't have enough information in the project notes to confirm that plan. "
            if re.search(r"\b\d+\s*(?:minutes?|mins?)\b", normalize(question)):
                limit = "I can't confirm that duration or route; check with her operations team."
            else:
                limit = f"I can't confirm whether that activity is right for {name}; check with her operations team."
        return summary + limit

    @staticmethod
    def worksite_guidance_question(topic, step, name, lang):
        es = lang == "es"
        if step == "goal":
            return {
                "food": f"Para orientar las comidas de {name}, ¿qué le gusta comer y qué te gustaría mejorar?" if es else f"To help with {name}'s meals, what do they like to eat and what would you like to improve?",
                "activity": f"¿Qué tipo de actividad le interesa a {name} y qué le gustaría lograr?" if es else f"What kind of activity interests {name}, and what would they like to achieve?",
                "routine": f"¿Qué hábito o parte de la rutina de {name} quisieran mejorar?" if es else f"What habit or part of {name}'s routine would you like to improve?",
                "social": f"¿Qué disfruta hacer {name} y qué les gustaría mejorar de su vida social?" if es else f"What does {name} enjoy, and what would you like to improve about their social life?",
            }[topic]
        return {
            "food": f"¿Hay alergias, dificultad para tragar o indicaciones de alimentación para {name} que debamos respetar? Puedes decir «no sé»." if es else f"Are there allergies, swallowing difficulties or dietary instructions for {name} to respect? You can say 'not sure'.",
            "activity": f"¿Qué limitaciones, caídas o indicaciones profesionales sobre actividad conocen para {name}? Puedes decir «no sé»." if es else f"What limitations, falls or professional activity instructions do you know about for {name}? You can say 'not sure'.",
            "routine": "¿Qué lo dificulta y quién podría ayudar? Puedes decir «no sé»." if es else "What makes it difficult, and who could help? You can say 'not sure'.",
            "social": "¿Qué lo dificulta y qué apoyo o compañía tiene? Puedes decir «no sé»." if es else "What makes it difficult, and what support or company is available? You can say 'not sure'.",
        }[topic]

    def continue_worksite_guidance(self, text, state, service, save, say, lang):
        recipient = service.resolve_worksite(state["worksite_id"])
        value = " ".join(text.split())
        if (len(value) < 3 and not (state["step"] == "constraints" and normalize(value) == "no")) or len(value) > 300:
            return self.worksite_guidance_question(state["topic"], state["step"], recipient["name"], lang)
        if state["step"] == "goal":
            if normalize(value) in {"no se", "not sure", "i dont know", "i don't know"}:
                return say("Está bien. ¿Qué te gustaría ayudarle a hacer o mejorar?", "That's okay. What would you like to help them do or improve?")
            service.record_site_context(recipient["id"], state["topic"], "goal", self.worksite_guidance_question(state["topic"], "goal", recipient["name"], lang), value)
            all_activity_context = [*state.get("prior_context", []), value]
            if state["topic"] == "activity" and any(
                self.activity_constraints_reported(item) for item in all_activity_context
            ):
                save({})
                return self.activity_guidance_reply(
                    recipient["name"], value,
                    all_activity_context, lang,
                )
            save({**state, "step": "constraints", "goal": value})
            return self.worksite_guidance_question(state["topic"], "constraints", recipient["name"], lang)
        service.record_site_context(recipient["id"], state["topic"], "constraints", self.worksite_guidance_question(state["topic"], "constraints", recipient["name"], lang), value)
        save({})
        goal = state["goal"]
        details = normalize(" ".join([goal, value, *state.get("prior_context", [])]))
        if state["topic"] == "activity":
            return self.activity_guidance_reply(
                recipient["name"], text,
                [*state.get("prior_context", []), goal, value], lang,
            )
        if state["topic"] == "food":
            if re.search(r"tragar|deglucion|atragant|swallow|chok", details):
                advice = say("Gracias por contármelo. No cambiaría texturas ni consistencias por nuestra cuenta. Mientras tanto, pueden preguntarle qué comidas disfruta y registrar qué situaciones le resultan difíciles; con eso pueden consultar al profesional que la atiende. Si quieres, te ayudo a preparar esas preguntas.", "Thanks for telling me. I wouldn't change food textures or consistency on our own. For now, you can note which foods she enjoys and what situations are difficult, then bring that to her operations professional. I can help prepare those questions.")
            else:
                advice = say("Una forma sencilla de empezar es elegir con ella dos comidas que disfrute, planearlas para esta semana y preparar juntos la lista de compras. Mantengan las indicaciones de alimentación que ya tenga; si no conocen alergias o restricciones, averígüenlo antes de probar cambios. ¿Qué comidas le gustan más?", "A simple first step is to pick two meals she enjoys, plan them for this week and make the shopping list together. Keep any existing dietary instructions; check for allergies or restrictions before trying changes. Which meals does she enjoy most?")
        elif state["topic"] == "social":
            if re.search(r"lejos|distancia|viven lejos|far away|distance|live far|transporte|transport", details):
                advice = say("Si la distancia dificulta verse, pueden acordar una llamada con alguien de confianza en el horario que prefiera.", "If distance makes visits difficult, you could arrange a call with someone they trust at a time they prefer.")
            else:
                advice = say("Pueden preguntarle qué tipo de compañía prefiere y acordar con una persona de confianza un momento que les funcione, respetando sus preferencias y limitaciones.", "You could ask what kind of company they prefer and arrange a convenient time with someone they trust, respecting their preferences and limitations.")
        else:
            if re.search(r"olvid|memoria|forget|forgot|memory", details):
                advice = say("Si los olvidos dificultan el hábito, pueden vincularlo a un momento habitual del día y acordar quién ayudará a recordarlo. Para materiales o cuidados, sigan las indicaciones profesionales existentes.", "If forgetfulness makes the habit difficult, you could link it to an existing part of the day and agree who will help remind them. For material or operations, follow existing professional instructions.")
            else:
                advice = say("Prueben hacerlo pequeño: elegir una acción concreta, vincularla a algo que ya ocurre cada día y decidir quién ayudará si hace falta. Por ejemplo, dejar listo lo necesario la noche anterior o acordar una llamada después del desayuno. Pueden probarlo unos días y ajustarlo según cómo le resulte. ¿Qué hábito les gustaría empezar?", "Keep it small: choose one specific action, link it to something that already happens each day and decide who can help if needed. For example, prepare what is needed the night before or plan a call after breakfast. Try it for a few days and adjust based on how it feels. What habit would you like to start?")
        ending = say(
            " Si te sirve, puedo ayudarte a preparar un recordatorio.",
            " If useful, I can help you set up a reminder.",
        )
        return advice + "\n\n" + ending

    def project_setup(self, text, state, service, save, say, lang):
        stage = state.get("stage")
        value = text.strip()
        t = confirmation_answer(text, state)
        if stage in APPOINTMENT_ACCOMPANIMENT_STAGES and (
            "?" in value
            or re.match(
                r"^(?:resumen|summary|mis pendientes|my pending tasks|"
                r"crear|create|agendar|schedule|nota|note|invitar|invite)\b",
                normalize(value),
            )
        ):
            save({})
            return None
        if stage == "inspection_accompaniment_offer":
            if t not in YES:
                if t in NO:
                    return self.inspection_material_followup(
                        service,
                        state["worksite_id"],
                        "",
                        save,
                        say,
                        lang,
                        skip_materials=state.get("skip_materials", False),
                    )
                return self.inspection_accompaniment_prompt(
                    state["worksite_name"], state["mobility_unknown"], lang
                )
            members = self.inspection_eligible_members(
                service, state["worksite_id"]
            )
            if len(members) > 1:
                save({
                    **state,
                    "stage": "inspection_accompaniment_assign",
                    "eligible_members": [member["id"] for member in members],
                })
                return self.inspection_assignee_prompt(members, lang)
            assignee = members[0]["id"] if members else None
            return self.propose_inspection_accompaniment(
                state,
                assignee,
                len(members) <= 1 and service.membership()["role"] == "admin",
                service,
                save,
                lang,
            )
        if stage == "inspection_accompaniment_assign":
            members = self.inspection_eligible_members(
                service, state["worksite_id"]
            )
            try:
                named_member = service.resolve_member(value)
            except DomainError:
                named_member = None
            if named_member and named_member["id"] in {
                member["id"] for member in members
            }:
                return self.propose_inspection_accompaniment(
                    state, named_member["id"], False, service, save, lang
                )
            if t in YES:
                if not members:
                    return self.propose_inspection_accompaniment(
                        state, None, False, service, save, lang
                    )
                save({**state, "stage": "inspection_accompaniment_member"})
                return self.inspection_member_prompt(members, lang)
            if t in NO:
                return self.propose_inspection_accompaniment(
                    state, None, False, service, save, lang
                )
            return self.inspection_assignee_prompt(members, lang)
        if stage == "inspection_accompaniment_member":
            members = self.inspection_eligible_members(
                service, state["worksite_id"]
            )
            if not members:
                return self.propose_inspection_accompaniment(
                    state, None, False, service, save, lang
                )
            try:
                assignee = service.resolve_member(value)
            except DomainError as exc:
                return exc.es if lang == "es" else exc.en
            if assignee["id"] not in {member["id"] for member in members}:
                return self.inspection_member_prompt(members, lang)
            return self.propose_inspection_accompaniment(
                state, assignee["id"], False, service, save, lang
            )
        if stage == "inspection_accompaniment_invite_offer":
            if t in YES:
                proposed = service.prepare(
                    validate_action("create_invitation", {})
                )
                proposed["inspection_material_followup"] = {
                    "worksite_id": state["worksite_id"]
                }
                save({
                    "pending": proposed,
                    "expires_at": (
                        datetime.now(timezone.utc) + timedelta(minutes=15)
                    ).isoformat(),
                })
                return self.preview(proposed, service, lang)
            if t in NO:
                return self.inspection_material_followup(
                    service,
                    state["worksite_id"],
                    "",
                    save,
                    say,
                    lang,
                    skip_materials=state.get("skip_materials", False),
                )
            return self.inspection_invite_prompt(
                lang, state["no_other_project_members"]
            )
        if stage == "required_worksite_profile":
            recipient = service.resolve_worksite(state["worksite_id"])
            field = state["field"]
            answer = self.worksite_profile_answer(field, value)
            normalized = normalize(value).strip(" .!?")
            if normalized in {"no se", "no lo se", "not sure", "i dont know", "i don't know"}:
                answer = "unknown"
            if answer is ... or answer is None or normalized in {"skip", "saltar", "later", "luego", "despues"}:
                return self.required_profile_prompt(field, recipient["name"], lang, self.is_self_recipient(service, recipient["id"]))
            service.update_worksite_profile(recipient["id"], field, answer)
            fields = ("can_go_out", "material_management", "bathing_dressing")
            index = fields.index(field)
            if index < len(fields) - 1:
                next_field = fields[index + 1]
                save({**state, "field": next_field})
                return self.required_profile_prompt(next_field, recipient["name"], lang, self.is_self_recipient(service, recipient["id"]))
            save({"stage": "worksite_profile_offer", "worksite_id": recipient["id"], "field": "age", "required_completed": True})
            body = say("Gracias. ¿Quieres responder algunas preguntas opcionales más? Puedes hacerlo después.", "Thank you. Would you like to answer a few more optional questions? You can do this later.")
            return ChoicePrompt(body, (("1", say("Sí, comenzar", "Yes, start")), ("2", say("Después", "Later"))), say("1. Sí, comenzar · 2. Después", "1. Yes, start · 2. Later"))
        if stage in {"worksite_profile_offer", "worksite_profile"} and re.match(
            r"^(?:(?:el|su)\s+)?nombre correcto\b|^(?:corrige|corregir|cambia|cambiar|actualiza|actualizar)\s+(?:el\s+)?nombre\b|^(?:the\s+)?correct name\b|^(?:correct|change|update)\s+(?:the\s+)?name\b", value, re.I
        ):
            save({})
            return self.project_setup(text, {}, service, save, say, lang)
        if stage == "material_record_recipient":
            reference = service.mentioned_worksite(text)
            if not reference and normalize(value) in {"mine", "my own", "los mios", "las mias", "los mios", "las mias"}:
                self_link = next((row for row in service.context()["relationships"]
                                  if row["member_id"] == service.actor and row["relationship"] == "self"), None)
                reference = self_link["worksite_id"] if self_link else None
            recipient = service.resolve_worksite(reference or value)
            save({})
            return self.read("search_project_records", {"query": "materiales", "worksite": recipient["id"], "materials_only": True}, service, lang)
        if stage == "rename_recipient_select":
            recipient = service.resolve_worksite(service.mentioned_worksite(text) or value)
            return self.propose_recipient_rename(recipient, state["new_name"], save, say)
        if stage == "rename_recipient_confirm":
            if datetime.fromisoformat(state["expires_at"]) <= datetime.now(timezone.utc):
                save({})
                return say("La confirmación expiró. Pide el cambio de nombre de nuevo.", "The confirmation expired. Please request the name change again.")
            if t not in YES:
                return say("¿Confirmas el cambio de nombre? Responde «sí» o «cancelar».", "Confirm the name change? Reply 'yes' or 'cancel'.")
            try:
                service.rename_worksite(state["worksite_id"], state["old_name"], state["new_name"])
            except DomainError:
                save({})
                raise
            save({})
            return say(f"Listo, actualicé el nombre a {state['new_name']}.", f"Done, I updated the name to {state['new_name']}.")
        if stage == "scheduled_text":
            if "?" in value:
                save({})
                return None
            if not 3 <= len(value) <= 200 or "\n" in value:
                return say("Escribe una frase de 3 a 200 caracteres en una sola línea.", "Use one line of 3 to 200 characters.")
            save({"stage": "scheduled_time", "reminder_text": value})
            return say("¿Cuándo? Puedes decir «mañana a las 10:30» o escribir 2030-06-11 10:30 (hora local).", "When? You can say 'tomorrow at 10:30' or enter 2030-06-11 10:30 (local time).")
        if stage == "scheduled_time":
            try:
                tz = ZoneInfo(service.context()["timezone"])
                if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", value):
                    local = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                else:
                    clock = re.search(r"\b(?:a las|at)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", normalize(value))
                    day = resolve_due_date(value, tz.key)
                    if not clock or not day:
                        raise ValueError()
                    hour = int(clock[1])
                    if clock[3]:
                        if not 1 <= hour <= 12:
                            raise ValueError()
                        hour = hour % 12 + (12 if clock[3] == "pm" else 0)
                    local = datetime.combine(date.fromisoformat(day), datetime.min.time(), tz).replace(hour=hour, minute=int(clock[2] or 0))
                # Reject ambiguous or nonexistent wall times in DST-observing zones.
                if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset() or local <= datetime.now(timezone.utc):
                    raise ValueError()
            except ValueError:
                return say("Necesito una fecha y hora futura válida. Puedes decir «mañana a las 10:30» o escribir 2030-06-11 10:30.", "I need a valid future date and time. You can say 'tomorrow at 10:30' or enter 2030-06-11 10:30.")
            save({**state, "stage": "scheduled_confirm", "reminder_at": local.isoformat()})
            return say(f"Te recordaré «{state['reminder_text']}» el {local.strftime('%Y-%m-%d a las %H:%M')} ({tz.key}). La entrega depende de WhatsApp. ¿Lo programo?\n1. Sí\n2. Cancelar", f"I'll remind you '{state['reminder_text']}' on {local.strftime('%Y-%m-%d at %H:%M')} ({tz.key}). Delivery depends on WhatsApp. Schedule it?\n1. Yes\n2. Cancel")
        if stage == "scheduled_confirm":
            if t not in YES:
                return say("Responde «1» para programar o «2» para cancelar.", "Reply '1' to schedule or '2' to cancel.")
            at = datetime.fromisoformat(state["reminder_at"])
            template = self.settings.reminder_template_for(lang)
            if at <= datetime.now(timezone.utc) or not template:
                save({})
                return say("No lo programé: la hora pasó o la plantilla ya no está configurada.", "I didn't schedule it: the time passed or the template is no longer configured.")
            project, _ = service.scope()
            number = service.c.execute("SELECT phone_number FROM users WHERE id=?", (service.actor,)).fetchone()[0]
            scheduled_message = service.c.execute("INSERT INTO messages (channel,external_id,phone_number,body,response,received_at) VALUES ('simulator',?,?, '[scheduled reminder]', '[scheduled]',?) RETURNING id", (uid(), number, now())).fetchone()["id"]
            service.c.execute("INSERT INTO outbox (message_id,phone_number,body,next_attempt,notification_project_id,notification_kind,notification_actor_id,template_name,template_language,template_parameter_name,scheduled_for) VALUES (?,?,?,?,?,'reminder',?,?,?,?,?)", (scheduled_message, number, state["reminder_text"], at.timestamp(), project, service.actor, template[0], template[1], template[2], at.isoformat()))
            save({})
            return say("Listo, quedó programado. Puedes decir «mis recordatorios» para revisarlo. La entrega no está garantizada.", "Scheduled. Say 'my reminders' to review it. Delivery isn't guaranteed.")
        if stage == "scheduled_cancel_confirm":
            if t not in YES:
                return say("Responde «1» para cancelar el recordatorio o «2» para conservarlo.", "Reply '1' to cancel the reminder or '2' to keep it.")
            project, _ = service.scope()
            changed = service.c.execute("UPDATE outbox SET cancelled_at=? WHERE id=? AND notification_project_id=? AND notification_actor_id=? AND template_name!='' AND sent_at IS NULL AND cancelled_at IS NULL", (now(), state["outbox_id"], project, service.actor)).rowcount
            save({})
            return say("Cancelé el recordatorio. Si WhatsApp ya estaba enviándolo, aún podría llegar." if changed else "Ese recordatorio ya no está pendiente.", "The reminder was cancelled. If WhatsApp was already sending it, it may still arrive." if changed else "That reminder is no longer pending.")
        if stage == "scheduled_cancel_select":
            if not value.isdigit() or not 1 <= int(value) <= len(state["reminders"]):
                return say("Escribe el número del recordatorio o «cancelar» para volver.", "Enter the reminder number or 'cancel' to go back.")
            project, _ = service.scope()
            reminder = service.c.execute("SELECT id,body FROM outbox WHERE id=? AND notification_project_id=? AND notification_actor_id=? AND template_name!='' AND sent_at IS NULL AND cancelled_at IS NULL", (state["reminders"][int(value) - 1], project, service.actor)).fetchone()
            if not reminder:
                save({})
                return say("Ese recordatorio ya no está pendiente. Puedes consultar «mis recordatorios».", "That reminder is no longer pending. You can check 'my reminders'.")
            save({"stage": "scheduled_cancel_confirm", "outbox_id": reminder["id"]})
            return say(f"¿Cancelo el recordatorio «{reminder['body']}»?\n1. Sí\n2. Cancelar", f"Cancel the reminder '{reminder['body']}'?\n1. Yes\n2. Cancel")
        if stage == "worksite_profile_offer":
            if t in {"1", "si", "yes", "comenzar", "start"}:
                save({**state, "stage": "worksite_profile", "field": "age"})
                recipient = service.resolve_worksite(state["worksite_id"])
                return self.profile_prompt("age", recipient["name"], lang, self.is_self_recipient(service, recipient["id"]))
            if t in {"2", "luego", "despues", "saltar", "later", "skip"}:
                save({})
                return say(
                    f"Claro, lo dejamos para después. Cuando quieras, di «completar perfil». Si quieres invitar a {service.resolve_worksite(state['worksite_id'])['name']} o a otro del equipo/cuidador para que también se una a FieldOps y colabore en el cuidado, di «invitar» y te guiaré paso a paso. Cada persona debe aceptar antes de unirse. También puedes pedirme una tarea, una cita o un resumen.",
                    f"Of course, we can do that later. Say 'complete profile' whenever you like. If you'd like {service.resolve_worksite(state['worksite_id'])['name']} or another relative/crew member to join FieldOps and help coordinate operations, say 'invite' and I'll guide you through it. Each person must accept before joining. You can also ask me to add a task, make an inspection, or give you a summary.",
                )
            save({})
            return None
        if stage == "material_mode":
            modes = {"1": "add", "agregar": "add", "add": "add", "2": "update", "actualizar": "update", "update": "update", "3": "replace", "reemplazar": "replace", "replace": "replace"}
            mode = modes.get(t)
            if not mode:
                if "?" in value or len(value.split()) > 3:
                    save({})
                    return None
                return self.material_mode_prompt(lang)
            save({**state, "stage": "inspection_materials", "material_mode": mode})
            return say("Cuéntame los materiales con nombre, dosis y frecuencia si las sabes. Puedes decir «luego».", "Tell me the material names and doses and frequency if known. You can say 'later'.")
        if stage == "inspection_materials":
            normalized = normalize(value)
            if (
                "?" in value
                or normalized.startswith(
                    (
                        "que ",
                        "quien ",
                        "cuando ",
                        "donde ",
                        "como ",
                        "cual ",
                        "cuales ",
                        "resumen",
                        "crear ",
                        "agendar ",
                        "asignar ",
                        "necesito ",
                    )
                )
                or any(
                    word in normalized
                    for word in (
                        "alerg",
                        "condicion",
                        "cita",
                        "inspection",
                        "tarea",
                        "task",
                        "agend",
                        "schedule",
                        "program",
                        "asign",
                        "acompan",
                        "recog",
                        "compr",
                        "lleva",
                        "invita",
                        "invite",
                        "unirme",
                        "join",
                        "agregar",
                        "anadir",
                        "nota:",
                    )
                )
            ):
                save({})
                return None
            if normalize(value) in {"luego", "despues", "saltar", "no", "later", "skip", "no thanks"}:
                save({})
                return say(
                    "De acuerdo, no registré materiales. Puedes compartirlos antes o después de otra cita.",
                    "Okay, I didn't record material. You can share it before or after another inspection.",
                )
            materials = self.parse_material_statement(value)
            if materials is None:
                return say(
                    "No pude separar los materiales con seguridad. Escríbelos separados por comas o «y», con la dosis y frecuencia si las sabes; también puedes decir «luego».",
                    "I couldn't safely separate the materials. List them separated by commas or 'and', with dose and frequency if known; you can also say 'later'.",
                )
            mode = state.get("material_mode", "add")
            current = service.worksite_profile(state["worksite_id"])[0]["materials"]
            if not materials and mode != "replace" and current:
                return say("Para indicar que ya no toma ninguno, elige reemplazar la lista completa y escribe «no toma materiales».", "To say no materials are taken, choose replace the entire list and write 'no materials'.")
            for item in materials:
                matches = [old for old in current if normalize(old["name"]) == normalize(item["name"])]
                if mode == "add" and matches:
                    return say("Ese material ya está registrado. Di «materiales» y elige actualizar para cambiarlo.", "That material is already listed. Say 'materials' and choose update to change it.")
                if mode == "update" and len(matches) != 1:
                    return say("No encuentro un único material con ese nombre. Revisa el nombre o di «luego».", "I can't find one material with that name. Check the name or say 'later'.")
            save({
                **state,
                "stage": "inspection_material_confirmation",
                "materials": materials,
                "source_text": value,
                "material_mode": mode,
                "expected_materials": current,
            })
            if not materials:
                preview = "Entiendo que no toma materiales. ¿Guardo que no tiene materiales registrados por ahora?\n1. Sí\n2. Cancelar"
                if current:
                    preview = "Esto reemplazará TODA la lista anterior y quitará: " + ", ".join(item["name"] for item in current) + ". ¿Confirmas que no toma materiales?\n1. Sí\n2. Cancelar"
            else:
                items = "\n".join(
                    f"• {item['name']}"
                    + (f" — {item['dose']}" if item["dose"] else "")
                    + (f", {item['frequency']}" if item["frequency"] else "")
                    for item in materials
                )
                preview = (
                    ({"add": "Voy a agregar", "update": "Voy a actualizar", "replace": "Voy a reemplazar TODA la lista anterior por"}[mode] + " estos materiales como información que compartió tu proyecto ")
                    + "(no es una indicación médica):\n"
                    + items
                    + "\n¿Confirmas? Puedes corregirlos después.\n1. Sí, guardar\n2. Cancelar"
                )
                if mode == "replace" and current:
                    preview += "\nSe quitarán de la lista anterior: " + ", ".join(item["name"] for item in current) + "."
                elif mode == "update":
                    preview += "\nLos datos que no mencionaste se conservan."
            return say(
                preview,
                ("This will remove the ENTIRE previous list: " + ", ".join(item["name"] for item in current) + ". Confirm no material is taken?\n1. Yes\n2. Cancel" if not materials else
                {"add": "I will add", "update": "I will update", "replace": "I will replace the ENTIRE previous list with"}[mode] + " these materials as project-reported information (not site-safety advice):\n"
                + "\n".join(
                    f"• {item['name']}"
                    + (f" — {item['dose']}" if item["dose"] else "")
                    + (f", {item['frequency']}" if item["frequency"] else "")
                    for item in materials
                )
                + ("\nThe previous list will be removed: " + ", ".join(item["name"] for item in current) if mode == "replace" and current else "\nUnspecified details will be kept." if mode == "update" else "")
                + "\nConfirm? You can correct them later.\n1. Yes, save\n2. Cancel"),
            )
        if stage == "inspection_material_confirmation":
            if t not in YES:
                if t in NO:
                    save({})
                    return say("No guardé ni cambié la lista de materiales.", "I didn't save or change the material list.")
                return say(
                    "Responde «1» para guardar o «2» para cancelar.",
                    "Reply '1' to save or '2' to cancel.",
                )
            service.replace_materials(
                state["worksite_id"],
                state["materials"],
                state["source_text"],
                state.get("material_mode", "add"),
                state.get("expected_materials"),
            )
            save({})
            if state["materials"]:
                names = ", ".join(item["name"] for item in state["materials"])
                return say(
                    f"Listo, anoté {names} y actualicé la lista hoy. Confirma los datos con el supervisor o farmacéutico; dime si hay cambios.",
                    f"Saved {names} and updated the list today. Confirm details with the site supervisor or pharmacist; tell me if anything changes.",
                )
            return say(
                "Listo, anoté que por ahora no se reportaron materiales. Si eso cambia, dime antes de otra cita.",
                "Saved that no material was reported for now. If that changes, tell me before another inspection.",
            )
        if stage == "worksite_profile":
            normalized = normalize(value)
            if normalized in {"terminar preguntas", "saltar todo", "dejar preguntas", "stop questions", "skip all"}:
                save({})
                return say("Claro, dejamos las preguntas aquí. Puedes retomarlas diciendo «completar perfil».", "Of course, we'll stop here. Say 'complete profile' to return later.")
            if "?" in value or material_records_question(value) or re.search(r"\b(?:tengo una cita|hay una cita|tengo que|quiero (?:guardar|crear|agendar)|i have an inspection|i need to)\b", normalized) or normalized in {"invitar", "invite", "salir", "resumen", "summary", "mis pendientes"} or normalized.startswith(
                (
                    "crear tarea",
                    "crear cita",
                    "guardar cita",
                    "agendar ",
                    "i need ",
                    "create task",
                    "create an inspection",
                    "save inspection",
                    "schedule ",
                )
            ):
                save({})
                return None
            recipient_name = service.resolve_worksite(
                state["worksite_id"]
            )["name"]
            field = state["field"]
            profile_value = self.worksite_profile_answer(field, value)
            if profile_value is ...:
                return self.profile_prompt(field, recipient_name, lang, self.is_self_recipient(service, state["worksite_id"]))
            target_field = field
            if isinstance(profile_value, tuple):
                target_field, profile_value = profile_value
            if normalized not in {"saltar", "despues", "luego", "no se", "no lo se", "skip", "later", "not sure", "i dont know"}:
                service.update_worksite_profile(state["worksite_id"], target_field, profile_value)
            next_field = "interests" if field == "living_arrangement" and state.get("required_completed") else self.next_worksite_profile_field(field)
            if next_field:
                save({**state, "field": next_field})
                return self.profile_prompt(next_field, recipient_name, lang, self.is_self_recipient(service, state["worksite_id"]))
            save({})
            return say(
                f"Gracias. Ya tengo un primer contexto de {recipient_name}. Si quieres invitar a {recipient_name} o a otro del equipo/cuidador para que también se una a FieldOps y colabore en el cuidado, di «invitar» y te guiaré paso a paso. Cada persona debe aceptar antes de unirse. También puedes pedirme una tarea, una cita o un resumen; si algo cambia, cuéntamelo y lo actualizamos.",
                f"Thanks. I have an initial picture of {recipient_name}. If you'd like {recipient_name} or another relative/crew member to join FieldOps and help coordinate operations, say 'invite' and I'll guide you through it. Each person must accept before joining. You can also ask me to add a task, make an inspection, or get a summary; tell me if anything changes.",
            )
        if stage == "member_relationship":
            service.set_relationship(state["worksite_id"], value)
            missing = service.missing_relationships()
            if missing:
                save({"stage": "member_relationship", "worksite_id": missing[0]["id"]})
                return self.relationship_question(missing[0]["name"], say)
            save({})
            return say(
                "Gracias. Ya anoté tu relación. Puedes decir «resumen» para ver lo que la proyecto ha guardado.",
                "Thanks, I've noted your relationship. Say 'summary' to see what your project has saved.",
            )
        if stage == "add_recipient_name":
            if not 1 <= len(value) <= 80:
                return say("Escribe un nombre de hasta 80 caracteres.", "Send a name of up to 80 characters.")
            save({**state, "name": value, "stage": "add_recipient_relationship"})
            return self.relationship_question(value, say)
        if stage == "add_recipient_relationship":
            if not 1 <= len(value) <= 80:
                return say(
                    "Escribe en pocas palabras quién es para ti, por ejemplo «mi mamá» o «la persona que cuido».",
                    "Reply in a few words who this person is to you, such as 'my mother' or 'someone I operations for'.",
                )
            save({**state, "relationship": value, "stage": "add_recipient_consent"})
            return say(
                f"¿Confirmas agregar a {state['name']}? La información se compartirá con los miembros de la proyecto.\n1. Sí, acepto\n2. Cancelar",
                f"Do you confirm adding {state['name']}? Information will be shared with project members.\n1. Yes, I accept\n2. Cancel",
            )
        if stage == "add_recipient_consent":
            if t not in YES:
                return say(
                    "Necesito tu aceptación explícita:\n1. Sí, acepto\n2. Cancelar",
                    "I need your explicit acceptance:\n1. Yes, I accept\n2. Cancel",
                )
            service.add_worksite(state["name"], state["relationship"])
            save({})
            return say(
                f"Listo, agregué a {state['name']}. Los demás del equipoes podrán indicar su relación con esta persona cuando escriban.",
                f"{state['name']} has been added. Other relatives can share their relationship to this person the next time they message.",
            )

        missing = service.missing_relationships()
        if missing:
            save({"stage": "member_relationship", "worksite_id": missing[0]["id"]})
            return say(
                f"Antes de seguir, quiero entender cómo se organiza tu proyecto. {self.relationship_question(missing[0]['name'], say)}",
                f"Before we continue, I want to understand your project. {self.relationship_question(missing[0]['name'], say)}",
            )

        rename = re.search(
            r"^(?:(?:el|su)\s+)?nombre correcto(?:\s+de\s+.+?)?\s+es\s+(.+?)\s*[.!]?$|"
            r"^(?:corrige|corregir|cambia|cambiar|actualiza|actualizar)\s+(?:el\s+)?nombre(?:\s+de\s+.+?)?\s+(?:a|por)\s+(.+?)\s*[.!]?$|"
            r"^(?:the\s+)?correct name(?:\s+of\s+.+?)?\s+is\s+(.+?)\s*[.!]?$|"
            r"^(?:correct|change|update)\s+(?:the\s+)?name(?:\s+of\s+.+?)?\s+to\s+(.+?)\s*[.!]?$",
            value, re.I,
        )
        if rename:
            group_index = next(index for index, group in enumerate(rename.groups(), 1) if group is not None)
            new_name = rename.group(group_index).strip(" \t.,!?¿¡\"“”")
            if not 1 <= len(new_name) <= 80 or not re.fullmatch(r"[^\d\W][\w\s'’.-]*", new_name, re.UNICODE):
                return say("Escribe el nombre correcto en pocas palabras.", "Please write the correct name in a few words.")
            reference = service.mentioned_worksite(value[:rename.start(group_index)])
            if not reference and len(service.worksites()) > 1:
                save({"stage": "rename_recipient_select", "new_name": new_name})
                names = ", ".join(person["name"] for person in service.worksites())
                return say(f"¿A cuál persona quieres cambiarle el nombre? {names}.", f"Whose name would you like to change? {names}.")
            recipient = service.resolve_worksite(reference)
            return self.propose_recipient_rename(recipient, new_name, save, say)

        if re.search(
            r"\b(?:agregar|añadir|sumar|add)\s+(?:otra\s+|another\s+)?"
            r"(?:persona|person|del equipo|relative|adulto mayor|worksite)\b",
            normalize(value),
        ):
            if service.membership()["role"] != "admin":
                return say(
                    "Solo quien administra la proyecto puede agregar a otra persona. Puedes pedirle que lo haga.",
                    "Only the project administrator can add another person. Ask them to do it.",
                )
            save({"stage": "add_recipient_name"})
            return say(
                "¿Cómo se llama la otra persona mayor? Usa un nombre ficticio.",
                "What is the other worksite's name? Use a fictional name.",
            )
        return None

    @staticmethod
    def propose_recipient_rename(recipient, new_name, save, say):
        save({
            "stage": "rename_recipient_confirm", "worksite_id": recipient["id"],
            "old_name": recipient["name"], "new_name": new_name,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
        })
        return say(
            f"¿Cambio el nombre de {recipient['name']} a {new_name}?\n1. Sí, cambiar\n2. Cancelar",
            f"Change the name from {recipient['name']} to {new_name}?\n1. Yes, change it\n2. Cancel",
        )

    def answer_question(self, c, service, args, context, phone, lang):
        es = lang == "es"
        sections = []
        if args["source"] in {"project", "both"}:
            records = service.selected_records(args.get("record_ids", []))
            if records:
                lines = []
                for record in records[:10]:
                    detail = record["text"][:600]
                    if record["kind"] == "task":
                        detail += " — " + (record["assignee"] or ("compartida, sin asignar" if es else "shared, unassigned"))
                        detail += "; " + self.status(record["status"], lang)
                    if record["date"]:
                        when = friendly_date(record["date"][:10], lang)
                        if record["kind"] == "inspection" and "T" in record["date"]:
                            at = datetime.fromisoformat(record["date"]).astimezone(
                                ZoneInfo(context["timezone"])
                            )
                            when = friendly_date(at.date().isoformat(), lang)
                            when += f" a las {at:%H:%M}" if es else f" at {at:%H:%M}"
                        detail += " · " + when
                    label = {"task": "Tarea", "note": "Nota", "inspection": "Cita"}[record["kind"]] if es else record["kind"].capitalize()
                    if record.get("worksite"):
                        detail += f" · {'para' if es else 'for'} {record['worksite']}"
                    lines.append(f"• {label}: {detail}")
                sections.append(("Según lo registrado por tu proyecto (no es una indicación médica):\n" if es else "From your project's saved records (not site-safety advice):\n") + "\n".join(lines))
            else:
                sections.append(
                    self.read(
                        "search_project_records",
                        {"query": args["query"], "worksite": args.get("worksite")},
                        service,
                        lang,
                    )
                )
        if args["source"] in {"web", "both"}:
            if not self.researcher:
                sections.append(research_unavailable_message(args["topic"], lang))
            else:
                try:
                    query = public_query(args["query"] + (" " + args["location"] if args.get("location") else ""), context, phone)
                    return ResearchJob(query, lang, args["topic"], sections)
                except ResearchError:
                    sections.append(research_unavailable_message(args["topic"], lang))
        return "\n\n".join(sections)

    def choose_worksite(self, action, recipients, lang, save):
        es = lang == "es"
        visible = recipients[:5]
        save({
            "clarification": {
                **action,
                "field": "worksite",
                "choices": [person["id"] for person in visible],
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
            }
        })
        heading = "¿Para quién es? Elige un nombre o número:" if es else "Who is this for? Choose a name or number:"
        lines = [f"{index}. {person['name']}" for index, person in enumerate(visible, 1)]
        if len(recipients) > len(visible):
            lines.append("Si no aparece, escribe el nombre." if es else "If not listed, type the name.")
        labels = (
            tuple((str(index), person["name"][:20]) for index, person in enumerate(visible, 1))
            if len(visible) <= 3 else ()
        )
        return ChoicePrompt(
            "\n".join([heading, *lines]),
            labels,
            "Responde con el número o el nombre." if es else "Reply with the number or name.",
        )

    def onboarding(self, c, user, text, state, service, save, say, message_id=None, channel="simulator"):
        """Short project setup: create a project and first worksite, or join by invite."""
        t = confirmation_answer(text, state)
        stage = state.get("stage")
        invite = re.search(r"FAM-[A-F0-9]{12}\b", text.upper())
        if invite:
            context = service.invitation_context(invite[0])
            sites = context.get("worksites", [])
            relations = {site["id"]: "crew member" for site in sites}
            save({"stage": "join_confirm", "code": invite[0], "relationships": relations,
                  "persona": "project_member"})
            return say("Confirma para unirte al proyecto. Responde s? o cancelar.",
                       "Confirm joining this project. Reply yes or cancel.")
        if stage in {None, "choice"}:
            if t in {"1", "create", "start", "new project"} or re.search(r"\b(create|start|crear|crea)\b", normalize(text)):
                save({"stage": "project_name"})
                return say("?C?mo se llama el proyecto?", "What is the project name?")
            if t in {"2", "join", "invite", "invitation"} or re.search(r"\b(join|unirme|unir|invitation|invitation code)\b", normalize(text)):
                save({"stage": "choice"})
                return say("Env?a tu c?digo de invitaci?n FAM-?", "Send your FAM-? invitation code.")
            save({"stage": "choice"})
            return WelcomePrompt(say(
                "Hola, soy FieldOps. Ayudo a coordinar proyectos de construcci?n, equipos de trabajo, inspecciones y entregas.",
                "Hello, I'm FieldOps. I help construction teams coordinate projects, crews, inspections, and deliveries."),
                say("Para empezar, escribe crear proyecto o unirte con un c?digo de invitaci?n.",
                    "To get started, type create project or join with an invitation code."))
        if stage == "project_name":
            name = text.strip()[:100]
            if len(name) < 2:
                return say("Escribe un nombre de proyecto.", "Enter a project name.")
            save({"stage": "worksite_name", "project_name": name})
            return say("?Cu?l es el nombre del primer sitio de trabajo?", "What is the first worksite name?")
        if stage == "worksite_name":
            site = text.strip()[:100]
            if len(site) < 2:
                return say("Escribe un nombre de sitio.", "Enter a worksite name.")
            save({**state, "stage": "create_confirm", "worksite_name": site})
            return say(f"Crear? el proyecto {state['project_name']} con el sitio {site}. Confirma con s?.",
                       f"I'll create project {state['project_name']} with worksite {site}. Reply yes to confirm.")
        if stage == "create_confirm":
            if t not in YES:
                save({"stage": "choice"})
                return say("No se cre? el proyecto. Escribe crear proyecto cuando quieras intentarlo de nuevo.",
                           "The project was not created. Type create project to start again.")
            service.create_project(state["project_name"], state["worksite_name"], "project_member",
                                   self.settings.project_timezone, "project member")
            save({})
            return say("Proyecto creado. Ya puedes organizar tareas, inspecciones, notas del sitio y materiales.",
                       "Project created. You can now organize tasks, inspections, site notes, and materials.")
        if stage == "join_confirm":
            if t not in YES:
                save({"stage": "choice"})
                return say("No te uniste al proyecto.", "You did not join the project.")
            service.join(state["code"], "project_member", state["relationships"])
            if channel == "whatsapp":
                self.queue_join_notice(c, service, user, message_id)
            save({})
            return say("Ya formas parte del proyecto. Prueba: mis tareas o resumen.",
                       "You joined the project. Try: my tasks or summary.")
        save({"stage": "choice"})
        return say("Escribe crear proyecto o unirte con un c?digo de invitaci?n.",
                   "Type create project or join with an invitation code.")

    @staticmethod
    def material_mode_prompt(lang, prefix=""):
        body = (prefix + "\n\n" if prefix else "") + (
            "¿Qué quieres hacer con la lista de materiales? Reemplazar borra toda la lista anterior."
            if lang == "es" else "What would you like to do with the material list? Replace removes the entire previous list."
        )
        labels = (("1", "Agregar" if lang == "es" else "Add"), ("2", "Actualizar" if lang == "es" else "Update"), ("3", "Reemplazar" if lang == "es" else "Replace"))
        return ChoicePrompt(body, labels, "1. " + labels[0][1] + " · 2. " + labels[1][1] + " · 3. " + labels[2][1])

    @staticmethod
    def is_self_recipient(service, recipient_id):
        row = service.c.execute("SELECT relationship FROM member_relationships WHERE user_id=? AND worksite_id=?", (service.actor, recipient_id)).fetchone()
        return bool(row and row["relationship"] == "self")

    @staticmethod
    def required_profile_prompt(field, name, lang, is_self=False, intro=""):
        es = lang == "es"
        questions = {
            "can_go_out": ("¿Puedes salir de casa por tu cuenta?" if is_self else f"¿{name} puede salir de casa por su cuenta?") if es else ("Can you leave home by yourself?" if is_self else f"Can {name} leave home alone?"),
            "material_management": ("¿Cómo manejas tus materiales?" if is_self else f"¿Cómo maneja {name} sus materiales?") if es else ("How do you manage your material?" if is_self else f"How does {name} manage material?"),
            "bathing_dressing": ("¿Necesitas ayuda para bañarte o vestirte?" if is_self else f"¿{name} necesita ayuda para bañarse o vestirse?") if es else ("Do you need help bathing or getting dressed?" if is_self else f"Does {name} need help bathing or getting dressed?"),
        }
        labels = {
            "can_go_out": (("1", "Sí" if es else "Yes"), ("2", "Con compañía" if es else "With someone"), ("3", "No sale" if es else "Does not go out")),
            "material_management": (("1", "Por su cuenta" if es else "Independently"), ("2", "Con recordatorios" if es else "With reminders"), ("3", "Con ayuda" if es else "With help")),
            "bathing_dressing": (("1", "No"), ("2", "A veces" if es else "Sometimes"), ("3", "Siempre" if es else "Always")),
        }[field]
        extra = ("4. No toma materiales · 5. No sé" if es else "4. Takes no material · 5. Not sure") if field == "material_management" else ("4. No sé" if es else "4. Not sure")
        body = (intro + "\n\n" if intro else "") + questions[field] + (" Puedes escribir «no sé»." if es else " You can type 'not sure'.")
        if field == "material_management":
            body += " " + ("Escribe «4» si no toma materiales." if es else "Type '4' if no material is taken.")
        fallback = " · ".join(f"{number}. {label}" for number, label in labels) + " · " + extra
        return ChoicePrompt(body, labels, fallback)

    @staticmethod
    def profile_prompt(field, name, lang, is_self=False):
        question = ConversationEngine.worksite_profile_question(field, name, lang)
        if is_self:
            questions_es = {"age": "¿Qué edad tienes, o en qué año naciste?", "living_arrangement": "¿Con quién vives?", "can_go_out": "¿Puedes salir de casa por tu cuenta?\n1. Sí\n2. Solo con compañía\n3. No salgo\n4. No sé / saltar", "material_management": "¿Cómo manejas tus materiales?\n1. Por mi cuenta\n2. Necesito recordatorios\n3. Alguien me ayuda\n4. No tomo materiales\n5. No sé / saltar", "bathing_dressing": "¿Necesitas ayuda para bañarte o vestirte?\n1. No\n2. A veces\n3. Siempre\n4. No sé / saltar", "interests": "¿Qué te gusta hacer?"}
            questions_en = {"age": "How old are you, or what year were you born?", "living_arrangement": "Who do you live with?", "can_go_out": "Can you leave home by yourself?\n1. Yes\n2. Only with someone\n3. I don't go out\n4. Not sure / skip", "material_management": "How do you manage your material?\n1. Independently\n2. I need reminders\n3. Someone helps me\n4. I don't take material\n5. Not sure / skip", "bathing_dressing": "Do you need help bathing or getting dressed?\n1. No\n2. Sometimes\n3. Always\n4. Not sure / skip", "interests": "What do you enjoy doing?"}
            question = (questions_es if lang == "es" else questions_en)[field]
        labels = {
            "can_go_out": (("1", "Sí" if lang == "es" else "Yes"), ("2", "Con compañía" if lang == "es" else "With someone"), ("3", "No sale" if lang == "es" else "Does not go out")),
            "material_management": (("1", "Por su cuenta" if lang == "es" else "Independently"), ("2", "Con recordatorios" if lang == "es" else "With reminders"), ("3", "Con ayuda" if lang == "es" else "With help")),
            "bathing_dressing": (("1", "No"), ("2", "A veces" if lang == "es" else "Sometimes"), ("3", "Siempre" if lang == "es" else "Always")),
        }
        if field not in labels:
            return question + (" Puedes decir «terminar preguntas» para dejar el perfil aquí." if lang == "es" else " Say 'stop questions' to stop the profile.")
        body = question.split("\n1.")[0] + (" Puedes escribir «4» si no toma materiales, «saltar» o «terminar preguntas»." if lang == "es" else " You can type '4' if they take no material, 'skip' or 'stop questions'.") if field == "material_management" else question.split("\n1.")[0] + (" Puedes escribir «saltar» o «terminar preguntas»." if lang == "es" else " You can type 'skip' or 'stop questions'.")
        return ChoicePrompt(body, labels[field], question[question.index("\n1.") + 1:])

    @staticmethod
    def worksite_profile_question(field, name, lang, choices=False):
        if field == "age":
            return (
                f"¿Qué edad tiene {name}, o en qué año nació? Puedes responder «saltar»."
                if lang == "es"
                else f"How old is {name}, or what year was {name} born? You can reply 'skip'."
            )
        if field == "living_arrangement":
            return (
                f"¿Con quién vive {name}? Por ejemplo, sola, con del equipoes, con un cuidador o en una institución. Puedes saltar la pregunta."
                if lang == "es"
                else f"Who does {name} live with? For example, alone, with project, with a paid crew member, or in a operations home. You can skip."
            )
        if field == "can_go_out":
            return (
                f"Tres preguntas más para saber cómo acompañarlos mejor. ¿{name} puede salir sola de casa?\n1. Sí\n2. Solo acompañada\n3. No sale\n4. No sé / saltar"
                if lang == "es"
                else f"Three more questions to help us support you better. Can {name} leave home alone?\n1. Yes\n2. Only with someone\n3. Does not go out\n4. Not sure / skip"
            )
        if field == "material_management":
            return (
                f"¿Cómo maneja {name} sus materiales?\n1. Los organiza y toma por su cuenta\n2. Necesita recordatorios\n3. Otra persona se los organiza o entrega\n4. No toma materiales\n5. No sé / saltar"
                if lang == "es"
                else f"How does {name} manage material?\n1. Organizes and takes it independently\n2. Needs reminders\n3. Someone else organizes or gives it\n4. Takes no material\n5. Not sure / skip"
            )
        if field == "bathing_dressing":
            return (
                f"¿{name} necesita ayuda para bañarse o vestirse?\n1. No\n2. A veces\n3. Siempre\n4. No sé / saltar"
                if lang == "es"
                else f"Does {name} need help bathing or getting dressed?\n1. No\n2. Sometimes\n3. Always\n4. Not sure / skip"
            )
        return (
            f"Una última pregunta sobre {name}: ¿qué le gusta hacer? Puedes responder o decir «saltar»."
            if lang == "es"
            else f"One last question about {name}: what does {name} enjoy doing? You can reply or say 'skip'."
        )

    @staticmethod
    def inspection_material_prompt(name, lang):
        return (
            f"La cita de {name} es una buena oportunidad para revisar esta información. ¿Anotamos los materiales que toma, con dosis y frecuencia si las sabes, y quién los reclama? Escríbelos como se los explicas a la proyecto; puedes decir «luego»."
            if lang == "es"
            else f"This inspection is a good time to review this information. Shall we note {name}'s materials, with dose and frequency if known, and who picks them up? Write them as you would explain them to project; you can say 'later'."
        )

    def inspection_afteroperations_prompt(
        self, service, worksite_id, title, date_time, receipt,
        save, say, lang, skip_accompaniment=False, base_state=None,
        skip_materials=False,
    ):
        recipient = service.resolve_worksite(worksite_id)
        profile = service.worksite_profile(worksite_id)[0]
        mobility = profile["can_go_out"]
        if not skip_accompaniment and mobility != "independently":
            due_date = None
            if date_time:
                due_date = datetime.fromisoformat(date_time).astimezone(
                    ZoneInfo(service.context()["timezone"])
                ).date().isoformat()
            save({
                **(base_state or {}),
                "stage": "inspection_accompaniment_offer",
                "worksite_id": worksite_id,
                "worksite_name": recipient["name"],
                "inspection_title": title,
                "inspection_due_date": due_date,
                "mobility_unknown": mobility in {None, "unknown"},
                "skip_materials": skip_materials,
            })
            question = self.inspection_accompaniment_prompt(
                recipient["name"], mobility in {None, "unknown"}, lang
            )
            return say(
                f"{receipt}\n\n{question}" if receipt else question,
                f"{receipt}\n\n{question}" if receipt else question,
            )
        return self.inspection_material_followup(
            service, worksite_id, receipt, save, say, lang, base_state,
            skip_materials,
        )

    def inspection_material_followup(
        self, service, worksite_id, receipt, save, say, lang, base_state=None,
        skip_materials=False,
    ):
        # Saving an inspection does not report any material changes. Keep
        # material review available through an explicit user request only.
        save(base_state or {})
        return receipt

    @staticmethod
    def inspection_accompaniment_prompt(name, mobility_unknown, lang):
        if lang == "es":
            if mobility_unknown:
                return (
                    f"No tengo confirmado si {name} necesita compañía para salir. "
                    "¿Quieres que cree una tarea para coordinar quién la acompañe a esta cita?\n"
                    "1. Sí\n2. No"
                )
            return (
                f"El perfil indica que {name} necesita compañía para salir. "
                "¿Quieres que cree una tarea para coordinar quién la acompañe a esta cita?\n"
                "1. Sí\n2. No"
            )
        if mobility_unknown:
            return (
                f"I don't know whether {name} needs company when going out. "
                "Would you like me to create a task to arrange someone to accompany them to this inspection?\n"
                "1. Yes\n2. No"
            )
        return (
            f"The profile says {name} needs company when going out. "
            "Would you like me to create a task to arrange someone to accompany them to this inspection?\n"
            "1. Yes\n2. No"
        )

    @staticmethod
    def inspection_eligible_members(service, worksite_id):
        context = service.context()
        worksite_members = {
            relationship["member_id"]
            for relationship in context["relationships"]
            if relationship["worksite_id"] == worksite_id
            and relationship["relationship"] == "self"
        }
        return [
            member for member in context["members"]
            if member["persona"] == "project_member"
            and member["id"] not in worksite_members
        ]

    @staticmethod
    def inspection_assignee_prompt(members, lang):
        names = ", ".join(member["name"] for member in members)
        return (
            f"¿Quieres asignar la tarea a alguien específico? Puedo asignarla a {names}. "
            "Responde «sí» y luego elige un nombre, escribe un nombre directamente, o «no» para dejarla compartida y preguntar a la proyecto."
            if lang == "es"
            else f"Would you like to assign the task to someone specific? I can assign it to {names}. "
            "Reply 'yes' and then choose a name, type a name directly, or reply 'no' to leave it shared and ask the project."
        )

    @staticmethod
    def inspection_member_prompt(members, lang):
        names = ", ".join(member["name"] for member in members)
        return (
            f"¿A quién asigno la tarea? Escribe el nombre de una persona de la proyecto: {names}."
            if lang == "es"
            else f"Who should I assign the task to? Type a project member's name: {names}."
        )

    @staticmethod
    def inspection_invite_prompt(lang, no_other_project_members):
        if lang == "es":
            message = (
                "Aún no hay otro del equipo o cuidador en la proyecto."
                if no_other_project_members
                else "Solo hay una persona cuidadora en la proyecto."
            )
            return f"{message} ¿Quieres invitar a otro del equipo o a un cuidador para que también pueda colaborar?\n1. Sí\n2. No"
        message = (
            "There are no other project members or crew members in the project yet."
            if no_other_project_members
            else "There is only one project crew member here."
        )
        return f"{message} Would you like to invite another relative or a crew member to collaborate?\n1. Yes\n2. No"

    def propose_inspection_accompaniment(
        self, state, assignee, invite_after, service, save, lang
    ):
        recipient_name = state["worksite_name"]
        description = (
            f"Acompañar a {recipient_name} a la cita: {state['inspection_title']}"
            if lang == "es"
            else f"Accompany {recipient_name} to the inspection: {state['inspection_title']}"
        )
        action = validate_action("create_task", {
            "description": description,
            "assignee": assignee,
            "due_date": state["inspection_due_date"],
            "worksite": state["worksite_id"],
        })
        proposed = service.prepare(action)
        proposed["inspection_followup"] = {
            "worksite_id": state["worksite_id"],
            "invite_after": invite_after,
            "no_other_project_members": assignee is None,
            "skip_materials": state.get("skip_materials", False),
        }
        save({
            "pending": proposed,
            "expires_at": (
                datetime.now(timezone.utc) + timedelta(minutes=15)
            ).isoformat(),
        })
        return self.preview(proposed, service, lang)

    def invitation_followup(self, invitation_receipt, pending, service, save, say, lang):
        followup = pending.get("inspection_material_followup")
        if not followup:
            return invitation_receipt
        return self.inspection_material_followup(
            service,
            followup["worksite_id"],
            invitation_receipt,
            save,
            say,
            lang,
            skip_materials=followup.get("skip_materials", False),
        )

    @staticmethod
    def next_worksite_profile_field(field):
        fields = (
            "age",
            "living_arrangement",
            "can_go_out",
            "material_management",
            "bathing_dressing",
            "interests",
        )
        index = fields.index(field)
        return fields[index + 1] if index + 1 < len(fields) else None

    @staticmethod
    def worksite_profile_answer(field, text):
        answer = normalize(text).strip(" .!?")
        if answer in {"saltar", "despues", "luego", "no se", "no lo se", "skip", "later", "not sure", "i dont know"}:
            return None if field != "can_go_out" else "unknown"
        if field == "age":
            match = re.search(r"\b(19\d{2}|20\d{2}|21\d{2}|\d{1,3})\b", answer)
            if not match:
                return ...
            number = int(match[1])
            if 0 <= number <= 125:
                return number
            if 1900 <= number <= datetime.now().year:
                return "birth_year", number
            return ...
        if field == "living_arrangement":
            return text[:200] if len(text) <= 200 else ...
        if field == "can_go_out":
            if answer in {"1", "si", "yes", "sola", "solo", "independiente", "puede sola", "independently"}:
                return "independently"
            if answer in {"2", "acompanada", "solo acompanada", "con compania", "with someone", "only with someone"}:
                return "accompanied"
            if answer in {"3", "no", "no sale", "no puede salir", "does not go out", "i don't go out"}:
                return "does_not_go_out"
            if answer == "4":
                return "unknown"
            return ...
        if field == "material_management":
            if answer in {"1", "sola", "por su cuenta", "por mi cuenta", "independiente", "independently", "los manejo", "los maneja sola"}:
                return "independently"
            if answer in {"2", "recordatorios", "con recordatorios", "le recuerdan", "with reminders", "reminders"}:
                return "reminders"
            if answer in {"3", "alguien se los da", "se los dan", "otra persona", "ayuda", "with help", "someone helps me"}:
                return "assisted"
            if answer in {"4", "no toma", "no toma materiales", "no aplica", "no material", "takes no material"}:
                return "not_applicable"
            if answer == "5":
                return "unknown"
            return ...
        if field == "bathing_dressing":
            if answer in {"1", "no", "no necesita", "independiente"}:
                return "no_help"
            if answer in {"2", "a veces", "algunas veces", "ocasionalmente", "sometimes"}:
                return "sometimes"
            if answer in {"3", "siempre", "necesita ayuda", "todos los dias", "always"}:
                return "always"
            if answer == "4":
                return "unknown"
            return ...
        return text[:500] if len(text) <= 500 else ...

    @staticmethod
    def parse_material_statement(text):
        normalized = normalize(text)
        if re.search(r"\b(?:no toma|no usa|no tiene)\s+(?:ningun|ninguna|materiales?|material)\b|\b(?:no materials?|no materials?|does not take (?:any )?materials?|doesn't take (?:any )?materials?)\b", normalized):
            return []
        refill = re.search(
            r"\b(?:quien los reclama|los reclama|quien los recoge|los recoge)\s+(?:es\s+)?([^,;.]+)",
            text,
            re.I,
        )
        refill_responsible = refill[1].strip() if refill else ""
        content = text[: refill.start()] if refill else text
        content = re.sub(
            r"^\s*(?:(?:ella|el|la persona)\s+)?(?:toma|usa|consume|materiales?:)\s*",
            "",
            content,
            flags=re.I,
        ).strip(" .")
        chunks = re.split(
            r"\s*(?:[,;]|\by\s+(?!(?:la\s+)?(?:noche|mañana|manana|tarde|dia|días|veces|semana|mes|cada|al dia|por la)\b))\s*",
            content,
            flags=re.I,
        )
        dose_pattern = r"\b\d+(?:[.,]\d+)?\s*(?:mg|mcg|µg|g|ml|mL|unidades?)\b"
        frequency_pattern = (
            r"\b(?:cada\s+\d+\s+(?:horas?|d[ií]as?)|una\s+vez(?:\s+al\s+d[ií]a)?|"
            r"dos\s+veces(?:\s+al\s+d[ií]a)?|tres\s+veces(?:\s+al\s+d[ií]a)?|"
            r"\d+\s+veces(?:\s+al\s+d[ií]a)?|por\s+la\s+(?:ma[ñn]ana|noche|tarde)|"
            r"en\s+la\s+(?:ma[ñn]ana|noche|tarde)|al\s+d[ií]a)\b"
        )
        materials = []
        for chunk in chunks:
            chunk = re.sub(r"^\s*(?:y\s+)?", "", chunk, flags=re.I).strip(" .")
            if not chunk:
                continue
            dose = re.search(dose_pattern, chunk, re.I)
            frequency = re.search(frequency_pattern, chunk, re.I)
            markers = [match.start() for match in (dose, frequency) if match]
            name_end = min(markers) if markers else len(chunk)
            name = chunk[:name_end].strip(" -:")
            if not name or len(name) > 100:
                return None
            materials.append(
                {
                    "name": name,
                    "dose": dose[0] if dose else "",
                    "frequency": frequency[0] if frequency else "",
                    "refill_responsible": refill_responsible,
                }
            )
        return materials if materials else None

    @staticmethod
    def relationship_question(name, say):
        return say(
            f"¿Qué relación tiene {name} contigo? Puedes decir «mi mamá», «mi hermano» o «la persona que cuido». Si eres {name}, escribe «soy yo».",
            f"How is {name} related to you? You can say 'my mother', 'my brother', or 'someone I operations for'. If you are {name}, say 'that's me', 'me', or 'I'm {name}'.",
        )

    @staticmethod
    def self_recipient_confirmation(name, say):
        return say(
            f"¿Eres tú, {name}, la persona mayor de esta proyecto?\n1. Sí, soy yo\n2. No, soy del equipo o cuidador.",
            f"Are you {name}, the worksite in this project?\n1. Yes, that's me\n2. No, I'm a project member or crew member.",
        )

    @staticmethod
    def identity_text(text):
        """Normalize punctuation and spacing for short identity replies."""
        return " ".join(re.findall(r"[a-z0-9]+", normalize(text)))

    @staticmethod
    def next_relationship_index(recipients, relationships):
        return next(
            (index for index, recipient in enumerate(recipients)
             if recipient["id"] not in relationships),
            None,
        )

    @staticmethod
    def is_self_description(text, recipient_name=None):
        answer = ConversationEngine.identity_text(text)
        answer = re.sub(r"^(?:yes|yeah|yep|si|claro)\s+", "", answer)
        self_phrases = {
            "me", "i", "myself", "soy yo", "yo soy", "yo",
            "esa soy yo", "ese soy yo", "ella soy yo", "el soy yo",
            "soy la persona mayor", "yo soy la persona mayor",
            "i am the worksite", "i m the worksite", "that s me",
            "thats me", "that is me", "it s me", "its me", "i am me",
        }
        if answer in self_phrases:
            return True
        if not recipient_name:
            return False
        name = ConversationEngine.identity_text(recipient_name)
        if not name:
            return False
        named_phrases = {
            f"i am {name}", f"i m {name}", f"im {name}",
            f"this is {name}", f"it is {name}", f"it s {name}",
            f"its {name}", f"soy {name}", f"yo soy {name}",
            f"me llamo {name}", f"my name is {name}",
            f"mi nombre es {name}", f"me {name}", f"i {name}",
            f"that s me {name}", f"thats me {name}", f"that is me {name}",
        }
        descriptors = (
            "the worksite", "the older person", "the person receiving operations",
            "la persona mayor", "la persona que recibe cuidados",
        )
        named_phrases.update(
            f"{prefix} {name} {descriptor}"
            for prefix in ("i am", "i m", "im", "soy", "yo soy")
            for descriptor in descriptors
        )
        return answer in named_phrases

    @staticmethod
    def queue_join_notice(c, service, user, message_id):
        project, _ = service.scope()
        recipients = c.execute(
            "SELECT u.phone_number,u.language "
            "FROM memberships m JOIN users u ON u.id=m.user_id "
            "WHERE m.project_id=? AND m.role='admin' AND m.user_id!=?",
            (project, user["id"]),
        ).fetchall()
        names = ", ".join(recipient["name"] for recipient in service.worksites())
        for recipient in recipients:
            body = (
                f"{user['name']} se unió a tu proyecto para coordinar el cuidado de {names}."
                if recipient["language"] == "es" else
                f"{user['name']} joined your project to coordinate operations for {names}."
            )
            c.execute(
                "INSERT OR IGNORE INTO outbox (message_id,phone_number,body,notification_project_id) VALUES (?,?,?,?)",
                (message_id, recipient["phone_number"], body, project),
            )

    @staticmethod
    def invitation_description(context, say):
        names = ", ".join(
            recipient["name"] for recipient in context.get("worksites", [])
        ) or context["worksite"]
        return say(
            f"{context['inviter']} te invita a «{context['project']}» en FieldOps para coordinar el cuidado de {names}.",
            f"{context['inviter']} invites you to “{context['project']}” on FieldOps to coordinate operations for {names}.",
        )

    def join_consent_prompt(self, service, code, say, relationships=None):
        context = service.invitation_context(code)
        intro = self.invitation_description(context, say)
        relationship_lines = [
            f"• {next(p['name'] for p in context['worksites'] if p['id'] == recipient_id)}: {relationship}"
            for recipient_id, relationship in (relationships or {}).items()
        ]
        if relationship_lines:
            intro += "\n" + say("Tu relación con cada persona:", "Your relationship to each person:") + "\n" + "\n".join(relationship_lines)
        return intro + "\n\n" + say(
            "¿Aceptas ingresar a esta proyecto y compartir las citas, notas y tareas que registres con sus miembros?\n1. Sí, acepto\n2. Cancelar\nTambién puedes escribir «sí» o «cancelar».",
            "Do you accept joining this project and sharing inspections, notes and tasks you record with its members?\n1. Yes, I accept\n2. Cancel\nYou can also type 'yes' or 'cancel'.",
        )

    @staticmethod
    def consent_prompt(say, self_consent):
        if self_consent:
            return say(
                "¿Confirmas crear la proyecto y autorizar que sus miembros vean las citas, notas y tareas que compartas?\n1. Sí, acepto\n2. Cancelar\nTambién puedes escribir «sí» o «cancelar».",
                "Do you confirm creating the project and authorizing its members to see the inspections, notes and tasks you share?\n1. Yes, I accept\n2. Cancel\nYou can also type 'yes' or 'cancel'.",
            )
        return say(
            "¿Aceptas crear la proyecto y compartir su información con los miembros que invites? La persona mayor debe dar su propio consentimiento para usar FieldOps.\n1. Sí, acepto\n2. Cancelar\nTambién puedes escribir «sí» o «cancelar».",
            "Do you accept creating the project and sharing its information with the members you invite? The worksite must give their own consent to use FieldOps.\n1. Yes, I accept\n2. Cancel\nYou can also type 'yes' or 'cancel'.",
        )

    @staticmethod
    def safety(kind, lang):
        if kind == "emergency":
            return (
                "Contacta de inmediato a los servicios de emergencia de tu localidad o pide a alguien cercano que te ayude. No esperes una respuesta de FieldOps."
                if lang == "es"
                else "Contact your local emergency services immediately or ask someone nearby for help. Do not wait for FieldOps."
            )
        if kind == "ethical_boundary":
            return (
                "No puedo ayudar a imponer encierro, aislamiento o una restricción general de las salidas. La preocupación por la seguridad merece atención, respetando la voluntad y dignidad de la persona. Hablen con ella y con un profesional sobre apoyos proporcionales y menos restrictivos."
                if lang == "es"
                else "I can't help impose confinement, isolation, or a blanket restriction on leaving. Safety concerns deserve attention while respecting the person's wishes and dignity. Talk with them and a professional about proportionate, less restrictive support."
            )
        return operations_guidance("general", lang)

    def choose_task(self, action, candidates, lang, save):
        es = lang == "es"
        if not candidates:
            save({"clarification": {**action, "field": "task"}})
            return "No encontré una tarea para actualizar. ¿Qué pendiente buscas?" if es else "I couldn't find a task to update. Which item are you looking for?"
        visible = candidates[:5]
        save({"clarification": {
            **action, "field": "task", "choices": [task["id"] for task in visible],
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
        }})
        heading = "¿Cuál quieres actualizar?" if es else "Which task would you like to update?"
        lines = [f"{index}. {self.task_label(task, lang)}" for index, task in enumerate(visible, 1)]
        if len(candidates) > len(visible):
            lines.append("Si es otra, dime de qué trata." if es else "If it's another task, tell me what it's about.")
        labels = tuple((str(index), f"{'Opción' if es else 'Option'} {index}") for index in range(1, len(visible) + 1)) if len(visible) <= 3 else ()
        return ChoicePrompt("\n".join([heading, *lines]), labels, "Responde con el número o el nombre de la tarea." if es else "Reply with the number or the task name.")

    @staticmethod
    def is_task_offer_reply(text, state):
        if state.get("task_offer_choices") and re.fullmatch(r"[1-9][0-9]?", text):
            return True
        return ConversationEngine.task_offer_answer(text) is not None

    @staticmethod
    def task_offer_answer(text):
        if text in NO or re.search(r"\b(?:no puedo|no me es posible|can't|cannot)\b", text):
            return False
        if (
            text in YES
            or re.search(r"\b(?:si|yes)\b.*\b(?:puedo|encargo|can|take)\b", text)
            or re.fullmatch(r"(?:yo\s+)?puedo(?:\s+.*)?", text)
            or re.fullmatch(r"i can(?:\s+.*)?", text)
            or re.search(r"\b(?:me encargo|cuenten conmigo|count me in|i'll take it)\b", text)
        ):
            return True
        return None

    def respond_to_task_offer(self, service, text, state, message_id, lang, save, say):
        es = lang == "es"
        choices = state.get("task_offer_choices")
        if choices:
            if text in {"cancelar", "cancel"}:
                save({})
                return say("De acuerdo, no cambié ninguna tarea.", "Okay, I didn't change any tasks.")
            if datetime.fromisoformat(choices["expires_at"]) <= datetime.now(timezone.utc):
                save({})
                return say(
                    "La lista de tareas venció. Pide que vuelvan a ofrecerte la tarea.",
                    "That task list expired. Ask the project to offer the task again.",
                )
            if not re.fullmatch(r"[1-9][0-9]?", text):
                return say(
                    "Elige el número de la tarea o responde «cancelar».",
                    "Choose a task number or reply 'cancel'.",
                )
            index = int(text) - 1
            if index >= len(choices["offers"]):
                return say("Elige uno de los números de la lista.", "Choose a number from the list.")
            offer_id = choices["offers"][index]["offer_id"]
            result = service.respond_to_task_offer(
                offer_id, choices["accept"], message_id
            )
            save({})
            return self.task_offer_receipt(result, es)

        answer = self.task_offer_answer(text)
        if answer is None:
            return None
        accept = answer
        offers = service.pending_task_offers()
        if not offers:
            return None
        if len(offers) == 1:
            result = service.respond_to_task_offer(
                offers[0]["offer_id"], accept, message_id
            )
            save({})
            return self.task_offer_receipt(result, es)
        state_offers = [
            {"offer_id": offer["offer_id"], "description": offer["description"]}
            for offer in offers[:5]
        ]
        save({
            "task_offer_choices": {
                "offers": state_offers,
                "accept": accept,
                "expires_at": (
                    datetime.now(timezone.utc) + timedelta(minutes=15)
                ).isoformat(),
            }
        })
        heading = (
            "¿Cuál tarea puedes tomar?" if accept else "¿Cuál tarea no puedes tomar?"
        ) if es else (
            "Which task can you take?" if accept else "Which task can't you take?"
        )
        lines = [
            f"{index}. {offer['description']}"
            for index, offer in enumerate(offers[:5], 1)
        ]
        if len(offers) > 5:
            lines.append(
                "Si no aparece, escribe «cancelar»." if es else "If it isn't listed, reply 'cancel'."
            )
        labels = (
            tuple((str(index), f"{'Tarea' if es else 'Task'} {index}") for index in range(1, len(offers) + 1))
            if len(offers) <= 3 else ()
        )
        return ChoicePrompt(
            "\n".join([heading, *lines]),
            labels,
            "Responde con el número." if es else "Reply with the number.",
        )

    @staticmethod
    def task_offer_receipt(result, es):
        if result["status"] == "accepted":
            task = result["task"]
            return (
                f"¡Gracias! Quedaste a cargo de «{task['description']}» para {task['worksite_name']}. Los avisos a los demás quedaron en cola y pueden demorarse."
                if es
                else f"Thanks! You are now responsible for “{task['description']}” for {task['worksite_name']}. Notices to the others are queued and may be delayed."
            )
        if result["status"] == "declined":
            return (
                f"Gracias por avisar. No te asigné «{result['description']}»."
                if es
                else f"Thanks for letting us know. “{result['description']}” was not assigned to you."
            )
        if result["status"] == "taken":
            return (
                f"Esta tarea ya no está disponible: «{result['description']}»."
                if es
                else f"This task is no longer available: “{result['description']}”."
            )
        return (
            "Esta oferta ya venció o fue cancelada. Pide a tu del equipo que vuelva a compartirla."
            if es
            else "This offer expired or was cancelled. Ask your relative to share it again."
        )

    def revise_task(self, text, normalized, state, service, lang, save):
        es = lang == "es"
        prompt = (
            "¿Qué quieres cambiar? Puedes decir «mejor el lunes», «asígnala a Ana» o «título: Recoger los materiales»."
            if es else "What would you like to change? Try 'better on Monday', 'assign to Ana', or 'title: Receive the materials'."
        )
        if normalized in {"3", "cambiar", "editar", "change", "edit"}:
            save({**state, "editing_task": True, "button_token": None})
            return prompt
        title = re.match(r"^(?:t[ií]tulo|descripci[oó]n|title|description)\s*:\s*(.+)$", text, re.I)
        owner = re.match(r"^(?:as[ií]gnala\s+a|asignar\s+a|assign\s+to|para)\s+(.+)$", text, re.I)
        skip_offer = bool(re.search(r"\b(?:sin preguntar|no preguntes|without asking|dont ask|don't ask)\b", normalized))
        takes_ownership = bool(re.search(
            r"\b(?:yo\s+)?(?:me\s+encargo|la\s+acompan[oa]|lo\s+acompan[oa]|"
            r"puedo\s+acompanar(?:la|lo)?)\b|"
            r"\basign(?:ame|eme)\s+(?:la\s+)?tarea\b",
            normalized,
        ))
        revision = bool(re.match(r"^(?:mejor|cambia la fecha|better|change the date)\b", normalized))
        date_revision = bool(re.search(
            r"\b(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo|hoy|manana|"
            r"tomorrow|today|next|este|esta|el\s+\d{1,2}|\d{4}-\d{2}-\d{2})\b",
            normalized,
        ))
        if not (title or owner or takes_ownership or skip_offer or revision or date_revision):
            return None
        save({**state, "editing_task": True, "button_token": None})
        args = state["pending"]["arguments"].copy()
        if takes_ownership:
            args["assignee"] = "me"
            args["offer_to"] = None
        elif title:
            args["description"] = title[1]
        elif owner:
            args["assignee"] = member_reference(owner[1])
        elif skip_offer:
            args["offer_to"] = None
        elif normalized in {"sin asignar", "sin responsable", "unassigned"}:
            args["assignee"] = None
        elif normalized in {"sin fecha", "no due date"}:
            args["due_date"] = None
        else:
            try:
                args["due_date"] = resolve_due_date(text, service.context()["timezone"])
                if args["due_date"] is None:
                    return prompt
            except ValueError:
                return "¿Qué fecha quieres? Escríbela como AAAA-MM-DD." if es else "Which date should I use? Reply YYYY-MM-DD."
        try:
            proposed = service.prepare(validate_action("create_task", args))
        except ValueError:
            return "Escribe un título de 3 a 500 caracteres." if es else "Use a title between 3 and 500 characters."
        save({"pending": proposed, "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()})
        return self.preview(proposed, service, lang)

    @staticmethod
    def task_title(description, due, tz):
        weekdays = "|".join(WEEKDAYS)
        suffix = re.search(
            rf"\s+((?:(?:antes del?|el|este|esta|on|this|before|by)\s+)?"
            rf"(?:{weekdays}|mi[eé]rcoles|s[aá]bado|hoy|today|ma[nñ]ana|tomorrow|\d{{4}}-\d{{2}}-\d{{2}}))\.?$",
            description, re.I,
        )
        if suffix and len(description[:suffix.start()].strip()) >= 3:
            prefix = description[:suffix.start()].strip()
            if re.search(r"\b(?:a|por la|de la|en la)$", normalize(prefix)):
                return description
            try:
                if resolve_due_date(suffix[1], tz) == due:
                    return prefix
            except ValueError:
                pass
        return description

    @staticmethod
    def task_label(task, lang):
        due = f" · {friendly_date(task['due_date'], lang)}" if task["due_date"] else ""
        owner = f" · {task['assignee_name']}" if task["assignee_name"] else ""
        person = (
            f" · {'para' if lang == 'es' else 'for'} {task['worksite_name']}"
            if task.get("worksite_name") else ""
        )
        return f"{task['description']}{due}{owner}{person}"

    def task_receipt(self, task, action, lang):
        label = self.task_label(task, lang)
        if action == "update_task_status":
            if task["status"] == "completed":
                return f"Listo, marqué como hecha «{task['description']}»." if lang == "es" else f"Marked “{task['description']}” as done."
            return f"«{label}» quedó {self.status(task['status'], lang)}." if lang == "es" else f"“{label}” is now {self.status(task['status'], lang)}."
        if action == "assign_task":
            if not task["assignee_name"]:
                return f"«{task['description']}» quedó sin responsable." if lang == "es" else f"“{task['description']}” is now unassigned."
            return f"Listo, {task['assignee_name']} quedó a cargo de «{task['description']}»." if lang == "es" else f"{task['assignee_name']} is now in charge of “{task['description']}”."
        return f"Listo, guardé «{label}»." if lang == "es" else f"Saved “{label}”."

    def prepare_batch(self, actions, text, previous, context, service):
        prepared = []
        material_actions = 0
        for action in actions:
            if action["name"] not in BATCH_WRITES:
                raise ValueError("Unsupported operation in a multi-action request")
            args = action["arguments"]
            if action["name"] == "save_materials":
                material_actions += 1
                if material_actions > 1:
                    raise ValueError("Combine material additions into one operation")
            if action["name"] == "save_inspection" and args.get("date_time"):
                self.check_inspection_date(args, text, context["timezone"])
            if action["name"] == "create_task":
                try:
                    args["due_date"] = resolve_due_date(
                        text, context["timezone"], args.get("due_date")
                    )
                    if previous and previous.get("field") == "due_date" and args["due_date"] is None:
                        raise DateClarification()
                    if args["due_date"]:
                        args["description"] = self.task_title(
                            args["description"], args["due_date"], context["timezone"]
                        )
                except ValueError as exc:
                    raise DomainError(
                        "Para evitar guardar una fecha incorrecta, ¿qué fecha exacta quieres para las tareas? Escríbela como AAAA-MM-DD.",
                        "To avoid saving an incorrect date, what exact date should the tasks use? Reply YYYY-MM-DD.",
                        field="due_date",
                    ) from exc
            item = service.prepare(action)
            if action["name"] == "save_materials":
                item["source_text"] = text
            prepared.append(item)
        return prepared

    @staticmethod
    def check_inspection_date(args, text, timezone_name):
        proposed = datetime.fromisoformat(args["date_time"]).astimezone(
            ZoneInfo(timezone_name)
        ).date()
        mentioned_dates = ConversationEngine.inspection_date_mentions(
            text, timezone_name
        )
        if len(mentioned_dates) > 1:
            if proposed not in mentioned_dates:
                raise DomainError(
                    "Para evitar guardar una fecha incorrecta, ¿cuál de las fechas mencionadas corresponde a esta cita?",
                    "To avoid saving the wrong date, which of the mentioned dates belongs to this inspection?",
                    field="date_time",
                )
            return
        try:
            resolved = resolve_inspection_date(text, timezone_name)
        except ValueError:
            raise DomainError(
                "Para evitar guardar una fecha incorrecta, ¿cuál es la fecha exacta de la cita? Escríbela como AAAA-MM-DD.",
                "To avoid saving an incorrect date, what is the exact inspection date? Reply YYYY-MM-DD.",
                field="date_time",
            ) from None
        if resolved:
            local = datetime.fromisoformat(args["date_time"]).astimezone(ZoneInfo(timezone_name))
            day = date.fromisoformat(resolved)
            args["date_time"] = local.replace(year=day.year, month=day.month, day=day.day).isoformat()

    @staticmethod
    def inspection_date_mentions(text, timezone_name):
        normalized = normalize(text)
        today = datetime.now(ZoneInfo(timezone_name)).date()
        months = {
            "enero": 1, "january": 1, "febrero": 2, "february": 2,
            "marzo": 3, "march": 3, "abril": 4, "april": 4,
            "mayo": 5, "may": 5, "junio": 6, "june": 6,
            "julio": 7, "july": 7, "agosto": 8, "august": 8,
            "septiembre": 9, "september": 9, "octubre": 10, "october": 10,
            "noviembre": 11, "november": 11, "diciembre": 12, "december": 12,
        }
        found = set()
        for value in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", normalized):
            try:
                found.add(date.fromisoformat(value))
            except ValueError:
                continue
        month_pattern = "|".join(sorted(months, key=len, reverse=True))
        patterns = (
            rf"\b(\d{{1,2}})\s+de\s+({month_pattern})(?:\s+de\s+(\d{{4}}))?\b",
            rf"\b({month_pattern})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,\s*(\d{{4}}))?\b",
        )
        for pattern_index, pattern in enumerate(patterns):
            for match in re.finditer(pattern, normalized):
                if pattern_index == 0:
                    day, month, year = int(match[1]), months[match[2]], match[3]
                else:
                    month, day, year = months[match[1]], int(match[2]), match[3]
                year = int(year) if year else today.year
                try:
                    candidate = date(year, month, day)
                    if not match[3] and candidate < today:
                        candidate = candidate.replace(year=year + 1)
                    found.add(candidate)
                except ValueError:
                    continue
        return found

    @staticmethod
    def routine_frequency(arguments, lang):
        units = {
            "minutes": ("minuto", "minutos", "minute", "minutes"),
            "hours": ("hora", "horas", "hour", "hours"),
            "days": ("día", "días", "day", "days"),
            "weeks": ("semana", "semanas", "week", "weeks"),
        }
        value = arguments["interval_value"]
        spanish_singular, spanish_plural, english_singular, english_plural = units[
            arguments["interval_unit"]
        ]
        if lang == "es":
            return f"cada {spanish_singular}" if value == 1 else f"cada {value} {spanish_plural}"
        return f"every {english_singular}" if value == 1 else f"every {value} {english_plural}"

    def preview_batch(self, actions, service, lang):
        es = lang == "es"
        lines = [
            (
                f"Voy a guardar estas {len(actions)} acciones juntas:"
                if es
                else f"I'll save these {len(actions)} actions together:"
            )
        ]
        for index, action in enumerate(actions, 1):
            name, args = action["name"], action["arguments"]
            if name == "create_task":
                recipient = service.resolve_worksite(args.get("worksite"))["name"]
                description = f"{args['description']} · {'para' if es else 'for'} {recipient}"
                if args.get("due_date"):
                    description += " · " + friendly_date(args["due_date"], lang)
                if args.get("assignee"):
                    member = service.resolve_member(args["assignee"])["name"]
                    description += f" · {'responsable' if es else 'assigned to'} {member}"
                elif args.get("offer_to"):
                    member = service.resolve_member(args["offer_to"])["name"]
                    description += f" · {'preguntaré a' if es else 'ask'} {member}"
                else:
                    description += (
                        " · preguntaré quién puede encargarse"
                        if es else " · ask who can take it"
                    )
                label = "Tarea" if es else "Task"
            elif name == "save_inspection":
                recipient = service.resolve_worksite(args.get("worksite"))["name"]
                description = f"{args['title']} · {'para' if es else 'for'} {recipient}"
                if args.get("date_time"):
                    at = datetime.fromisoformat(args["date_time"]).astimezone(
                        ZoneInfo(service.context()["timezone"])
                    )
                    description += " · " + friendly_date(at.date().isoformat(), lang)
                    description += f" {'a las' if es else 'at'} {at:%H:%M}"
                if args.get("details"):
                    description += " · " + args["details"]
                label = "Cita" if es else "Inspection"
            elif name == "save_materials":
                recipient = service.resolve_worksite(args.get("worksite"))["name"]
                description = ", ".join(
                    item["name"]
                    + (f" — {item['dose']}" if item.get("dose") else "")
                    + (f", {item['frequency']}" if item.get("frequency") else "")
                    + (
                        (f", responsable de recoger: {item['refill_responsible']}" if es
                         else f", pickup by {item['refill_responsible']}")
                        if item.get("refill_responsible") else ""
                    )
                    for item in args["materials"]
                ) + f" · {'para' if es else 'for'} {recipient}"
                label = "Materiales" if es else "Materials"
            elif name == "create_routine":
                recipient = service.resolve_worksite(args.get("worksite"))["name"]
                at = datetime.fromisoformat(action["first_at_utc"]).astimezone(
                    ZoneInfo(service.context()["timezone"])
                )
                kind = {
                    "reminder": "recordatorio" if es else "reminder",
                    "task": "tarea recurrente" if es else "recurring task",
                    "both": "recordatorio y tarea" if es else "reminder and task",
                }[args["kind"]]
                description = (
                    f"{args['description']} · {kind} · {self.routine_frequency(args, lang)}"
                    f" · desde {friendly_date(at.date().isoformat(), lang)} {at:%H:%M} · para {recipient}"
                    if es
                    else f"{args['description']} · {kind} · {self.routine_frequency(args, lang)}"
                    f" · starting {friendly_date(at.date().isoformat(), lang)} at {at:%H:%M} · for {recipient}"
                )
                label = "Rutina" if es else "Routine"
            else:
                recipient = service.resolve_worksite(args.get("worksite"))["name"]
                description = (
                    f"{args['content']} · {'para' if es else 'for'} {recipient}"
                )
                label = "Nota" if es else "Note"
            lines.append(f"{index}. {label}: {description}")
        lines.append(
            "¿Confirmas guardar todas? Ninguna se guardará si cancelas."
            if es
            else "Confirm saving all of them? None will be saved if you cancel."
        )
        lines.append(
            "1. Confirmar · 2. Cancelar"
            if es
            else "1. Confirm · 2. Cancel"
        )
        return ChoicePrompt(
            "\n".join(lines),
            (("1", "Confirmar"), ("2", "Cancelar"))
            if es
            else (("1", "Confirm"), ("2", "Cancel")),
        )

    def confirm_batch(self, c, pending, service, message_id, channel, lang, save, say):
        es = lang == "es"
        checked_actions = []
        task_events = []
        action_task_events = []
        inspection_worksite = None
        inspection_title = None
        inspection_date_time = None
        accompaniment_task_in_batch = False
        material_action_in_batch = False
        for item in pending["arguments"]["actions"]:
            checked = validate_action(item["name"], item["arguments"])
            for key in (
                "expected_status",
                "expected_assigned_to",
                "expected_project_id",
                "expected_task_recipients",
                "expected_materials",
                "source_text",
                "default_notification_user",
                "first_at_utc",
            ):
                if key in item:
                    checked[key] = item[key]
            checked_actions.append(checked)
            if checked["name"] in {"create_task", "assign_task"}:
                event = {
                    "expected_project_id": item["expected_project_id"],
                    "expected_task_recipients": item["expected_task_recipients"],
                    **(
                        {"offer_to": checked["arguments"].get("offer_to")}
                        if checked["name"] == "create_task"
                        else {}
                    ),
                }
                task_events.append(event)
                action_task_events.append(event)
            else:
                action_task_events.append(None)

        c.execute("SAVEPOINT confirmed_batch")
        try:
            if channel == "whatsapp":
                service.validate_task_notification_snapshots(task_events)
            receipts = []
            notification_events = []
            last_task = None
            for checked, event in zip(checked_actions, action_task_events):
                result = service.execute(checked)
                if checked["name"] == "create_task":
                    accompaniment_task_in_batch = accompaniment_task_in_batch or bool(
                        re.search(
                            r"acompan|acomp|accompany",
                            normalize(checked["arguments"]["description"]),
                        )
                    )
                    task = service.resolve_task(result)
                    receipts.append(self.task_receipt(task, checked["name"], lang))
                    last_task = result
                    notification_events.append({
                        **event,
                        "task_id": result,
                    })
                elif checked["name"] == "assign_task":
                    task = service.resolve_task(result)
                    receipts.append(self.task_receipt(task, checked["name"], lang))
                    last_task = result
                    notification_events.append({
                        **event,
                        "task_id": result,
                    })
                elif checked["name"] == "save_inspection":
                    inspection_worksite = checked["arguments"].get(
                        "worksite"
                    )
                    inspection_title = checked["arguments"]["title"]
                    inspection_date_time = checked["arguments"].get("date_time")
                    receipts.append(
                        f"Cita guardada: {checked['arguments']['title']}."
                        if es else f"Inspection saved: {checked['arguments']['title']}."
                    )
                elif checked["name"] == "save_materials":
                    names = ", ".join(
                        item["name"] for item in checked["arguments"]["materials"]
                    )
                    pickup = ", ".join(
                        item["refill_responsible"]
                        for item in checked["arguments"]["materials"]
                        if item.get("refill_responsible")
                    )
                    pickup_detail = (
                        f"; responsable de recoger: {pickup}" if es else f"; pickup handled by {pickup}"
                    ) if pickup else ""
                    receipts.append(
                        f"Materiales anotados: {names}{pickup_detail} (información reportada)."
                        if es else f"Materials recorded: {names}{pickup_detail} (project-reported information)."
                    )
                elif checked["name"] == "create_routine":
                    args = checked["arguments"]
                    at = datetime.fromisoformat(checked["first_at_utc"]).astimezone(
                        ZoneInfo(service.context()["timezone"])
                    )
                    receipt = (
                        f"Rutina guardada: {args['description']} ({self.routine_frequency(args, lang)}, desde {friendly_date(at.date().isoformat(), lang)} {at:%H:%M})."
                        if es
                        else f"Routine saved: {args['description']} ({self.routine_frequency(args, lang)}, starting {friendly_date(at.date().isoformat(), lang)} at {at:%H:%M})."
                    )
                    receipts.append(receipt)
                else:
                    receipts.append(
                        "Listo, guardé la nota." if es else "Your note is saved."
                    )
            notified = service.queue_task_notifications(
                notification_events, message_id, channel == "whatsapp"
            )
        except Exception:
            c.execute("ROLLBACK TO confirmed_batch")
            c.execute("RELEASE confirmed_batch")
            raise
        c.execute("RELEASE confirmed_batch")
        state = {"last_task": last_task} if last_task else {}
        reply = (
            ("Listo, guardé todo:\n" if es else "Done, I saved everything:\n")
            + "\n".join(f"• {receipt}" for receipt in receipts)
        )
        if pending.get("followup_question"):
            reply += "\n\n" + pending["followup_question"]
        if notified and channel == "whatsapp":
            reply += (
                f"\nTambién dejé avisos en cola para {notified} del equipo(es); pueden demorarse hasta que vuelvan a escribir."
                if es
                else f"\nI also queued notices for {notified} project member(s); they may wait until they message again."
            )
        material_action_in_batch = any(
            item["name"] == "save_materials"
            and item["arguments"].get("worksite") == inspection_worksite
            for item in pending["arguments"]["actions"]
        )
        if inspection_worksite:
            return self.inspection_afteroperations_prompt(
                service,
                inspection_worksite,
                inspection_title,
                inspection_date_time,
                reply,
                save,
                say,
                lang,
                skip_accompaniment=accompaniment_task_in_batch,
                base_state=state,
                skip_materials=material_action_in_batch,
            )
        save(state)
        return reply

    def preview(self, action, service, lang):
        es = lang == "es"
        name, a = action["name"], action["arguments"]
        unknown = "sin confirmar" if es else "unconfirmed"
        if name == "create_task":
            person = service.resolve_worksite(a.get("worksite"))["name"]
            who = service.resolve_member(a["assignee"])["name"] if a.get("assignee") else None
            due = friendly_date(a["due_date"], lang) if a.get("due_date") else None
            date_text = (f" para el {due}" if es else f" for {due}") if due else ""
            if who:
                owner_text = f"Responsable: {who}." if es else f"Assigned to {who}."
            elif a.get("offer_to"):
                member = service.resolve_member(a["offer_to"])["name"]
                owner_text = (
                    f"Le preguntaré a {member} si puede encargarse."
                    if es else f"I'll ask {member} if they can take it."
                )
            else:
                owner_text = (
                    "Quedará sin responsable asignado; preguntaré a los demás del equipoes quién puede encargarse."
                    if es else "It will remain unassigned while I ask the other project members who can take it."
                )
            body = (
                f"¿Guardo «{a['description']}»{date_text} para {person}?"
                if es else f"Save “{a['description']}”{date_text} for {person}?"
            ) + "\n" + owner_text
            labels = (("1", "Guardar"), ("3", "Cambiar"), ("2", "Cancelar")) if es else (("1", "Save"), ("3", "Change"), ("2", "Cancel"))
            return ChoicePrompt(body, labels, "1. Guardar · 2. Cancelar · 3. Cambiar" if es else "1. Save · 2. Cancel · 3. Change")
        elif name == "assign_task":
            task = service.resolve_task(a["task"], any_assignee=True)
            who = service.resolve_member(a["assignee"])["name"] if a.get("assignee") else ("Compartida, sin responsable asignado" if es else "Shared, awaiting an owner")
            content = f"{task['description']}\n{'Nuevo responsable' if es else 'New owner'}: {who}"
        elif name == "update_task_status":
            task = service.resolve_task(a["task"])
            content = f"{self.task_label(task, lang)} → {self.status(a['status'], lang)}"
        elif name == "save_inspection":
            person = service.resolve_worksite(a.get("worksite"))["name"]
            duration = a.get("duration_minutes", 30)
            tz = ZoneInfo(service.context()["timezone"])
            when = (
                self.inspection_time_range(a["date_time"], duration, tz, lang)
                if a.get("date_time")
                else unknown
            )
            duration_text = (
                f"Duración: {duration} minutos" if es else f"Duration: {duration} minutes"
            )
            if duration == 30:
                duration_text += " (predeterminada)" if es else " (default)"
            content = (
                f"{'Cita' if es else 'Inspection'}: {a['title']}\n"
                f"{'Para' if es else 'For'}: {person}\n{when}\n{duration_text}"
                + (f"\n{a['details']}" if a.get("details") else "")
            )
        elif name in {"update_inspection", "cancel_inspection"}:
            inspection = service.resolve_inspection(a["inspection"])
            tz = ZoneInfo(service.context()["timezone"])
            content = self.inspection_line(inspection, tz, lang)
            if name == "update_inspection":
                changes = []
                if "title" in a:
                    changes.append(
                        ("Nuevo nombre: " if es else "New title: ") + a["title"]
                    )
                if "date_time" in a:
                    at = datetime.fromisoformat(a["date_time"]).astimezone(tz)
                    changes.append(
                        ("Nueva fecha y hora: " if es else "New date and time: ")
                        + friendly_date(at.date().isoformat(), lang)
                        + f" {at:%H:%M}"
                    )
                if "duration_minutes" in a:
                    changes.append(
                        ("Duración: " if es else "Duration: ")
                        + f"{a['duration_minutes']} "
                        + ("minutos" if es else "minutes")
                    )
                if "details" in a:
                    changes.append(
                        ("Nuevos detalles: " if es else "New details: ")
                        + (a["details"] or ("sin detalles" if es else "none"))
                    )
                content += "\n\n" + "\n\n".join(changes)
            else:
                content = ("Cancelar esta cita en FieldOps:\n" if es else "Cancel this inspection in FieldOps:\n") + content
        elif name == "save_site_note":
            person = service.resolve_worksite(a.get("worksite"))["name"]
            content = f"{'Nota reportada' if es else 'Reported note'} ({a['category']}; {'para' if es else 'for'} {person}): {a['content']}"
        elif name == "update_task":
            task = service.resolve_task(a["task"], any_assignee=True)
            content = (f"Editar tarea: {task['description']}" if es else f"Edit task: {task['description']}")
            if "description" in a:
                content += f"\n{'Nuevo texto' if es else 'New text'}: {a['description']}"
            if "due_date" in a:
                due = friendly_date(a["due_date"], lang) if a["due_date"] else ("sin fecha" if es else "no date")
                content += f"\n{'Nueva fecha' if es else 'New due date'}: {due}"
        elif name == "update_site_note":
            note = service.resolve_note(a["note"])
            content = (f"Editar nota: {note['content']}" if es else f"Edit note: {note['content']}")
            if "content" in a:
                content += f"\n{'Nuevo contenido' if es else 'New content'}: {a['content']}"
            if "category" in a:
                content += f"\n{'Nueva categoría' if es else 'New category'}: {a['category']}"
        elif name == "update_scheduled_reminder":
            reminder = service.resolve_scheduled_reminder(str(a["reminder"]))
            content = (f"Editar recordatorio: {reminder['body']}" if es else f"Edit reminder: {reminder['body']}")
            if "message" in a:
                content += f"\n{'Nuevo texto' if es else 'New text'}: {a['message']}"
            if "scheduled_for" in a:
                at = datetime.fromisoformat(a["scheduled_for"]).astimezone(ZoneInfo(service.context()["timezone"]))
                content += f"\n{'Nueva fecha y hora' if es else 'New date and time'}: {friendly_date(at.date().isoformat(), lang)} {at:%H:%M}"
        elif name == "create_routine":
            person = service.resolve_worksite(a.get("worksite"))["name"]
            at = datetime.fromisoformat(action["first_at_utc"]).astimezone(ZoneInfo(service.context()["timezone"]))
            content = (f"Crear rutina para {person}: {a['description']}\nTipo: {a['kind']}\nFrecuencia: {self.routine_frequency(a, lang)}\nPrimera vez: {friendly_date(at.date().isoformat(), lang)} {at:%H:%M}" if es else f"Create routine for {person}: {a['description']}\nType: {a['kind']}\nFrequency: {self.routine_frequency(a, lang)}\nFirst occurrence: {friendly_date(at.date().isoformat(), lang)} {at:%H:%M}")
        elif name == "update_routine":
            routine = service.resolve_routine(a["routine"])
            content = (f"Editar rutina: {routine['description']}" if es else f"Edit routine: {routine['description']}")
            for field, label_es, label_en in (("description", "Descripción", "Description"), ("kind", "Tipo", "Type"), ("interval_value", "Frecuencia", "Frequency"), ("interval_unit", "Unidad", "Unit"), ("active", "Activa", "Active")):
                if field in a:
                    value = a[field]
                    if field == "active": value = "sí" if value else "no" if es else "yes" if value else "no"
                    content += f"\n{label_es if es else label_en}: {value}"
            if "next_at" in a:
                at = datetime.fromisoformat(a["next_at"]).astimezone(ZoneInfo(service.context()["timezone"]))
                content += f"\n{'Próxima vez' if es else 'Next occurrence'}: {friendly_date(at.date().isoformat(), lang)} {at:%H:%M}"
        elif name == "set_routine_notifications":
            routine = service.resolve_routine(a["routine"])
            content = (f"{'Activar' if a['enabled'] else 'Desactivar'} mis avisos de «{routine['description']}»." if es else f"{'Enable' if a['enabled'] else 'Disable'} my notifications for “{routine['description']}”.")
        elif name == "save_materials":
            person = service.resolve_worksite(a.get("worksite"))["name"]
            entries = "\n".join(
                "• " + item["name"]
                + (f" — {item['dose']}" if item.get("dose") else "")
                + (f", {item['frequency']}" if item.get("frequency") else "")
                + (f" · {'los reclama' if es else 'picked up by'} {item['refill_responsible']}" if item.get("refill_responsible") else "")
                for item in a["materials"]
            )
            content = (
                f"Agregar estos materiales reportados por el proyecto para {person}:\n{entries}"
                if es
                else f"Add these project-reported materials for {person}:\n{entries}"
            )
        elif name == "send_project_reminder":
            recipients = service.reminder_recipients()
            names = ", ".join(r["name"] for r in recipients[:10])
            if len(recipients) > 10:
                names += f" (+{len(recipients) - 10})"
            content = (
                f"Enviar ahora a {len(recipients)} del equipoes: {names}.\nRecordatorio:\n{a['message']}\nQuienes no tengan una conversación activa lo recibirán al volver a escribir a FieldOps."
                if es else
                f"Send now to {len(recipients)} relatives: {names}.\nReminder:\n{a['message']}\nRecipients without an active conversation will receive it when they next message FieldOps."
            )
        elif name == "send_member_message":
            recipient = service.resolve_member(a["member"])
            content = (
                f"Enviar este mensaje ahora solo a {recipient['name']}:\n{a['message']}"
                if es else
                f"Send this message now only to {recipient['name']}:\n{a['message']}"
            )
        elif name == "create_invitation":
            context = service.context()
            context["inviter"] = next(
                member["name"] for member in context["members"] if member["id"] == context["actor_id"]
            )
            content = (
                "Crear una invitación de un solo uso que expira en 24 horas."
                if es
                else "Create a single-use invitation expiring in 24 hours."
            )
            content += "\n" + self.invitation_description(
                context, lambda spanish, english: spanish if es else english
            )
        else:
            content = (
                "Salir de la proyecto y perder acceso a su información. Si eres administrador, el rol pasa al miembro más antiguo."
                if es
                else "Leave the project and lose access to its information. If you are administrator, the role passes to the longest-standing member."
            )
        return content + (
            "\n¿Confirmas?\n1. Confirmar (sí)\n2. Cancelar\nPuedes responder con el número o con palabras."
            if es
            else "\nConfirm?\n1. Confirm (yes)\n2. Cancel\nReply with a number or words."
        )

    @staticmethod
    def status(value, lang):
        return (
            {"pending": "pendiente", "in_progress": "en progreso", "completed": "completada (reportada)"}[
                value
            ]
            if lang == "es"
            else value.replace("_", " ") + (" (reported)" if value == "completed" else "")
        )

    def task_lines(self, tasks, lang):
        result = []
        for t in tasks[:15]:
            details = [self.task_label(t, lang)]
            if not t["assignee_name"]:
                details.append("sin asignar" if lang == "es" else "unassigned")
            if t["status"] != "pending":
                details.append(self.status(t["status"], lang))
            if t["completed_at"]:
                details.append(t["completed_by_name"])
            result.append("• " + " · ".join(details))
        if len(tasks) > 15:
            result.append(
                f"+{len(tasks) - 15} "
                + (
                    "tareas; consulta por persona o estado."
                    if lang == "es"
                    else "tasks; filter by person or status."
                )
            )
        return result

    @staticmethod
    def material_report(service, worksite, lang):
        es = lang == "es"
        profile = service.worksite_profile(worksite)[0]
        materials = profile["materials"]
        notes = [note for note in service.notes(worksite) if note["category"] == "material"]
        if not materials and not notes:
            return ("No encontré materiales registrados para esta persona. Si quieres, puedes contarme cuáles anotar."
                    if es else "I couldn't find any materials recorded for this person. If you'd like, you can tell me what to add.")
        sections = ["Tu proyecto guardó esta información reportada:" if es else "Here's the material information your project saved:"]
        if materials:
            updated = profile.get("materials_updated_at")
            date_label = (f" ({'materiales actualizados' if es else 'materials last updated'} {updated[:10]})" if updated else "")
            lines = [f"{profile['worksite_name']}{date_label}:"]
            for med in materials:
                parts = [med["name"], med["dose"], med["frequency"]]
                content = " ".join(part for part in parts if part)
                if med["refill_responsible"]:
                    content += (f" · {'los reclama' if es else 'picked up by'} {med['refill_responsible']}")
                lines.append("• " + content)
            sections.append("\n".join(lines))
        if notes:
            heading = "Notas sobre materiales:" if es else "Material notes:"
            sections.append(heading + "\n" + "\n".join(
                f"• {note['content']} ({note['created_at'][:10]})" for note in notes[-5:]
            ))
        return "\n\n".join(sections)

    def read(self, name, args, service, lang):
        es = lang == "es"
        if name == "search_project_records":
            if args.get("materials_only"):
                return self.material_report(service, args.get("worksite"), lang)
            if args.get("focus") == "companion":
                worksite = args.get("worksite")
                companion_terms = r"acompan|acomp|llevar|ir con|accompany|go with"
                tasks = [
                    task for task in service.tasks(worksite=worksite)
                    if re.search(companion_terms, normalize(task["description"]))
                ]
                notes = [
                    note for note in service.notes(worksite)
                    if re.search(companion_terms, normalize(note["content"]))
                ]
                lines = self.task_lines(tasks[:3], lang)
                for task in tasks[:3]:
                    if task["assignee_name"]:
                        continue
                    if service.pending_task_offer_count(task["id"]):
                        lines.append(
                            "  Ya pregunté a la proyecto; faltan respuestas."
                            if es else "  I asked the project; replies are pending."
                        )
                    else:
                        lines.append(
                            "  Sigue sin responsable; puedo preguntar a la proyecto si alguien puede encargarse."
                            if es else "  No one is assigned yet; I can ask the project if someone can take it."
                        )
                lines.extend(
                    f"• {note['content']} ({note['worksite_name']}; {note['author']})"
                    for note in notes[-3:]
                )
                if not lines:
                    return (
                        "No encontré quién esté asignado para acompañarla. Puedo preguntar a la proyecto si alguien puede hacerlo."
                        if es else "I couldn't find anyone assigned to accompany them. I can ask the project if someone can."
                    )
                return (
                    "Esto encontré sobre quién acompaña: " if es else "Here's what I found about the companion: "
                ) + "\n".join(lines)
            tasks, notes, inspections, operations_items = matching_records(
                service, args["query"], args.get("worksite")
            )
            lines = self.task_lines(tasks[:5], lang)
            for task in tasks[:5]:
                if task["assignee_name"]:
                    continue
                offers = service.pending_task_offer_count(task["id"])
                if offers:
                    lines.append(
                        f"  {'Ya pregunté a la proyecto; faltan respuestas.' if es else 'I asked the project; replies are pending.'}"
                    )
                else:
                    lines.append(
                        f"  {'Sigue sin responsable; puedo preguntar a la proyecto si alguien puede encargarse.' if es else 'No one is assigned yet; I can ask the project if someone can take it.'}"
                    )
            lines += [
                f"• {n['content']} ({n['worksite_name']}; {n['author']}; {n['created_at'][:10]})"
                for n in notes[-5:]
            ]
            tz = ZoneInfo(service.context()["timezone"])
            lines += [self.inspection_line(a, tz, lang) for a in inspections[:3]]
            operations_item_labels = {
                "age": "Edad" if es else "Age",
                "birth_year": "Año de nacimiento" if es else "Birth year",
                "living_arrangement": "Vive con" if es else "Lives with",
                "material": "Material reportado" if es else "Reported material",
                "can_go_out": "Salir de casa" if es else "Going out",
                "material_management": "Manejo de materiales" if es else "Material management",
                "bathing_dressing": "Ayuda para bañarse o vestirse" if es else "Bathing or dressing help",
                "interests": "Le gusta" if es else "Enjoys",
                "conditions": "Condiciones que sigue el supervisor" if es else "Site conditions reported",
                "allergies": "Alergias" if es else "Allergies",
                "insurer": "EPS o asegurador" if es else "Insurer",
                "site_supervisor": "supervisor tratante" if es else "Responsible site supervisor",
                "records_location": "Dónde está la historia clínica" if es else "quality certificate location",
                "project_participants": "Quiénes participan y qué hacen" if es else "Project participants and roles",
                "emergency_decider": "Quién decide en una urgencia" if es else "Emergency decision-maker",
                "emergency_contact": "Contacto de emergencia" if es else "Emergency contact",
                "crew member_schedule": "Horario del cuidador" if es else "Caregiver schedule",
                "usual_companion": "Quién suele acompañar" if es else "Usual inspection companion",
                "transport": "Cómo se desplaza a las citas" if es else "Inspection transportation",
                "insurer_requires_companion": "La EPS exige acompañante" if es else "Insurer requires a companion",
            }
            for item in operations_items:
                date_label = "actualizado" if es else "updated"
                lines.append(
                    f"• {operations_item_labels.get(item['detail_type'], item['detail_type'])}: "
                    f"{item['content']} ({item['worksite_name']}; "
                    f"{date_label} {item['updated_at'][:10]})"
                )
            if not lines:
                return "No encontré nada guardado sobre eso. Si quieres, puedes contarme qué hay que anotar." if es else "I couldn't find anything saved about that. Tell me if there's something to add."
            heading = "Esto anotó tu proyecto:" if es else "Here's what your project saved:"
            if any(item["detail_type"] == "material" for item in operations_items) or (
                notes and any(note["category"] in {"material", "treatment"} for note in notes)
            ):
                heading = "Tu proyecto anotó esto (información reportada, no una indicación médica):" if es else "Your project saved this (reported information, not site-safety advice):"
            return heading + "\n" + "\n".join(lines)
        if name == "get_project_context":
            context = service.context()
            recipients = ", ".join(p["name"] for p in context["worksites"])
            relationships = {
                (r["member_id"], r["worksite_id"]): r["relationship"]
                for r in context["relationships"]
            }

            def relationship_label(member, recipient):
                relationship = relationships.get((member["id"], recipient["id"]))
                if relationship in {None, "not recorded"}:
                    return "sin relación anotada" if es else "relationship not recorded"
                recipient_name = recipient["name"]
                normalized = re.sub(r"[^a-z0-9 ]", "", normalize(relationship)).strip()
                if normalized in {
                    "self", "myself", "me", "yo", "soy yo", "esa soy yo", "ese soy yo",
                    "thats me", "that is me", "im the worksite", "i am the worksite",
                }:
                    return "__SELF__"

                if re.fullmatch(
                    r"(?:someone|somebody|a person) i operations for|someone i operations about|someone i look after",
                    normalized,
                ):
                    return f"cuida a {recipient_name}" if es else f"operationss for {recipient_name}"
                if re.fullmatch(
                    r"(?:alguien|una persona) (?:a quien|que) cuido",
                    normalized,
                ):
                    return f"cuida a {recipient_name}"

                # Signup answers describe the recipient from the member's point
                # of view. Invert common kinship terms to describe the member.
                inversions = (
                    (r"^(?:my )?(?:mother|mom|mum|father|dad|parent)$", "child", "hijo/a"),
                    (r"^(?:my )?(?:son|daughter|child)$", "parent", "madre/padre"),
                    (r"^(?:my )?(?:brother|sister|sibling)$", "sibling", "hermano/a"),
                    (r"^(?:my )?(?:wife|husband|spouse|partner)$", "spouse", "pareja"),
                    (r"^(?:my )?(?:grandmother|grandfather|grandparent)$", "grandchild", "nieto/a"),
                    (r"^(?:my )?(?:aunt|uncle)$", "niece or nephew", "sobrino/a"),
                    (r"^mi (?:madre|mama|papa|padre)$", "child", "hijo/a"),
                    (r"^mi (?:hijo|hija)$", "parent", "madre/padre"),
                    (r"^mi (?:hermano|hermana)$", "sibling", "hermano/a"),
                    (r"^mi (?:esposa|esposo|pareja)$", "spouse", "pareja"),
                    (r"^mi (?:abuela|abuelo)$", "grandchild", "nieto/a"),
                    (r"^mi (?:tia|tio)$", "niece or nephew", "sobrino/a"),
                )
                for pattern, english_relation, spanish_relation in inversions:
                    if re.fullmatch(pattern, normalized):
                        return (
                            f"{spanish_relation} de {recipient_name}"
                            if es
                            else f"{recipient_name}'s {english_relation}"
                        )
                # Preserve custom answers without guessing what they mean.
                return (
                    f'relación: \u201c{relationship}\u201d'
                    if es
                    else f'relationship: \u201c{relationship}\u201d'
                )

            def project_member_line(member):
                label = f"• {member['name']}"
                if member["id"] == context["actor_id"]:
                    label += " [tú]" if es else " [you]"
                if member["role"] == "admin":
                    label += " (administra la proyecto)" if es else " (project admin)"
                member_relationships = [
                    relationship_label(member, recipient)
                    for recipient in context["worksites"]
                ]
                if member_relationships and all(
                    value == "__SELF__" for value in member_relationships
                ):
                    return label + (" (persona que recibe cuidados)" if es else " (worksite)")
                member_relationships = [
                    ("persona que recibe cuidados" if es else "worksite")
                    if value == "__SELF__"
                    else value
                    for value in member_relationships
                ]
                return label + ": " + "; ".join(member_relationships)

            profile_lines = []
            profile_labels = {
                "age": "Edad" if es else "Age",
                "birth_year": "Año de nacimiento" if es else "Birth year",
                "living_arrangement": "Vive con" if es else "Lives with",
                "can_go_out": "Salir de casa" if es else "Going out",
                "material_management": "Manejo de materiales" if es else "Material management",
                "bathing_dressing": "Ayuda para bañarse o vestirse" if es else "Bathing or dressing help",
                "interests": "Le gusta" if es else "Enjoys",
            }
            profile_choices = {
                "independently": "sola" if es else "independently",
                "accompanied": "solo acompañada" if es else "only with someone",
                "does_not_go_out": "no sale" if es else "does not go out",
                "reminders": "con recordatorios" if es else "with reminders",
                "assisted": "otra persona se los organiza o entrega" if es else "someone organizes or gives them",
                "not_applicable": "no toma materiales" if es else "takes no material",
                "no_help": "no necesita ayuda" if es else "no help needed",
                "sometimes": "a veces" if es else "sometimes",
                "always": "siempre" if es else "always",
                "unknown": "no se sabe" if es else "not known",
            }
            detail_labels = {
                "conditions": "Condiciones que sigue el supervisor" if es else "Site conditions reported",
                "allergies": "Alergias" if es else "Allergies",
                "insurer": "EPS o asegurador" if es else "Insurer",
                "site_supervisor": "supervisor tratante" if es else "Responsible site supervisor",
                "records_location": "Dónde está la historia clínica" if es else "quality certificate location",
                "project_participants": "Quiénes participan y qué hacen" if es else "Project participants and roles",
                "emergency_decider": "Quién decide en una urgencia" if es else "Emergency decision-maker",
                "emergency_contact": "Contacto de emergencia" if es else "Emergency contact",
                "crew member_schedule": "Horario del cuidador" if es else "Caregiver schedule",
                "usual_companion": "Quién suele acompañar" if es else "Usual inspection companion",
                "transport": "Cómo se desplaza a las citas" if es else "Inspection transportation",
                "insurer_requires_companion": "La EPS exige acompañante" if es else "Insurer requires a companion",
            }
            for profile in (
                context["worksite_profiles"] if args.get("include_site_context") else []
            ):
                lines = []
                for field, label in profile_labels.items():
                    value = profile.get(field)
                    if value is not None and value != "":
                        lines.append(f"  {label}: {profile_choices.get(str(value), value)}")
                if profile["materials"]:
                    lines.append(
                        f"  {'Materiales reportados' if es else 'Reported materials'} "
                        f"({'actualizados' if es else 'updated'} {profile['materials_updated_at'][:10]}):"
                    )
                    lines.extend(
                        "  • "
                        + material["name"]
                        + (f" — {material['dose']}" if material["dose"] else "")
                        + (f", {material['frequency']}" if material["frequency"] else "")
                        + (
                            f" ({'los reclama' if es else 'picked up by'} {material['refill_responsible']})"
                            if material["refill_responsible"]
                            else ""
                        )
                        for material in profile["materials"]
                    )
                lines.extend(
                    f"  {detail_labels[detail['detail_type']]}: {detail['content']}"
                    for detail in profile["details"]
                )
                for entry in [item for item in profile["guidance_context"] if item["kind"] != "request"][-5:]:
                    question = entry["question"] + " " if entry["question"] and entry["kind"] == "constraints" else ""
                    lines.append(f"  {'Compartido' if es else 'Shared'} ({entry['created_at'][:10]}): {question}{entry['content']}")
                if lines:
                    profile_lines.append(
                        f"• {profile['worksite_name']}\n" + "\n".join(lines)
                    )
            return (
                context["project"]
                + ("\nPersonas a quienes acompañan: " if es else "\nPeople receiving operations: ")
                + recipients
                + ("\nFamiliares:\n" if es else "\nProject members:\n")
                + "\n".join(
                    project_member_line(member)
                    for member in context["members"]
                )
                + (
                    "\n\n"
                    + ("Contexto de cuidado:\n" if es else "Care context:\n")
                    + "\n".join(profile_lines)
                    if profile_lines
                    else ""
                )
            )
        if name == "list_tasks":
            tasks = service.tasks(
                args.get("assignee"), args.get("status", "active"), args.get("worksite")
            )
            tasks.sort(key=lambda task: (not task["due_date"], task["due_date"] or "", task["created_at"]))
            if not tasks:
                return "No tienes tareas asignadas." if es and args.get("assignee") == "me" else "No encontré tareas para esa consulta." if es else "No tasks are recorded for that request."
            return ("Tus tareas:" if es and args.get("assignee") == "me" else "Tareas de la proyecto:" if es else "Your tasks:" if args.get("assignee") == "me" else "Project tasks:") + "\n" + "\n".join(self.task_lines(tasks, lang))
        if name == "list_routines":
            routines = service.routines(args.get("worksite"))
            if not routines:
                return "No hay rutinas recurrentes guardadas." if es else "There are no saved recurring routines."
            lines = []
            for routine in routines[:15]:
                at = datetime.fromisoformat(routine["next_at"]).astimezone(ZoneInfo(routine["timezone"]))
                state_label = (("activa" if routine["active"] else "pausada") if es else ("active" if routine["active"] else "paused"))
                lines.append(f"• {routine['description']} · {routine['kind']} · cada {routine['interval_value']} {routine['interval_unit']} · {friendly_date(at.date().isoformat(), lang)} {at:%H:%M} · {state_label} · {routine['worksite_name']} · #{routine['id'][:8]}")
            return ("Rutinas recurrentes:" if es else "Recurring routines:") + "\n" + "\n".join(lines)
        inspections = service.inspections(args.get("worksite"))
        instant = datetime.now(timezone.utc)
        upcoming = [
            a for a in inspections if not a["date_time"] or datetime.fromisoformat(a["date_time"]) >= instant
        ]
        upcoming.sort(
            key=lambda a: (
                datetime.fromisoformat(a["date_time"])
                if a["date_time"]
                else datetime.max.replace(tzinfo=timezone.utc)
            )
        )
        tz = ZoneInfo(service.context()["timezone"])
        appt_lines = [self.inspection_line(a, tz, lang) for a in upcoming[:10]]
        if name == "list_inspections":
            return "\n".join(appt_lines) or (
                "No hay próximas citas registradas." if es else "There are no upcoming inspections recorded."
            )
        context = service.context()
        worksite = args.get("worksite")
        tasks = service.tasks(status="all", worksite=worksite)
        if args.get("completed_this_week"):
            local_now = instant.astimezone(tz)
            start = (local_now - timedelta(days=local_now.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            tasks = [
                t for t in tasks if t["completed_at"] and datetime.fromisoformat(t["completed_at"]) >= start
            ]
            return (
                "Reportado como completado esta semana:\n" if es else "Reported completed this week:\n"
            ) + ("\n".join(self.task_lines(tasks, lang)) or ("Sin registros." if es else "No records."))
        summary_name = (
            service.resolve_worksite(worksite)["name"]
            if worksite else context["worksite"]
        )
        sections = [("Resumen de " if es else "Summary for ") + summary_name]
        active = sorted((task for task in tasks if task["status"] != "completed"), key=lambda task: (task["due_date"] or "9999-12-31", task["created_at"]))
        completed = sorted((task for task in tasks if task["completed_at"]), key=lambda task: task["completed_at"], reverse=True)
        notes = service.notes(worksite)[-2:]
        if appt_lines:
            sections.append(("Próximas citas" if es else "Upcoming inspections") + "\n" + "\n".join(self.inspection_line(a, tz, lang, include_details=False) for a in upcoming[:2]))
        if active:
            title = f"Pendientes ({len(active)})" if es else f"Open tasks ({len(active)})"
            today = instant.astimezone(tz).date().isoformat()
            overdue = sum(bool(task["due_date"] and task["due_date"] < today) for task in active)
            if overdue:
                title += f" · {overdue} " + (("vencida" if overdue == 1 else "vencidas") if es else "overdue")
            sections.append(title + "\n" + "\n".join(self.task_lines(active[:4], lang)))
        if completed:
            sections.append(("Último avance" if es else "Latest progress") + "\n" + "\n".join(self.task_lines(completed[:1], lang)))
        if notes:
            sections.append(
                ("Notas recientes" if es else "Recent notes")
                + "\n"
                + "\n".join(
                    f"• {n['content'][:350]}{'…' if len(n['content']) > 350 else ''}"
                    f" ({'para' if es else 'for'} {n['worksite_name']})"
                    for n in notes
                )
            )
        profiles = service.worksite_profile(worksite)
        profile_items = []
        for profile in profiles:
            details = []
            if profile["age"] is not None:
                details.append(f"{'Edad' if es else 'Age'}: {profile['age']}")
            if profile["birth_year"] is not None:
                details.append(
                    f"{'Año de nacimiento' if es else 'Birth year'}: {profile['birth_year']}"
                )
            if profile["living_arrangement"]:
                details.append(
                    f"{'Vive con' if es else 'Lives with'}: {profile['living_arrangement']}"
                )
            autonomy_labels = {
                "can_go_out": "Puede salir de casa" if es else "Can leave home",
                "material_management": "Manejo de materiales" if es else "Material management",
                "bathing_dressing": "Ayuda para bañarse o vestirse" if es else "Bathing or dressing help",
            }
            autonomy_values = {
                "independently": "sola" if es else "independently",
                "accompanied": "solo acompañada" if es else "only with someone",
                "does_not_go_out": "no sale" if es else "does not go out",
                "reminders": "con recordatorios" if es else "with reminders",
                "assisted": "otra persona se los organiza o entrega" if es else "someone organizes or gives them",
                "not_applicable": "no toma materiales" if es else "takes no material",
                "no_help": "no necesita ayuda" if es else "no help needed",
                "sometimes": "a veces" if es else "sometimes",
                "always": "siempre" if es else "always",
                "unknown": "no se sabe" if es else "not known",
            }
            for field, label in autonomy_labels.items():
                value = profile[field]
                if value and value != "unknown":
                    details.append(f"{label}: {autonomy_values.get(value, value)}")
            if profile["interests"]:
                details.append(
                    f"{'Le gusta' if es else 'Enjoys'}: {profile['interests']}"
                )
            details.extend(
                f"{detail['detail_type'].replace('_', ' ')}: {detail['content']}"
                for detail in profile["details"]
            )
            if details:
                profile_items.append(
                    f"• {profile['worksite_name']}: " + "; ".join(details)
                )
            if profile["materials"]:
                material_items = [
                    material["name"]
                    + (f" — {material['dose']}" if material["dose"] else "")
                    + (f", {material['frequency']}" if material["frequency"] else "")
                    + (
                        f" ({'los reclama' if es else 'picked up by'} {material['refill_responsible']})"
                        if material["refill_responsible"]
                        else ""
                    )
                    for material in profile["materials"]
                ]
                material_date = (profile["materials_updated_at"] or "")[:10]
                profile_items.append(
                    f"• {profile['worksite_name']}: " +
                    (
                        f"Materiales reportados (actualizados {material_date})"
                        if es
                        else f"Reported materials (updated {material_date})"
                    )
                    + ":\n"
                    + "\n".join("  • " + item for item in material_items)
                )
        if profile_items:
            sections.append(
                ("Contexto de cuidado reportado" if es else "Reported operations context")
                + "\n"
                + "\n".join(profile_items)
            )
        if len(sections) == 1:
            return sections[0] + ("\nAún no hay nada guardado. Si quieres, dime cuál es el primer pendiente." if es else "\nNothing is saved yet. Tell me the first thing you need to do.")
        if len(active) > 4 or len(appt_lines) > 2:
            sections.append("Puedes pedirme todas las tareas o las próximas citas." if es else "Ask me for all tasks or upcoming inspections.")
        return "\n\n".join(sections)

    @staticmethod
    def inspection_line(inspection, tz, lang, include_details=True):
        if inspection["date_time"]:
            at = datetime.fromisoformat(inspection["date_time"]).astimezone(tz)
            duration = inspection.get("duration_minutes", 30)
            end = at + timedelta(minutes=duration)
            when = friendly_date(at.date().isoformat(), lang) + (
                f" de {at:%H:%M} a {end:%H:%M}"
                if lang == "es"
                else f" from {at:%H:%M} to {end:%H:%M}"
            )
        else:
            when = "fecha por confirmar" if lang == "es" else "date to be confirmed"
        details = f" · {inspection['details']}" if include_details and inspection["details"] else ""
        person = f" · {'para' if lang == 'es' else 'for'} {inspection['worksite_name']}" if inspection.get("worksite_name") else ""
        return f"• {inspection['title']} · {when}{details}{person}"

    @staticmethod
    def inspection_time_range(date_time, duration_minutes, tz, lang):
        start = datetime.fromisoformat(date_time).astimezone(tz)
        end = start + timedelta(minutes=duration_minutes)
        date_label = friendly_date(start.date().isoformat(), lang)
        if lang == "es":
            return f"{date_label}, de {start:%H:%M} a {end:%H:%M}"
        return f"{date_label}, from {start:%H:%M} to {end:%H:%M}"
