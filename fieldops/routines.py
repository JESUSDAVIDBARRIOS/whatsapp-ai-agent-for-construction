"""Recurring project routines and their durable WhatsApp deliveries."""

from datetime import datetime, timedelta, timezone
import unicodedata
from zoneinfo import ZoneInfo

from fieldops.db import now, uid

_INTERVAL_SECONDS = {
    "minutes": 60,
    "hours": 3600,
    "days": 86400,
    "weeks": 604800,
}


def _normalized(value):
    return "".join(
        char for char in unicodedata.normalize("NFD", value.lower())
        if unicodedata.category(char) != "Mn"
    )


def interval_seconds(value, unit):
    return value * _INTERVAL_SECONDS[unit]


def next_occurrence(value, amount, unit, zone):
    current = datetime.fromisoformat(value)
    if unit in {"minutes", "hours"}:
        return (
            current.astimezone(timezone.utc)
            + timedelta(seconds=interval_seconds(amount, unit))
        )
    local = current.astimezone(zone)
    days = amount * (7 if unit == "weeks" else 1)
    return (local + timedelta(days=days)).astimezone(timezone.utc)


def next_weekly_summary(after, zone):
    local = after.astimezone(zone)
    days_until_sunday = (6 - local.weekday()) % 7
    summary = (local + timedelta(days=days_until_sunday)).replace(
        hour=18, minute=0, second=0, microsecond=0
    )
    if summary <= local:
        summary += timedelta(days=7)
    return summary.astimezone(timezone.utc)


def _queue_message(connection, settings, routine, subscribers, body, external_id, stamp, scheduled_for):
    creator = connection.execute(
        "SELECT phone_number FROM users WHERE id=?", (routine["created_by"],)
    ).fetchone()
    if not creator:
        return 0
    cursor = connection.execute(
        "INSERT OR IGNORE INTO messages "
        "(channel,external_id,phone_number,body,response,received_at) "
        "VALUES ('simulator',?,?,?,'[scheduled]',?)",
        (external_id, creator["phone_number"], "[routine notification]", stamp),
    )
    message = connection.execute(
        "SELECT id FROM messages WHERE channel='simulator' AND external_id=?",
        (external_id,),
    ).fetchone()
    if not message:
        raise RuntimeError("Scheduled routine message was not persisted")
    queued = 0
    for recipient in subscribers:
        template = settings.reminder_template_for(recipient["language"])
        template_name, template_language, parameter_name = template or ("", "", "")
        queued += connection.execute(
            "INSERT OR IGNORE INTO outbox "
            "(message_id,phone_number,body,next_attempt,notification_project_id,"
        "notification_kind,notification_actor_id,template_name,template_language,routine_id,"
            "template_parameter_name,scheduled_for) "
        "VALUES (?,?,?,?,?,'reminder',?,?,?,?,?,?)",
            (
                message["id"],
                recipient["phone_number"],
                body,
                datetime.now(timezone.utc).timestamp(),
                routine["project_id"],
                routine["created_by"],
                template_name,
                template_language,
                routine["id"],
                parameter_name,
                scheduled_for,
            ),
        ).rowcount
    return queued


def _subscribers(connection, routine_id, project_id):
    return connection.execute(
        "SELECT u.id,u.phone_number,u.language FROM routine_notifications n "
        "JOIN users u ON u.id=n.user_id "
        "JOIN memberships m ON m.user_id=u.id AND m.project_id=? "
        "WHERE n.routine_id=? AND n.enabled=1 ORDER BY u.id",
        (project_id, routine_id),
    ).fetchall()


def _create_occurrence(connection, settings, routine, due_at, stamp):
    occurrence_id = uid()
    task_id = None
    if routine["kind"] in {"task", "both"}:
        task_id = uid()
        local_due = due_at.astimezone(ZoneInfo(routine["timezone"]))
        assigned = connection.execute(
            "SELECT n.user_id FROM routine_notifications n "
            "JOIN memberships m ON m.user_id=n.user_id AND m.project_id=? "
            "WHERE n.routine_id=? AND n.enabled=1 ORDER BY "
            "CASE WHEN n.user_id=? THEN 0 ELSE 1 END,n.created_at,n.user_id LIMIT 1",
            (routine["project_id"], routine["id"], routine["default_user_id"]),
        ).fetchone()
        connection.execute(
            "INSERT INTO tasks "
            "(id,project_id,worksite_id,description,assigned_to,due_date,created_by,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                task_id,
                routine["project_id"],
                routine["worksite_id"],
                routine["description"],
                assigned["user_id"] if assigned else None,
                local_due.date().isoformat(),
                routine["created_by"],
                stamp,
            ),
        )
    connection.execute(
        "INSERT INTO routine_occurrences (id,routine_id,due_at,task_id,created_at) "
        "VALUES (?,?,?,?,?)",
        (occurrence_id, routine["id"], due_at.isoformat(), task_id, stamp),
    )
    local_due = due_at.astimezone(ZoneInfo(routine["timezone"]))
    time_label = local_due.strftime("%Y-%m-%d %H:%M")
    if task_id and routine["kind"] == "both":
        body = f"Recordatorio y tarea: {routine['description']} ({time_label})."
    elif task_id:
        body = f"Tarea recurrente: {routine['description']} ({time_label})."
    else:
        body = f"Recordatorio: {routine['description']} ({time_label})."
    _queue_message(
        connection,
        settings,
        routine,
        _subscribers(connection, routine["id"], routine["project_id"]),
        body,
        f"routine:{routine['id']}:{due_at.isoformat()}",
        stamp,
        due_at.isoformat(),
    )


def _send_weekly_summary(connection, settings, routine, scheduled_at, stamp):
    start = datetime.fromisoformat(routine["last_summary_at"])
    end = datetime.fromisoformat(scheduled_at)
    counts = connection.execute(
        "SELECT count(*) AS total,"
        "sum(CASE WHEN t.status='completed' THEN 1 ELSE 0 END) AS completed "
        "FROM routine_occurrences o JOIN tasks t ON t.id=o.task_id "
        "WHERE o.routine_id=? AND o.due_at>=? AND o.due_at<?",
        (routine["id"], start.isoformat(), end.isoformat()),
    ).fetchone()
    if counts["total"]:
        completed = counts["completed"] or 0
        body = (
            f"Resumen semanal: {completed} de {counts['total']} tareas de "
            f"«{routine['description']}» completadas."
        )
        _queue_message(
            connection,
            settings,
            routine,
            _subscribers(connection, routine["id"], routine["project_id"]),
            body,
            f"routine-summary:{routine['id']}:{scheduled_at}",
            stamp,
            scheduled_at,
        )
    next_summary = next_weekly_summary(
        datetime.fromisoformat(stamp), ZoneInfo(routine["timezone"])
    )
    connection.execute(
        "UPDATE recurring_routines SET last_summary_at=?,next_summary_at=?,updated_at=? "
        "WHERE id=? AND project_id=?",
        (scheduled_at, next_summary.isoformat(), stamp, routine["id"], routine["project_id"]),
    )


def process_due_routines(db, settings, current=None):
    current = current or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Routine processing time must be timezone-aware")
    current = current.astimezone(timezone.utc)
    stamp = now()
    processed = 0
    with db.transaction() as connection:
        due = connection.execute(
            "SELECT r.*,o.name AS worksite_name "
            "FROM recurring_routines r JOIN worksites o ON o.id=r.worksite_id "
            "WHERE r.active=1 AND r.next_at<=? ORDER BY r.next_at,r.id",
            (current.isoformat(),),
        ).fetchall()
        for row in due:
            routine = dict(row)
            scheduled = datetime.fromisoformat(routine["next_at"])
            next_at = next_occurrence(
                routine["next_at"],
                routine["interval_value"],
                routine["interval_unit"],
                ZoneInfo(routine["timezone"]),
            )
            while next_at <= current:
                scheduled = next_at
                next_at = next_occurrence(
                    next_at.isoformat(),
                    routine["interval_value"],
                    routine["interval_unit"],
                    ZoneInfo(routine["timezone"]),
                )
            _create_occurrence(connection, settings, routine, scheduled, stamp)
            connection.execute(
                "UPDATE recurring_routines SET next_at=?,updated_at=? "
                "WHERE id=? AND active=1",
                (next_at.isoformat(), stamp, routine["id"]),
            )
            processed += 1
        summaries = connection.execute(
            "SELECT r.* FROM recurring_routines r "
            "WHERE r.active=1 AND r.kind IN ('task','both') AND r.next_summary_at<=? "
            "ORDER BY r.next_summary_at,r.id",
            (current.isoformat(),),
        ).fetchall()
        for row in summaries:
            _send_weekly_summary(
                connection, settings, dict(row), row["next_summary_at"], stamp
            )
            processed += 1
    return processed


def process_due_inspection_followups(db, settings, current=None):
    """Queue check-ins for assigned companions and the worksite."""
    current = current or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Inspection follow-up processing time must be timezone-aware")
    current = current.astimezone(timezone.utc)
    stamp = now()
    queued = 0
    with db.transaction() as connection:
        rows = connection.execute(
            "SELECT f.inspection_id,f.due_at,a.project_id,a.worksite_id,a.title,"
            "a.date_time,o.name AS worksite_name,fa.timezone "
            "FROM inspection_followups f JOIN inspections a ON a.id=f.inspection_id "
            "JOIN worksites o ON o.id=a.worksite_id "
            "JOIN projects fa ON fa.id=a.project_id "
            "WHERE f.completed_at IS NULL AND f.outbox_id IS NULL AND f.due_at<=? "
            "AND a.id NOT IN (SELECT inspection_id FROM inspection_cancellations) "
            "ORDER BY f.due_at,f.inspection_id",
            (current.isoformat(),),
        ).fetchall()
        for row in rows:
            followup = dict(row)
            inspection_day = datetime.fromisoformat(followup["date_time"]).astimezone(
                ZoneInfo(followup["timezone"])
            ).date().isoformat()
            inspection_key = _normalized(followup["title"])
            companion_tasks = connection.execute(
                "SELECT DISTINCT u.id,u.phone_number,u.language,t.description "
                "FROM tasks t JOIN users u ON u.id=t.assigned_to "
                "JOIN memberships m ON m.user_id=u.id AND m.project_id=t.project_id "
                "WHERE t.project_id=? AND t.worksite_id=? AND t.due_date=? "
                "AND t.assigned_to IS NOT NULL",
                (followup["project_id"], followup["worksite_id"], inspection_day),
            ).fetchall()
            recipients = {}
            for task in companion_tasks:
                description = _normalized(task["description"])
                if inspection_key in description and (
                    "acomp" in description or "accompany" in description
                ):
                    recipients[task["id"]] = {
                        "id": task["id"],
                        "phone_number": task["phone_number"],
                        "language": task["language"],
                    }
            worksite_users = connection.execute(
                "SELECT u.id,u.phone_number,u.language FROM users u "
                "JOIN memberships m ON m.user_id=u.id AND m.project_id=? "
                "JOIN member_relationships r ON r.user_id=u.id AND r.worksite_id=? "
                "WHERE m.persona='worksite' AND r.relationship='self'",
                (followup["project_id"], followup["worksite_id"]),
            ).fetchall()
            for user in worksite_users:
                recipients[user["id"]] = dict(user)
            if not recipients:
                connection.execute(
                    "UPDATE inspection_followups SET completed_at=?,updated_at=? "
                    "WHERE inspection_id=? AND completed_at IS NULL",
                    (stamp, stamp, followup["inspection_id"]),
                )
                continue
            for recipient in recipients.values():
                followup_key = datetime.fromisoformat(followup["due_at"]).astimezone(
                    timezone.utc
                ).strftime("%Y%m%dT%H%M%SZ")
                external_id = (
                    f"inspection-followup:{followup['inspection_id']}:{recipient['id']}:{followup_key}"
                )
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO messages "
                    "(channel,external_id,phone_number,body,response,received_at) "
                    "VALUES ('simulator',?,?,?,'[scheduled]',?)",
                    (external_id, recipient["phone_number"], "[inspection follow-up]", stamp),
                )
                message = connection.execute(
                    "SELECT id FROM messages WHERE channel='simulator' AND external_id=?",
                    (external_id,),
                ).fetchone()
                if not message:
                    continue
                template = settings.reminder_template_for(recipient["language"])
                template_name, template_language, parameter_name = template or ("", "", "")
                body = (
                    f"\u00bfC\u00f3mo te fue en la cita ({followup['title']})? Cu\u00e9ntame qu\u00e9 te dijeron, "
                    "recomendaciones, cambios, materiales, tratamientos, procedimientos "
                    "o pr\u00f3ximos pasos. Guardar\u00e9 lo que compartas como informaci\u00f3n reportada "
                    "y pedir\u00e9 confirmar cualquier nota o tarea. Puedes responder \u00abnada\u00bb o \u00abluego\u00bb.",
                    f"How did your inspection ({followup['title']}) go? Tell me what they said, "
                    "including recommendations, changes, materials, treatments, procedures "
                    "or next steps. I'll treat it as reported information and ask you to "
                    "confirm any note or task. You can reply 'nothing' or 'later'.",
                )[recipient["language"] == "en"]
                connection.execute(
                    "INSERT OR IGNORE INTO outbox "
                    "(message_id,phone_number,body,next_attempt,notification_project_id,"
                    "notification_kind,notification_actor_id,template_name,template_language,"
                    "template_parameter_name,scheduled_for) "
                    "VALUES (?,?,?,?,?,'reminder',?,?,?,?,?)",
                    (
                        message["id"], recipient["phone_number"], body,
                        datetime.now(timezone.utc).timestamp(), followup["project_id"],
                        recipient["id"], template_name, template_language,
                        parameter_name, followup["due_at"],
                    ),
                )
                outbox_row = connection.execute(
                    "SELECT id FROM outbox WHERE message_id=? AND phone_number=?",
                    (message["id"], recipient["phone_number"]),
                ).fetchone()
                if outbox_row:
                    connection.execute(
                        "INSERT INTO inspection_followup_recipients "
                        "(inspection_id,user_id,outbox_id,created_at) VALUES (?,?,?,?) "
                        "ON CONFLICT(inspection_id,user_id) DO UPDATE SET "
                        "outbox_id=excluded.outbox_id,completed_at=NULL,created_at=excluded.created_at",
                        (followup["inspection_id"], recipient["id"], outbox_row["id"], stamp),
                    )
                    connection.execute(
                        "UPDATE inspection_followups SET outbox_id=?,updated_at=? "
                        "WHERE inspection_id=? AND outbox_id IS NULL",
                        (outbox_row["id"], stamp, followup["inspection_id"]),
                    )
                    queued += cursor.rowcount
    return queued
