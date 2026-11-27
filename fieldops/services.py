"""Trusted application services. Every project operation derives scope from the actor."""

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from fieldops.db import now, uid
from fieldops.presentation import friendly_date
from fieldops.providers import normalize
from fieldops.routines import next_weekly_summary

_RELATIONSHIP_TERMS = {
    "mother": ("mother", "mom", "mama", "madre"),
    "father": ("father", "dad", "papa", "padre"),
    "sibling": ("sibling", "brother", "sister", "hermano", "hermana", "hermanos", "hermanas"),
    "child": (
        "child", "children", "my son", "my daughter", "my children",
        "hijo", "hija", "hijos", "hijas", "mis hijos", "mis hijas",
    ),
    "grandparent": ("grandparent", "grandmother", "grandfather", "grandma", "grandpa", "abuela", "abuelo"),
    "grandchild": ("grandchild", "granddaughter", "grandson", "nieta", "nieto", "nietas", "nietos"),
    "aunt_uncle": ("aunt", "uncle", "tia", "tio", "tias", "tios"),
    "niece_nephew": ("niece", "nephew", "sobrina", "sobrino", "sobrinas", "sobrinos"),
    "partner": ("partner", "spouse", "wife", "husband", "pareja", "esposa", "esposo"),
    "caregiver": ("caregiver", "carer", "someone i care for", "persona que cuido", "cuidador", "cuidadora"),
    "self": ("myself", "that's me", "thats me", "that is me", "soy yo"),
}


def _relationship_categories(text):
    normalized = normalize(text)
    return {
        category
        for category, terms in _RELATIONSHIP_TERMS.items()
        if any(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", normalized) for term in terms)
    }


class DomainError(Exception):
    def __init__(self, es: str, en: str, field=None, choices=()):
        self.es, self.en, self.field = es, en, field
        self.choices = choices
        super().__init__(en)


def code_hash(code):
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def task_words(text):
    words = re.findall(r"\w+", normalize(text))
    return " ".join("compr" if word in {"compra", "comprar"} else word for word in words if word not in {"el", "la", "los", "las", "de", "del"})


class ProjectService:
    def __init__(self, connection, actor_id, demo=False):
        self.c, self.actor, self.demo = connection, actor_id, demo

    def membership(self):
        m = self.c.execute("SELECT * FROM memberships WHERE user_id=?", (self.actor,)).fetchone()
        if not m:
            raise DomainError(
                "Primero crea una familia o únete con una invitación.",
                "Create a project or join with an invitation first.",
            )
        return m

    def scope(self):
        m = self.membership()
        recipients = self.c.execute(
            "SELECT id,consented_at FROM worksites WHERE project_id=? ORDER BY created_at,id",
            (m["project_id"],),
        ).fetchall()
        if not recipients or any(not p["consented_at"] for p in recipients):
            raise DomainError(
                "Falta el consentimiento para compartir información.",
                "Consent to share information is missing.",
            )
        return m["project_id"], recipients[0]["id"] if len(recipients) == 1 else None

    def worksites(self):
        project, _ = self.scope()
        return [
            dict(row)
            for row in self.c.execute(
                "SELECT id,name FROM worksites WHERE project_id=? ORDER BY created_at,id",
                (project,),
            )
        ]

    def resolve_worksite(self, reference=None):
        recipients = self.worksites()
        if reference is None:
            if len(recipients) == 1:
                return recipients[0]
            names = ", ".join(r["name"] for r in recipients)
            raise DomainError(
                f"¿Para quién es? Elige una de estas personas: {names}.",
                f"Who is this for? Choose one of these people: {names}.",
                field="worksite",
                choices=recipients,
            )
        key = normalize(str(reference)).strip(" .!?")
        matches = [
            recipient for recipient in recipients
            if recipient["id"] == reference or normalize(recipient["name"]) == key
        ]
        if not matches and len(key) >= 3:
            matches = [
                recipient for recipient in recipients
                if key in normalize(recipient["name"])
            ]
        if len(matches) != 1:
            names = ", ".join(r["name"] for r in recipients)
            raise DomainError(
                f"No encontré a esa persona. Elige un nombre: {names}.",
                f"I couldn't find that person. Choose a name: {names}.",
                field="worksite",
                choices=recipients,
            )
        return matches[0]

    def mentioned_worksite(self, text):
        normalized = normalize(text)
        recipients = self.worksites()
        matches = [
            recipient for recipient in recipients
            if re.search(rf"(?<!\w){re.escape(normalize(recipient['name']))}(?!\w)", normalized)
        ]
        if len(matches) == 1:
            return matches[0]["id"]
        if matches:
            return None

        project, _ = self.scope()
        relationships = self.c.execute(
            "SELECT worksite_id,relationship FROM member_relationships "
            "WHERE user_id=? AND project_id=?",
            (self.actor, project),
        ).fetchall()
        mentioned = _relationship_categories(text)
        related = [
            row["worksite_id"]
            for row in relationships
            if row["relationship"] != "not recorded"
            and mentioned.intersection(_relationship_categories(row["relationship"]))
        ]
        return related[0] if len(set(related)) == 1 else None

    def missing_relationships(self):
        project, _ = self.scope()
        return [
            dict(row)
            for row in self.c.execute(
                "SELECT o.id,o.name FROM worksites o "
                "LEFT JOIN member_relationships r ON r.worksite_id=o.id AND r.user_id=? "
                "WHERE o.project_id=? AND (r.relationship IS NULL OR r.relationship='not recorded') "
                "ORDER BY o.created_at,o.id",
                (self.actor, project),
            )
        ]

    def set_relationship(self, worksite_id, relationship):
        project, _ = self.scope()
        relationship = relationship.strip()
        recipient = self.c.execute(
            "SELECT id FROM worksites WHERE id=? AND project_id=?",
            (worksite_id, project),
        ).fetchone()
        if not recipient:
            raise DomainError("No encontré a esa persona en tu familia.", "That person isn't in your project.")
        if not 1 <= len(relationship) <= 80:
            raise DomainError(
                "Escribe en pocas palabras quién es para ti, por ejemplo «mi mamá» o «mi vecino».",
                "Reply in a few words who this person is to you, such as 'my mother' or 'my neighbor'.",
            )
        self.c.execute(
            "INSERT INTO member_relationships (project_id,user_id,worksite_id,relationship) "
            "VALUES (?,?,?,?) ON CONFLICT(user_id,worksite_id) "
            "DO UPDATE SET relationship=excluded.relationship",
            (project, self.actor, worksite_id, relationship),
        )

    def context(self):
        project, _ = self.scope()
        f = dict(self.c.execute("SELECT name,timezone FROM projects WHERE id=?", (project,)).fetchone())
        recipients = self.worksites()
        members = [
            dict(r)
            for r in self.c.execute(
                "SELECT u.id,u.name,m.role,m.persona FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.project_id=? ORDER BY m.joined_at,u.id",
                (project,),
            )
        ]
        relationships = [
            dict(r)
            for r in self.c.execute(
                "SELECT u.id AS member_id,u.name AS member,o.id AS worksite_id,"
                "o.name AS worksite,r.relationship "
                "FROM member_relationships r JOIN users u ON u.id=r.user_id "
                "JOIN worksites o ON o.id=r.worksite_id "
                "WHERE r.project_id=? ORDER BY u.name,o.created_at,o.id",
                (project,),
            )
        ]
        return {
            "project": f["name"],
            "timezone": f["timezone"],
            "worksite": recipients[0]["name"] if len(recipients) == 1 else ", ".join(
                recipient["name"] for recipient in recipients
            ),
            "worksites": recipients,
            "relationships": relationships,
            "members": members,
            "worksite_profiles": self.worksite_profile(),
            "actor_id": self.actor,
            "tasks": self.tasks(status="all"),
            "notes": [{"content": n["content"][:500], "category": n["category"]} for n in self.notes()[-5:]],
        }

    def create_project(self, name, worksite, persona, tz, relationship="not recorded"):
        if self.c.execute("SELECT 1 FROM memberships WHERE user_id=?", (self.actor,)).fetchone():
            raise DomainError("Ya perteneces a una familia.", "You already belong to a project.")
        project, profile, stamp = uid(), uid(), now()
        self.c.execute("INSERT INTO projects VALUES (?,?,?,?,1,?)", (project, name, self.actor, tz, stamp))
        self.c.execute(
            "INSERT INTO memberships VALUES (?,?,?,?,?)", (self.actor, project, "admin", persona, stamp)
        )
        self.c.execute(
            "INSERT INTO worksites VALUES (?,?,?,?,?,?,?)",
            (
                profile,
                project,
                worksite,
                "self" if persona == "worksite" else "synthetic_demo",
                self.actor,
                stamp,
                stamp,
            ),
        )
        self.c.execute(
            "INSERT INTO member_relationships VALUES (?,?,?,?)",
            (project, self.actor, profile, "self" if persona == "worksite" else relationship),
        )
        self.c.execute(
            "INSERT INTO worksite_profiles (worksite_id,updated_at) VALUES (?,?)",
            (profile, stamp),
        )
        self.audit("project_created", project)

    def add_worksite(self, name, relationship):
        project, _ = self.scope()
        if self.membership()["role"] != "admin":
            raise DomainError(
                "Solo quien administra la familia puede agregar a otra persona.",
                "Only the project administrator can add another person.",
            )
        name = name.strip()
        if not 1 <= len(name) <= 80:
            raise DomainError("Escribe un nombre de hasta 80 caracteres.", "Send a name of up to 80 characters.")
        if any(normalize(row["name"]) == normalize(name) for row in self.worksites()):
            raise DomainError("Esa persona ya está en la familia.", "That person is already in the project.")
        profile, stamp = uid(), now()
        self.c.execute(
            "INSERT INTO worksites VALUES (?,?,?,?,?,?,?)",
            (profile, project, name, "synthetic_demo", self.actor, stamp, stamp),
        )
        self.c.execute(
            "INSERT INTO worksite_profiles (worksite_id,updated_at) VALUES (?,?)",
            (profile, stamp),
        )
        self.set_relationship(profile, relationship)
        self.audit("worksite_added", profile)
        return profile

    def rename_worksite(self, worksite_id, expected_name, new_name):
        project, _ = self.scope()
        recipient = self.resolve_worksite(worksite_id)
        if recipient["name"] != expected_name:
            raise DomainError("El nombre cambió desde tu solicitud. Revisa el perfil y vuelve a intentarlo.", "The name changed since your request. Check the profile and try again.")
        if any(p["id"] != recipient["id"] and normalize(p["name"]) == normalize(new_name) for p in self.worksites()):
            raise DomainError("Ya hay otra persona con ese nombre. Usa un nombre que permita distinguirlas.", "Another person already has that name. Use a name that distinguishes them.")
        self.c.execute("UPDATE worksites SET name=? WHERE id=? AND project_id=?", (new_name, recipient["id"], project))
        self.audit("worksite_renamed", recipient["id"])

    def update_worksite_profile(self, worksite_id, field, value):
        fields = {
            "age",
            "birth_year",
            "living_arrangement",
            "can_go_out",
            "material_management",
            "bathing_dressing",
            "interests",
        }
        if field not in fields:
            raise ValueError("Unsupported care profile field")
        recipient = self.resolve_worksite(worksite_id)
        assignments = f"{field}=?,updated_at=?"
        values = [value, now()]
        if field == "age":
            assignments += ",birth_year=NULL"
        elif field == "birth_year":
            assignments += ",age=NULL"
        self.c.execute(
            f"UPDATE worksite_profiles SET {assignments} WHERE worksite_id=?",
            (*values, recipient["id"]),
        )
        self.audit("worksite_profile_updated", recipient["id"], {"field": field})

    def worksite_profile(self, worksite_id=None):
        project, _ = self.scope()
        query = (
            "SELECT p.*,o.name AS worksite_name FROM worksite_profiles p "
            "JOIN worksites o ON o.id=p.worksite_id WHERE o.project_id=?"
        )
        params = [project]
        if worksite_id:
            query += " AND o.id=?"
            params.append(self.resolve_worksite(worksite_id)["id"])
        profiles = []
        for row in self.c.execute(query + " ORDER BY o.created_at,o.id", params):
            profile = dict(row)
            profile["details"] = [
                dict(detail)
                for detail in self.c.execute(
                    "SELECT detail_type,content,updated_at FROM worksite_profile_details "
                    "WHERE worksite_id=? ORDER BY detail_type",
                    (profile["worksite_id"],),
                )
            ]
            profile["guidance_context"] = self.care_context(profile["worksite_id"])
            profile["materials"] = [
                dict(material)
                for material in self.c.execute(
                    "SELECT name,dose,frequency,refill_responsible,updated_at "
                    "FROM materials WHERE worksite_id=? ORDER BY name,id",
                    (profile["worksite_id"],),
                )
            ]
            profiles.append(profile)
        return profiles

    def care_context(self, worksite_id, topic=None, limit=12):
        recipient = self.resolve_worksite(worksite_id)
        project, _ = self.scope()
        query = "SELECT topic,kind,question,content,created_at FROM care_context_entries WHERE project_id=? AND worksite_id=?"
        params = [project, recipient["id"]]
        if topic:
            query += " AND (topic=? OR topic='operations')"
            params.append(topic)
        rows = self.c.execute(query + " ORDER BY created_at DESC,id DESC LIMIT ?", (*params, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def record_site_context(self, worksite_id, topic, kind, question, content):
        if topic not in {"food", "activity", "routine", "social", "operations", "preferences"} or kind not in {"request", "goal", "constraints", "reported_fact"}:
            raise ValueError("Unsupported care context")
        if not 1 <= len(content.strip()) <= 500 or len(question) > 500:
            raise ValueError("Invalid care context")
        recipient = self.resolve_worksite(worksite_id)
        project, _ = self.scope()
        self.c.execute("INSERT INTO care_context_entries VALUES (?,?,?,?,?,?,?,?,?)", (
            uid(), project, recipient["id"], topic, kind, question, content.strip(), self.actor, now(),
        ))
        self.audit("care_context_recorded", recipient["id"], {"topic": topic, "kind": kind})

    def update_worksite_profile_detail(self, worksite_id, detail_type, content):
        allowed = {
            "conditions",
            "allergies",
            "insurer",
            "treating_site supervisor",
            "records_location",
            "project_participants",
            "emergency_decider",
            "emergency_contact",
            "caregiver_schedule",
            "usual_companion",
            "transport",
            "insurer_requires_companion",
        }
        if detail_type not in allowed:
            raise ValueError("Unsupported care profile detail")
        recipient = self.resolve_worksite(worksite_id)
        project, _ = self.scope()
        self.c.execute(
            "INSERT INTO worksite_profile_details "
            "(id,project_id,worksite_id,detail_type,content,updated_at,updated_by) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(worksite_id,detail_type) "
            "DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at,"
            "updated_by=excluded.updated_by",
            (
                uid(),
                project,
                recipient["id"],
                detail_type,
                content.strip(),
                now(),
                self.actor,
            ),
        )
        self.audit("worksite_profile_detail_updated", recipient["id"], {"field": detail_type})

    def replace_materials(self, worksite_id, materials, source_text, mode="replace", expected=None):
        recipient = self.resolve_worksite(worksite_id)
        project, _ = self.scope()
        current = self.worksite_profile(recipient["id"])[0]["materials"]
        if expected is not None and current != expected:
            raise DomainError("La lista cambió. Pide actualizar materiales otra vez para revisarla.", "The list changed. Ask to update materials again so you can review it.")
        if mode in {"add", "update"}:
            existing = self.c.execute("SELECT * FROM materials WHERE worksite_id=? ORDER BY name,id", (recipient["id"],)).fetchall()
            changes = []
            for item in materials:
                matches = [old for old in existing if normalize(old["name"]) == normalize(item["name"])]
                if mode == "add" and matches:
                    raise DomainError("Ese material ya está en la lista. Elige actualizar para cambiarlo.", "That material is already listed. Choose update to change it.")
                if mode == "update" and len(matches) != 1:
                    raise DomainError("No encontré un único material con ese nombre. Revisa el nombre y vuelve a intentarlo.", "I couldn't find one material with that name. Check the name and try again.")
                if any(normalize(previous["name"]) == normalize(item["name"]) for previous, _ in changes):
                    raise DomainError("Hay nombres repetidos. Revisa la lista y vuelve a intentarlo.", "There are duplicate names. Check the list and try again.")
                changes.append((item, matches[0] if matches else None))
            stamp = now()
            for item, old in changes:
                if old:
                    self.c.execute("UPDATE materials SET dose=?,frequency=?,refill_responsible=?,source_text=?,updated_at=?,updated_by=? WHERE id=?", (item.get("dose") or old["dose"], item.get("frequency") or old["frequency"], item.get("refill_responsible") or old["refill_responsible"], source_text, stamp, self.actor, old["id"]))
                else:
                    self.c.execute("INSERT INTO materials (id,project_id,worksite_id,name,dose,frequency,refill_responsible,source_text,updated_at,updated_by) VALUES (?,?,?,?,?,?,?,?,?,?)", (uid(), project, recipient["id"], item["name"], item.get("dose", ""), item.get("frequency", ""), item.get("refill_responsible", ""), source_text, stamp, self.actor))
            self.c.execute("UPDATE worksite_profiles SET materials_updated_at=?,updated_at=? WHERE worksite_id=?", (stamp, stamp, recipient["id"]))
            self.audit("materials_" + mode, recipient["id"], {"count": len(changes)})
            return
        stamp = now()
        self.c.execute(
            "DELETE FROM materials WHERE worksite_id=?",
            (recipient["id"],),
        )
        for material in materials:
            self.c.execute(
                "INSERT INTO materials "
                "(id,project_id,worksite_id,name,dose,frequency,refill_responsible,"
                "source_text,updated_at,updated_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    uid(),
                    project,
                    recipient["id"],
                    material["name"],
                    material.get("dose", ""),
                    material.get("frequency", ""),
                    material.get("refill_responsible", ""),
                    source_text,
                    stamp,
                    self.actor,
                ),
            )
        self.c.execute(
            "UPDATE worksite_profiles SET materials_updated_at=?,updated_at=? "
            "WHERE worksite_id=?",
            (stamp, stamp, recipient["id"]),
        )
        self.audit(
            "materials_refreshed",
            recipient["id"],
            {"count": len(materials)},
        )

    def audit(self, action, entity, metadata=None):
        m = self.membership()
        self.c.execute(
            "INSERT INTO audit_events VALUES (?,?,?,?,?,?,?)",
            (uid(), m["project_id"], self.actor, action, entity, now(), json.dumps(metadata or {})),
        )

    def invitation(self):
        project, _ = self.scope()
        if self.membership()["role"] != "admin":
            raise DomainError(
                "Solo el administrador puede invitar.", "Only the administrator can invite members."
            )
        code = "FAM-" + secrets.token_hex(6).upper()
        invitation = uid()
        self.c.execute(
            "INSERT INTO invitations (id,project_id,code_hash,created_by,expires_at) VALUES (?,?,?,?,?)",
            (
                invitation,
                project,
                code_hash(code),
                self.actor,
                (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            ),
        )
        self.audit("invitation_created", invitation)
        return code

    def validate_invitation(self, code):
        i = self.c.execute(
            "SELECT * FROM invitations WHERE code_hash=? AND used_at IS NULL AND revoked_at IS NULL AND expires_at>?",
            (code_hash(code), now()),
        ).fetchone()
        if not i:
            raise DomainError(
                "La invitación no es válida o ya expiró. Pide una nueva al administrador.",
                "The invitation is invalid or expired. Ask the administrator for a new one.",
            )
        # Internal record; invitation_context exposes only the approved preview fields.
        return i

    def invitation_context(self, code):
        invitation = self.validate_invitation(code)
        project = self.c.execute(
            "SELECT f.name AS project,u.name AS inviter "
            "FROM projects f JOIN users u ON u.id=? WHERE f.id=?",
            (invitation["created_by"], invitation["project_id"]),
        ).fetchone()
        recipients = [
            dict(row)
            for row in self.c.execute(
                "SELECT id,name FROM worksites WHERE project_id=? ORDER BY created_at,id",
                (invitation["project_id"],),
            )
        ]
        return {
            **dict(project),
            "worksite": ", ".join(recipient["name"] for recipient in recipients),
            "worksites": recipients,
        }

    def join(self, code, persona, relationships):
        if self.c.execute("SELECT 1 FROM memberships WHERE user_id=?", (self.actor,)).fetchone():
            raise DomainError("Ya perteneces a una familia.", "You already belong to a project.")
        i = self.validate_invitation(code)
        recipients = self.c.execute(
            "SELECT id FROM worksites WHERE project_id=?",
            (i["project_id"],),
        ).fetchall()
        if {recipient["id"] for recipient in recipients} != set(relationships):
            raise DomainError(
                "La lista de personas cambió. Vuelve a unirte con una invitación nueva.",
                "The care-recipient list changed. Ask for a new invitation and try again.",
            )
        if any(not isinstance(relationships[recipient["id"]], str)
               or not 1 <= len(relationships[recipient["id"]].strip()) <= 80
               for recipient in recipients):
            raise DomainError(
                "Escribe tu relación con cada persona en pocas palabras.",
                "Reply with a short relationship to each person.",
            )
        stamp = now()
        result = self.c.execute(
            "UPDATE invitations SET used_at=?,used_by=? WHERE id=? AND used_at IS NULL AND revoked_at IS NULL AND expires_at>?",
            (stamp, self.actor, i["id"], stamp),
        )
        if result.rowcount != 1:
            raise DomainError(
                "La invitación ya no está disponible.", "The invitation is no longer available."
            )
        self.c.execute(
            "INSERT INTO memberships VALUES (?,?,?,?,?)",
            (self.actor, i["project_id"], "member", persona, stamp),
        )
        for recipient in recipients:
            relationship = relationships[recipient["id"]].strip()
            self.c.execute(
                "INSERT INTO member_relationships VALUES (?,?,?,?)",
                (i["project_id"], self.actor, recipient["id"], relationship),
            )
        self.audit("member_joined", self.actor)

    def resolve_member(self, reference):
        project, _ = self.scope()
        key = normalize(reference or "").strip(" .!?#")
        if key in ("me", "yo", "mi", "a mi", "myself"):
            reference = self.actor
            key = reference
        members = list(self.c.execute(
            "SELECT u.id,u.name FROM users u JOIN memberships m ON m.user_id=u.id WHERE m.project_id=? ORDER BY u.name,u.id",
            (project,),
        ))
        matches = [r for r in members if r["id"] == key or normalize(r["name"]) == key]
        if not matches and key:
            words = set(re.findall(r"\w+", key))
            matches = [r for r in members if words and words <= set(re.findall(r"\w+", normalize(r["name"])))]
        if not matches and len(key) >= 3:
            matches = [r for r in members if key in normalize(r["name"]) or (len(key) >= 8 and r["id"].startswith(key))]
        if len(matches) != 1:
            suggestions = matches or [r for r in members if len(key) >= 3 and any(
                SequenceMatcher(None, key, word).ratio() >= 0.72
                for word in normalize(r["name"]).split()
            )]
            options = ", ".join(r["name"] for r in (suggestions or members)[:8])
            raise DomainError(
                f"¿A quién te refieres? Puedes escribir el nombre completo. Opciones: {options}. Todavía no asigné la tarea.",
                f"Who do you mean? You can type their full name. Options: {options}. I haven't assigned the task yet.",
                field="assignee",
            )
        return dict(matches[0])

    def resolve_assignee(self, reference):
        if reference is None or normalize(reference) in {"todos", "all", "unassigned", "sin asignar", "por asignar", "familia", "shared"}:
            return None
        return self.resolve_member(reference)["id"]

    def tasks(self, assignee=None, status="active", worksite=None):
        project, _ = self.scope()
        query = (
            "SELECT t.*,u.name AS assignee_name,a.name AS completed_by_name,o.name AS worksite_name "
            "FROM tasks t LEFT JOIN users u ON t.assigned_to=u.id "
            "LEFT JOIN users a ON a.id=t.completed_by JOIN worksites o ON o.id=t.worksite_id "
            "WHERE t.project_id=?"
        )
        params = [project]
        if worksite:
            query += " AND t.worksite_id=?"
            params.append(self.resolve_worksite(worksite)["id"])
        if assignee and normalize(assignee) in {"sin asignar", "unassigned", "shared", "por asignar"}:
            query += " AND t.assigned_to IS NULL"
        elif assignee:
            query += " AND t.assigned_to=?"
            params.append(self.resolve_member(assignee)["id"])
        if status == "active":
            query += " AND t.status!='completed'"
        elif status != "all":
            query += " AND t.status=?"
            params.append(status)
        return [dict(r) for r in self.c.execute(query + " ORDER BY t.created_at,t.id", params)]

    def resolve_task(self, reference, status=None, any_assignee=False):
        tasks = self.tasks(status="all")
        if status == "active":
            tasks = [t for t in tasks if t["status"] != "completed"]
        if reference == "only":
            # Implicit completion is safe only for one active task assigned to this actor.
            matches = [t for t in tasks if (any_assignee or t["assigned_to"] == self.actor) and t["status"] != "completed"]
        else:
            key = normalize(reference).lstrip("#")
            exact = [
                t
                for t in tasks
                if t["id"] == key
                or (len(key) >= 8 and t["id"].startswith(key))
            ]
            phrase = task_words(key)
            matches = exact or [t for t in tasks if phrase and phrase in task_words(t["description"])]
        if len(matches) != 1:
            raise DomainError(
                "¿Cuál de estas tareas quieres actualizar?",
                "Which of these tasks would you like to update?",
                field="task", choices=matches or ([t for t in tasks if t["status"] != "completed"] if reference == "only" else []),
            )
        return matches[0]

    def resolve_inspection(self, reference):
        inspections = self.inspections()
        key = normalize(reference).strip().lstrip("#")
        if key == "only":
            matches = inspections
        else:
            matches = [a for a in inspections if a["id"] == key or
                       (len(key) >= 8 and a["id"].startswith(key))]
            if not matches:
                matches = [a for a in inspections if key in normalize(a["title"])]
        if len(matches) != 1:
            raise DomainError(
                "No pude identificar una única cita. Consulta las citas e indica cuál quieres cambiar o cancelar.",
                "I couldn't identify one inspection. List the inspections and specify which one to change or cancel.",
            )
        return matches[0]

    def resolve_note(self, reference):
        notes = self.notes()
        key = normalize(reference).strip().lstrip("#")
        if key == "only":
            matches = notes
        else:
            matches = [
                note
                for note in notes
                if note["id"] == key
                or (len(key) >= 8 and note["id"].startswith(key))
            ]
            if not matches:
                matches = [
                    note
                    for note in notes
                    if key and key in normalize(note["content"])
                ]
        if len(matches) != 1:
            raise DomainError(
                "No pude identificar una única nota. Consulta las notas e indica cuál quieres cambiar.",
                "I couldn't identify one note. List the notes and specify which one to change.",
            )
        return matches[0]

    def resolve_scheduled_reminder(self, reference):
        project, _ = self.scope()
        phone = self.c.execute(
            "SELECT phone_number FROM users WHERE id=?", (self.actor,)
        ).fetchone()["phone_number"]
        rows = [
            dict(row)
            for row in self.c.execute(
                "SELECT id,body,scheduled_for FROM outbox "
                "WHERE notification_project_id=? AND notification_actor_id=? "
                "AND phone_number=? AND template_name!='' AND sent_at IS NULL "
                "AND cancelled_at IS NULL ORDER BY scheduled_for,id",
                (project, self.actor, phone),
            )
        ]
        key = normalize(reference).strip().lstrip("#")
        if key == "only":
            matches = rows
        else:
            matches = [
                row
                for row in rows
                if str(row["id"]) == key
                or (key and key in normalize(row["body"]))
            ]
        if len(matches) != 1:
            raise DomainError(
                "No pude identificar un único recordatorio pendiente. Consulta tus recordatorios e indica cuál cambiar.",
                "I couldn't identify one pending reminder. List your reminders and specify which one to change.",
            )
        return matches[0]

    def resolve_routine(self, reference):
        routines = self.routines()
        key = normalize(reference).strip().lstrip("#")
        if key.startswith("rutina:") or key.startswith("routine:"):
            key = key.split(":", 1)[1]
        if key == "only":
            matches = routines
        else:
            matches = [
                routine
                for routine in routines
                if routine["id"] == key
                or (len(key) >= 8 and routine["id"].startswith(key))
            ]
            if not matches:
                matches = [
                    routine
                    for routine in routines
                    if key and key in normalize(routine["description"])
                ]
        if len(matches) != 1:
            raise DomainError(
                "No pude identificar una única rutina. Consulta las rutinas e indica cuál cambiar.",
                "I couldn't identify one routine. List routines and specify which one to change.",
            )
        return matches[0]

    @staticmethod
    def validate_inspection_time(value):
        at = datetime.fromisoformat(value)
        if at.tzinfo is None or at.utcoffset() is None:
            raise DomainError("¿En qué zona horaria es la cita?", "What timezone is the inspection in?")
        if at <= datetime.now(timezone.utc):
            raise DomainError("La fecha u hora de la cita ya pasó. Envía de nuevo la solicitud con una fecha y hora futuras.",
                              "The inspection date or time has passed. Send the request again with a future date and time.")

    def prepare(self, action):
        self.scope()
        name, args = action["name"], action["arguments"].copy()
        if name == "send_project_reminder":
            project, _ = self.scope()
            recipients = self.reminder_recipients()
            if not recipients:
                raise DomainError("Aún no hay otros miembros en tu familia. Invita a un familiar primero.", "There are no other members in your project yet. Invite a relative first.")
            return {"name": name, "arguments": args, "expected_project_id": project, "expected_recipients": [r["id"] for r in recipients]}
        if name == "send_member_message":
            project, _ = self.scope()
            member = self.resolve_member(args["member"])
            if member["id"] == self.actor:
                raise DomainError("Elige a otro familiar para enviarle este mensaje.", "Choose another project member to receive this message.")
            args["member"] = member["id"]
            return {"name": name, "arguments": args, "expected_project_id": project, "expected_member_id": member["id"]}
        if name in {
            "create_task",
            "save_inspection",
            "save_site_note",
            "save_materials",
        }:
            args["worksite"] = self.resolve_worksite(args.get("worksite"))["id"]
        if name == "save_materials":
            current = self.worksite_profile(args["worksite"])[0]["materials"]
            current_names = {normalize(item["name"]) for item in current}
            requested_names = [normalize(item["name"]) for item in args["materials"]]
            if len(requested_names) != len(set(requested_names)):
                raise DomainError(
                    "Hay nombres de materiales repetidos. Revisa la lista y vuelve a intentarlo.",
                    "There are duplicate material names. Check the list and try again.",
                )
            if current_names.intersection(requested_names):
                raise DomainError(
                    "Ese material ya está en la lista. Elige actualizar para cambiarlo.",
                    "That material is already listed. Choose update to change it.",
                )
            return {
                "name": name,
                "arguments": args,
                "expected_materials": current,
            }
        elif name == "create_task":
            args["assignee"] = self.resolve_assignee(args.get("assignee"))
            offer_to = args.get("offer_to")
            if offer_to and args["assignee"] is not None:
                raise DomainError(
                    "No puedo preguntar quién puede encargarse de una tarea que ya tiene responsable.",
                    "I can't offer a task to someone else when it already has an assignee.",
                )
            target = self.resolve_member(offer_to) if offer_to else None
            if target and target["id"] == self.actor:
                raise DomainError(
                    "Para encargarte tú, asigna la tarea a «mí» en lugar de preguntarte.",
                    "To take the task yourself, assign it to 'me' instead of asking yourself.",
                )
            args["offer_to"] = target["id"] if target else None
            return self.with_task_notification_snapshot(
                name, args, offer_to=args["offer_to"]
            )
        elif name == "assign_task":
            task = self.resolve_task(args["task"], any_assignee=True)
            args["task"] = task["id"]
            args["assignee"] = self.resolve_assignee(args.get("assignee"))
            return self.with_task_notification_snapshot(
                name,
                args,
                expected_assigned_to=task["assigned_to"],
                expected_status=task["status"],
            )
        elif name == "update_task_status":
            task = self.resolve_task(args["task"], status="active" if args["status"] == "completed" else None)
            args["task"] = task["id"]
            return {"name": name, "arguments": args, "expected_status": task["status"]}
        elif name == "update_task":
            task = self.resolve_task(args["task"], any_assignee=True)
            args["task"] = task["id"]
            return {
                "name": name,
                "arguments": args,
                "expected_task": {
                    "description": task["description"],
                    "due_date": task["due_date"],
                    "status": task["status"],
                },
            }
        elif name == "update_site_note":
            note = self.resolve_note(args["note"])
            args["note"] = note["id"]
            return {
                "name": name,
                "arguments": args,
                "expected_note": {
                    "content": note["content"],
                    "category": note["category"],
                },
            }
        elif name == "update_scheduled_reminder":
            reminder = self.resolve_scheduled_reminder(args["reminder"])
            args["reminder"] = reminder["id"]
            if "scheduled_for" in args:
                self.validate_inspection_time(args["scheduled_for"])
            return {
                "name": name,
                "arguments": args,
                "expected_reminder": {
                    "body": reminder["body"],
                    "scheduled_for": reminder["scheduled_for"],
                },
            }
        elif name == "create_routine":
            args["worksite"] = self.resolve_worksite(
                args.get("worksite")
            )["id"]
            start = datetime.fromisoformat(args["first_at"])
            if start.tzinfo is None or start.utcoffset() is None:
                self.validate_inspection_time(args["first_at"])
            instant = datetime.now(timezone.utc)
            project_timezone = ZoneInfo(self.context()["timezone"])
            local_start = start.astimezone(project_timezone)
            local_now = instant.astimezone(project_timezone)
            same_local_minute = (
                local_start.date() == local_now.date()
                and local_start.hour == local_now.hour
                and local_start.minute == local_now.minute
            )
            # "Start today at this time" can resolve to the current minute,
            # seconds before the request is prepared. Keep that valid.
            if start <= instant and not same_local_minute:
                self.validate_inspection_time(args["first_at"])
            project, _ = self.scope()
            adult = self.c.execute(
                "SELECT m.user_id FROM memberships m "
                "JOIN member_relationships r ON r.user_id=m.user_id "
                "AND r.worksite_id=? WHERE m.project_id=? "
                "AND m.role='worksite' LIMIT 1",
                (args["worksite"], project),
            ).fetchone()
            target = adult["user_id"] if adult else self.actor
            return {
                "name": name,
                "arguments": args,
                "expected_project_id": project,
                "default_notification_user": target,
                "first_at_utc": start.astimezone(timezone.utc).isoformat(),
            }
        elif name == "update_routine":
            routine = self.resolve_routine(args["routine"])
            args["routine"] = routine["id"]
            if "next_at" in args:
                self.validate_inspection_time(args["next_at"])
            updated_interval = args.get("interval_value", routine["interval_value"])
            updated_unit = args.get("interval_unit", routine["interval_unit"])
            interval_seconds = updated_interval * {
                "minutes": 60,
                "hours": 3600,
                "days": 86400,
                "weeks": 604800,
            }[updated_unit]
            if interval_seconds > 366 * 86400:
                raise DomainError(
                    "La frecuencia no puede ser mayor de un año.",
                    "The recurrence interval cannot exceed one year.",
                )
            return {
                "name": name,
                "arguments": args,
                "expected_routine": {
                    field: routine[field]
                    for field in (
                        "description",
                        "kind",
                        "interval_value",
                        "interval_unit",
                        "next_at",
                        "active",
                    )
                },
            }
        elif name == "set_routine_notifications":
            routine = self.resolve_routine(args["routine"])
            args["routine"] = routine["id"]
            if not routine["active"]:
                raise DomainError(
                    "Esa rutina está pausada. Actívala antes de cambiar sus avisos.",
                    "That routine is paused. Reactivate it before changing notifications.",
                )
            current = self.c.execute(
                "SELECT enabled FROM routine_notifications "
                "WHERE routine_id=? AND user_id=?",
                (routine["id"], self.actor),
            ).fetchone()
            return {
                "name": name,
                "arguments": args,
                "expected_enabled": bool(current["enabled"]) if current else False,
            }
        elif name in {"update_inspection", "cancel_inspection"}:
            inspection = self.resolve_inspection(args["inspection"])
            args["inspection"] = inspection["id"]
            if name == "update_inspection" and args.get("date_time"):
                self.validate_inspection_time(args["date_time"])
            return {"name": name, "arguments": args, "expected_inspection": {
                "title": inspection["title"], "date_time": inspection["date_time"],
                "details": inspection["details"], "worksite_id": inspection["worksite_id"],
                "duration_minutes": inspection["duration_minutes"],
            }}
        elif name == "create_invitation" and self.membership()["role"] != "admin":
            raise DomainError(
                "Solo el administrador puede invitar.", "Only the administrator can invite members."
            )
        elif name == "save_inspection" and args.get("date_time"):
            self.validate_inspection_time(args["date_time"])
        return {"name": name, "arguments": args}

    def with_task_notification_snapshot(
        self, name, args, offer_to=None, expected_assigned_to=None, expected_status=None
    ):
        project, _ = self.scope()
        if offer_to:
            recipients = [offer_to]
        else:
            recipients = [member["id"] for member in self.reminder_recipients()]
        prepared = {
            "name": name,
            "arguments": args,
            "expected_project_id": project,
            "expected_task_recipients": recipients,
        }
        if name == "assign_task":
            prepared["expected_assigned_to"] = expected_assigned_to
            prepared["expected_status"] = expected_status
        return prepared

    def reminder_recipients(self):
        project, _ = self.scope()
        return [dict(row) for row in self.c.execute(
            "SELECT u.id,u.name,u.phone_number,u.language FROM memberships m JOIN users u ON u.id=m.user_id "
            "WHERE m.project_id=? AND m.user_id!=? ORDER BY u.id", (project, self.actor),
        )]

    def task_notification_recipients(self, offer_to=None):
        if offer_to:
            member = self.resolve_member(offer_to)
            if member["id"] == self.actor:
                return []
            contact = self.c.execute(
                "SELECT id,name,phone_number,language FROM users WHERE id=?",
                (member["id"],),
            ).fetchone()
            return [dict(contact)]
        return self.reminder_recipients()

    def _task_notification_row(self, task_id):
        return self.c.execute(
            "SELECT t.*,o.name AS worksite_name,u.name AS assignee_name,"
            "creator.name AS creator_name,f.timezone "
            "FROM tasks t JOIN worksites o ON o.id=t.worksite_id "
            "LEFT JOIN users u ON u.id=t.assigned_to "
            "JOIN users creator ON creator.id=t.created_by "
            "JOIN projects f ON f.id=t.project_id WHERE t.id=?",
            (task_id,),
        ).fetchone()

    def _task_notification_lines(self, task, lang):
        description = task["description"]
        worksite_name = task["worksite_name"]
        # Task descriptions often already name the person receiving care
        # ("Accompany Lola to ..."). Avoid repeating that name in a suffix.
        mentions_worksite = bool(
            re.search(
                rf"(?<!\w){re.escape(normalize(worksite_name))}(?!\w)",
                normalize(description),
            )
        )
        lines = [
            f"• {description}"
            + (
                ""
                if mentions_worksite
                else f" ({'para' if lang == 'es' else 'for'} {worksite_name})"
            )
        ]
        if task["due_date"]:
            lines.append(
                ("  Fecha: " if lang == "es" else "  Date: ")
                + friendly_date(task["due_date"], lang)
            )
        inspection = self.c.execute(
            "SELECT title,date_time,details FROM inspections "
            "WHERE project_id=? AND worksite_id=? AND id NOT IN (SELECT inspection_id FROM inspection_cancellations) "
            "ORDER BY CASE WHEN CAST(? AS TEXT) IS NOT NULL AND substr(date_time,1,10)=? THEN 0 ELSE 1 END,"
            "date_time IS NULL,date_time LIMIT 1",
            (task["project_id"], task["worksite_id"], task["due_date"], task["due_date"]),
        ).fetchone()
        if inspection:
            detail_parts = []
            task_description = normalize(task["description"])
            mentions_inspection = bool(
                re.search(r"\b(?:cita|inspection)\b", task_description)
            )
            related_values = []
            for value in (inspection["title"], inspection["details"]):
                normalized = normalize(value)
                if not value or normalized in task_description:
                    continue
                if mentions_inspection and re.search(
                    r"\b(?:cita|inspection)\b", normalized
                ):
                    match = re.search(
                        r"\b(?:con|en|at|with)\s+(.+)$", value, re.IGNORECASE
                    ) or re.search(r"\b(?:de|for)\s+(.+)$", value, re.IGNORECASE)
                    value = match[1].strip(" .,:;") if match else ""
                    normalized = normalize(value)
                if value and normalized not in related_values:
                    detail_parts.append(value)
                    related_values.append(normalized)
            if inspection["date_time"]:
                at = datetime.fromisoformat(inspection["date_time"]).astimezone(
                    ZoneInfo(task["timezone"])
                )
                if at.date().isoformat() != task["due_date"]:
                    detail_parts.append(friendly_date(at.date().isoformat(), lang))
                detail_parts.append(
                    f"{'a las' if lang == 'es' else 'at'} {at:%H:%M}"
                )
            detail = " · ".join(detail_parts) or (
                "mismo día" if lang == "es" else "same day"
            )
            lines.append(
                ("  Cita relacionada: " if lang == "es" else "  Related inspection: ")
                + detail
            )
        return lines

    def validate_task_notification_snapshots(self, events):
        for event in events:
            project, _ = self.scope()
            recipients = self.task_notification_recipients(event.get("offer_to"))
            if (
                project != event["expected_project_id"]
                or [recipient["id"] for recipient in recipients]
                != event["expected_task_recipients"]
            ):
                raise DomainError(
                    "Los miembros que recibirían el aviso cambiaron. Revisa la propuesta y vuelve a confirmarla.",
                    "The members who would receive this notice changed. Review the proposal and confirm again.",
                )

    def queue_task_notifications(self, events, message_id, deliver):
        if (not deliver and not self.demo) or not events:
            return 0
        self.validate_task_notification_snapshots(events)
        project, _ = self.scope()
        grouped = {}
        task_rows = {}
        for event in events:
            task = self._task_notification_row(event["task_id"])
            if not task:
                raise DomainError("No encontré la tarea para notificar.", "I couldn't find the task to notify about.")
            if task["assigned_to"] is None:
                recipients = self.task_notification_recipients(event.get("offer_to"))
                for recipient in recipients:
                    grouped.setdefault(recipient["id"], {"recipient": recipient, "offers": [], "updates": []})
                    grouped[recipient["id"]]["offers"].append(task)
                self.c.execute(
                    "UPDATE task_offers SET status='cancelled',responded_at=? "
                    "WHERE task_id=? AND status='pending'",
                    (now(), task["id"]),
                )
            else:
                for offer in self.c.execute(
                    "SELECT id FROM task_offers WHERE task_id=? AND status='pending'",
                    (task["id"],),
                ).fetchall():
                    self.c.execute(
                        "UPDATE task_offers SET status='cancelled',responded_at=? WHERE id=?",
                        (now(), offer["id"]),
                    )
                for recipient in self.reminder_recipients():
                    grouped.setdefault(recipient["id"], {"recipient": recipient, "offers": [], "updates": []})
                    grouped[recipient["id"]]["updates"].append(task)
            task_rows[task["id"]] = task

        for member_id, group in grouped.items():
            recipient = group["recipient"]
            lang = recipient["language"]
            if group["offers"]:
                parts = [
                    "¿Puedes encargarte de una de estas tareas? Responde «sí, puedo» o «no puedo»."
                    if lang == "es"
                    else "Can you take one of these tasks? Reply 'yes, I can' or 'no, I can't'."
                ]
                for task in group["offers"]:
                    parts.extend(self._task_notification_lines(task, lang))
                for task in group["updates"]:
                    task_mentions_recipient = bool(
                        re.search(
                            rf"(?<!\w){re.escape(normalize(task['worksite_name']))}(?!\w)",
                            normalize(task["description"]),
                        )
                    )
                    parts.append(
                        f"• {task['creator_name']} registró «{task['description']}»"
                        + (
                            "."
                            if task_mentions_recipient
                            else f" ({'para' if lang == 'es' else 'for'} {task['worksite_name']})."
                        )
                    )
                    parts.extend(self._task_notification_lines(task, lang)[1:])
                    parts.append(
                        (
                            "  A tu cargo"
                            if lang == "es" and task["assigned_to"] == recipient["id"]
                            else "  Responsable: " + task["assignee_name"]
                            if lang == "es"
                            else "  Assigned to you"
                            if task["assigned_to"] == recipient["id"]
                            else "  Assigned to: " + task["assignee_name"]
                        )
                    )
                kind = "task_offer"
            else:
                parts = [
                    "Actualización de tareas de la familia:"
                    if lang == "es"
                    else "Project task update:"
                ]
                for task in group["updates"]:
                    task_mentions_recipient = bool(
                        re.search(
                            rf"(?<!\w){re.escape(normalize(task['worksite_name']))}(?!\w)",
                            normalize(task["description"]),
                        )
                    )
                    parts.append(
                        f"• {task['creator_name']} registró «{task['description']}»"
                        + (
                            "."
                            if task_mentions_recipient
                            else f" ({'para' if lang == 'es' else 'for'} {task['worksite_name']})."
                        )
                    )
                    parts.extend(self._task_notification_lines(task, lang)[1:])
                    parts.append(
                        (
                            "  A tu cargo"
                            if lang == "es" and task["assigned_to"] == recipient["id"]
                            else "  Responsable: " + task["assignee_name"]
                            if lang == "es"
                            else "  Assigned to you"
                            if task["assigned_to"] == recipient["id"]
                            else "  Assigned to: " + task["assignee_name"]
                        )
                    )
                kind = "task_update"
            body = "\n\n".join(parts)[:3900]
            if self.demo:
                cursor = self.c.execute(
                    "INSERT OR IGNORE INTO demo_notifications "
                    "(id,message_id,recipient_user_id,sender_user_id,kind,body,created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (uid(), message_id, member_id, self.actor, kind, body, now()),
                )
                outbox = None
            else:
                cursor = self.c.execute(
                    "INSERT OR IGNORE INTO outbox "
                    "(message_id,phone_number,body,notification_project_id,notification_kind,notification_actor_id) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        message_id,
                        recipient["phone_number"],
                        body,
                        project,
                        kind,
                        self.actor,
                    ),
                )
                outbox = self.c.execute(
                    "SELECT id FROM outbox WHERE message_id=? AND phone_number=?",
                    (message_id, recipient["phone_number"]),
                ).fetchone()
            if cursor.rowcount and group["offers"] and (outbox or self.demo):
                for task in group["offers"]:
                    offer_id = uid()
                    stamp = now()
                    expires = (
                        datetime.now(timezone.utc) + timedelta(days=2)
                    ).isoformat()
                    self.c.execute(
                        "INSERT INTO task_offers "
                        "(id,task_id,project_id,offered_to,created_by,outbox_id,status,created_at,expires_at) "
                        "VALUES (?,?,?,?,?,?,'pending',?,?)",
                        (
                            offer_id,
                            task["id"],
                            project,
                            member_id,
                            self.actor,
                            outbox["id"] if outbox else None,
                            stamp,
                            expires,
                        ),
                    )
        self.audit(
            "task_notifications_saved_demo" if self.demo else "task_notifications_queued",
            str(message_id),
            {"recipient_count": len(grouped), "task_count": len(task_rows)},
        )
        return len(grouped)

    def pending_task_offers(self):
        project, _ = self.scope()
        stamp = now()
        self.c.execute(
            "UPDATE task_offers SET status='expired',responded_at=? "
            "WHERE offered_to=? AND project_id=? AND status='pending' AND expires_at<=?",
            (stamp, self.actor, project, stamp),
        )
        self.c.execute(
            "UPDATE task_offers SET status='cancelled',responded_at=? "
            "WHERE offered_to=? AND project_id=? AND status='pending' AND task_id IN "
            "(SELECT id FROM tasks WHERE status='completed' OR assigned_to IS NOT NULL)",
            (stamp, self.actor, project),
        )
        self.c.execute(
            "UPDATE task_offers SET status='cancelled',responded_at=? "
            "WHERE offered_to=? AND project_id=? AND status='pending' AND NOT EXISTS "
            "(SELECT 1 FROM memberships WHERE user_id=task_offers.created_by "
            "AND project_id=task_offers.project_id)",
            (stamp, self.actor, project),
        )
        return [
            dict(row)
            for row in self.c.execute(
                "SELECT offer.id AS offer_id,t.id AS task_id,t.description,t.due_date,"
                "o.name AS worksite_name FROM task_offers offer "
                "JOIN tasks t ON t.id=offer.task_id "
                "JOIN worksites o ON o.id=t.worksite_id "
                "WHERE offer.offered_to=? AND offer.project_id=? AND offer.status='pending' "
                "ORDER BY offer.created_at,offer.id",
                (self.actor, project),
            )
        ]

    def pending_task_offer_count(self, task_id):
        return self.c.execute(
            "SELECT count(*) FROM task_offers WHERE task_id=? AND status='pending' "
            "AND expires_at>?",
            (task_id, now()),
        ).fetchone()[0]

    def respond_to_task_offer(self, offer_id, accept, message_id):
        project, _ = self.scope()
        row = self.c.execute(
            "SELECT offer.*,t.description,t.assigned_to,t.status AS task_status,"
            "o.name AS worksite_name FROM task_offers offer "
            "JOIN tasks t ON t.id=offer.task_id "
            "JOIN worksites o ON o.id=t.worksite_id "
            "WHERE offer.id=? AND offer.offered_to=? AND offer.project_id=? AND offer.status='pending' "
            "AND EXISTS (SELECT 1 FROM memberships WHERE user_id=offer.created_by "
            "AND project_id=offer.project_id)",
            (offer_id, self.actor, project),
        ).fetchone()
        if not row:
            return {"status": "expired"}
        stamp = now()
        if row["assigned_to"] is not None or row["task_status"] == "completed":
            self.c.execute(
                "UPDATE task_offers SET status='cancelled',responded_at=? WHERE id=?",
                (stamp, offer_id),
            )
            return {"status": "taken", "description": row["description"]}
        if not accept:
            self.c.execute(
                "UPDATE task_offers SET status='declined',responded_at=? WHERE id=?",
                (stamp, offer_id),
            )
            self.audit("task_offer_declined", offer_id)
            return {"status": "declined", "description": row["description"]}
        cursor = self.c.execute(
            "UPDATE tasks SET assigned_to=? WHERE id=? AND project_id=? "
            "AND assigned_to IS NULL AND status!='completed'",
            (self.actor, row["task_id"], project),
        )
        if cursor.rowcount != 1:
            self.c.execute(
                "UPDATE task_offers SET status='cancelled',responded_at=? WHERE id=?",
                (stamp, offer_id),
            )
            return {"status": "taken", "description": row["description"]}
        self.c.execute(
            "UPDATE task_offers SET status=CASE WHEN id=? THEN 'accepted' ELSE 'cancelled' END,"
            "responded_at=? WHERE task_id=? AND status='pending'",
            (offer_id, stamp, row["task_id"]),
        )
        self.audit("task_offer_accepted", offer_id, {"task_id": row["task_id"]})
        recipients = self.reminder_recipients()
        event = {
            "task_id": row["task_id"],
            "expected_project_id": project,
            "expected_task_recipients": [recipient["id"] for recipient in recipients],
        }
        notified = self.queue_task_notifications([event], message_id, True)
        task = self._task_notification_row(row["task_id"])
        return {"status": "accepted", "task": dict(task), "notified": notified}

    def queue_project_reminder(self, action, message_id, deliver):
        project, _ = self.scope()
        recipients = self.reminder_recipients()
        if project != action["expected_project_id"] or [r["id"] for r in recipients] != action["expected_recipients"]:
            raise DomainError("Los miembros de la familia cambiaron. Solicita el recordatorio de nuevo para revisar los destinatarios.", "Project membership changed. Request the reminder again to review its recipients.")
        sender = self.c.execute("SELECT name FROM users WHERE id=?", (self.actor,)).fetchone()["name"]
        for recipient in recipients:
            if deliver or self.demo:
                body = (
                    f"Recordatorio de {sender}:\n{action['arguments']['message']}"
                    if recipient["language"] == "es" else
                    f"Reminder from {sender}:\n{action['arguments']['message']}"
                )
                if self.demo:
                    self.c.execute(
                        "INSERT OR IGNORE INTO demo_notifications "
                        "(id,message_id,recipient_user_id,sender_user_id,kind,body,created_at) "
                        "VALUES (?,?,?,?,'reminder',?,?)",
                        (uid(), message_id, recipient["id"], self.actor, body, now()),
                    )
                else:
                    self.c.execute(
                        "INSERT OR IGNORE INTO outbox (message_id,phone_number,body,notification_project_id,notification_kind,notification_actor_id) "
                        "VALUES (?,?,?,?,'reminder',?)",
                        (message_id, recipient["phone_number"], body, project, self.actor),
                    )
        self.audit(
            "project_reminder_saved_demo" if self.demo else
            ("project_reminder_queued" if deliver else "project_reminder_simulated"),
            str(message_id), {"recipient_count": len(recipients)},
        )
        return len(recipients)

    def queue_member_message(self, action, message_id, deliver):
        project, _ = self.scope()
        member = self.c.execute(
            "SELECT u.id,u.name,u.phone_number,u.language FROM users u JOIN memberships m ON m.user_id=u.id WHERE m.project_id=? AND u.id=?",
            (project, action["arguments"]["member"]),
        ).fetchone()
        if project != action["expected_project_id"] or not member or member["id"] != action["expected_member_id"] or member["id"] == self.actor:
            raise DomainError("El familiar destinatario cambiÃ³. Prepara el mensaje de nuevo.", "The message recipient changed. Prepare the message again.")
        if deliver or self.demo:
            sender = self.c.execute("SELECT name FROM users WHERE id=?", (self.actor,)).fetchone()["name"]
            body = (
                f"Mensaje de {sender}:\n{action['arguments']['message']}"
                if member["language"] == "es" else
                f"Message from {sender}:\n{action['arguments']['message']}"
            )
            if self.demo:
                self.c.execute(
                    "INSERT OR IGNORE INTO demo_notifications "
                    "(id,message_id,recipient_user_id,sender_user_id,kind,body,created_at) "
                    "VALUES (?,?,?,?,'reminder',?,?)",
                    (uid(), message_id, member["id"], self.actor, body, now()),
                )
            else:
                self.c.execute(
                    "INSERT OR IGNORE INTO outbox "
                    "(message_id,phone_number,body,notification_project_id,notification_kind,notification_actor_id) "
                    "VALUES (?,?,?,?,'reminder',?)",
                    (message_id, member["phone_number"], body, project, self.actor),
                )
        self.audit("member_message_queued" if deliver else "member_message_simulated", str(message_id), {"recipient_id": member["id"]})
        return member

    def execute(self, action):
        # Recheck membership, consent and references at confirmation time.
        project, _ = self.scope()
        name, args, entity, stamp = action["name"], action["arguments"], uid(), now()
        if name == "create_invitation":
            return self.invitation()
        if name == "leave_project":
            self.leave()
            return None
        if name == "create_task":
            profile = self.resolve_worksite(args.get("worksite"))["id"]
            assignee = self.resolve_assignee(args.get("assignee"))
            self.c.execute(
                "INSERT INTO tasks (id,project_id,worksite_id,description,assigned_to,due_date,created_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    entity,
                    project,
                    profile,
                    args["description"],
                    assignee,
                    args.get("due_date"),
                    self.actor,
                    stamp,
                ),
            )
        elif name == "assign_task":
            task = self.resolve_task(args["task"], any_assignee=True)
            if task["assigned_to"] != action["expected_assigned_to"] or task["status"] != action["expected_status"]:
                raise DomainError("La tarea cambió desde tu solicitud. Consulta las tareas y vuelve a intentarlo.", "The task changed since your request. Read the task list and try again.")
            assignee = self.resolve_assignee(args.get("assignee"))
            self.c.execute("UPDATE tasks SET assigned_to=? WHERE id=? AND project_id=?", (assignee, task["id"], project))
            entity = task["id"]
        elif name == "save_inspection":
            profile = self.resolve_worksite(args.get("worksite"))["id"]
            if args.get("date_time"):
                self.validate_inspection_time(args["date_time"])
            self.c.execute(
                "INSERT INTO inspections "
                "(id,project_id,worksite_id,title,date_time,details,created_by,created_at,duration_minutes) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    entity,
                    project,
                    profile,
                    args["title"],
                    args.get("date_time"),
                    args.get("details", ""),
                    self.actor,
                    stamp,
                    args.get("duration_minutes", 30),
                ),
            )
            if args.get("date_time"):
                due_at = (
                    datetime.fromisoformat(args["date_time"]).astimezone(timezone.utc)
                    + timedelta(minutes=20)
                ).isoformat()
                self.c.execute(
                    "INSERT INTO inspection_followups "
                    "(inspection_id,due_at,created_at,updated_at) VALUES (?,?,?,?)",
                    (entity, due_at, stamp, stamp),
                )
        elif name in {"update_inspection", "cancel_inspection"}:
            inspection = self.resolve_inspection(args["inspection"])
            current = {key: inspection[key] for key in (
                "title", "date_time", "details", "worksite_id", "duration_minutes"
            )}
            if current != action.get("expected_inspection"):
                raise DomainError("La cita cambió. Consulta las citas y vuelve a intentarlo.",
                                  "The inspection changed. List the inspections and try again.")
            entity = inspection["id"]
            if name == "update_inspection":
                updated = {
                    field: args.get(field, inspection[field])
                    for field in ("title", "date_time", "details", "duration_minutes")
                }
                if "date_time" in args:
                    self.validate_inspection_time(args["date_time"])
                self.c.execute(
                    "UPDATE inspections SET title=?,date_time=?,details=?,duration_minutes=? "
                    "WHERE id=? AND project_id=?",
                    (
                        updated["title"],
                        updated["date_time"],
                        updated["details"],
                        updated["duration_minutes"],
                        entity,
                        project,
                    ),
                )
                if updated["date_time"]:
                    existing_followup = self.c.execute(
                        "SELECT f.outbox_id,o.sent_at FROM inspection_followups f "
                        "LEFT JOIN outbox o ON o.id=f.outbox_id WHERE f.inspection_id=?",
                        (entity,),
                    ).fetchone()
                    if not existing_followup or not existing_followup["sent_at"]:
                        if existing_followup and existing_followup["outbox_id"]:
                            self.c.execute(
                                "UPDATE outbox SET cancelled_at=? WHERE id=? AND sent_at IS NULL",
                                (stamp, existing_followup["outbox_id"]),
                            )
                        due_at = (
                            datetime.fromisoformat(updated["date_time"]).astimezone(timezone.utc)
                            + timedelta(minutes=20)
                        ).isoformat()
                        self.c.execute(
                            "INSERT INTO inspection_followups "
                            "(inspection_id,due_at,created_at,updated_at) VALUES (?,?,?,?) "
                            "ON CONFLICT(inspection_id) DO UPDATE SET due_at=excluded.due_at,"
                            "outbox_id=NULL,completed_at=NULL,updated_at=excluded.updated_at",
                            (entity, due_at, stamp, stamp),
                        )
                else:
                    existing_followup = self.c.execute(
                        "SELECT f.outbox_id,o.sent_at FROM inspection_followups f "
                        "LEFT JOIN outbox o ON o.id=f.outbox_id WHERE f.inspection_id=?",
                        (entity,),
                    ).fetchone()
                    if existing_followup and existing_followup["outbox_id"] and not existing_followup["sent_at"]:
                        self.c.execute(
                            "UPDATE outbox SET cancelled_at=? WHERE id=? AND sent_at IS NULL",
                            (stamp, existing_followup["outbox_id"]),
                        )
                    self.c.execute(
                        "DELETE FROM inspection_followups WHERE inspection_id=? "
                        "AND (outbox_id IS NULL OR outbox_id IN "
                        "(SELECT id FROM outbox WHERE sent_at IS NULL))",
                        (entity,),
                    )
            else:
                self.c.execute("INSERT INTO inspection_cancellations VALUES (?,?,?)", (entity, self.actor, stamp))
                self.c.execute(
                    "UPDATE outbox SET cancelled_at=? WHERE id IN "
                    "(SELECT outbox_id FROM inspection_followups WHERE inspection_id=?) "
                    "AND sent_at IS NULL AND cancelled_at IS NULL",
                    (stamp, entity),
                )
                self.c.execute(
                    "UPDATE inspection_followups SET completed_at=?,updated_at=? "
                    "WHERE inspection_id=? AND completed_at IS NULL",
                    (stamp, stamp, entity),
                )
        elif name == "update_task":
            task = self.resolve_task(args["task"], any_assignee=True)
            current = {
                "description": task["description"],
                "due_date": task["due_date"],
                "status": task["status"],
            }
            if current != action.get("expected_task"):
                raise DomainError(
                    "La tarea cambió. Consulta las tareas y vuelve a intentarlo.",
                    "The task changed. Read the task list and try again.",
                )
            self.c.execute(
                "UPDATE tasks SET description=?,due_date=? WHERE id=? AND project_id=?",
                (
                    args.get("description", task["description"]),
                    args.get("due_date", task["due_date"]),
                    task["id"],
                    project,
                ),
            )
            entity = task["id"]
        elif name == "update_site_note":
            note = self.resolve_note(args["note"])
            if {
                "content": note["content"],
                "category": note["category"],
            } != action.get("expected_note"):
                raise DomainError(
                    "La nota cambió. Consulta las notas y vuelve a intentarlo.",
                    "The note changed. Read the notes and try again.",
                )
            self.c.execute(
                "UPDATE site_notes SET content=?,category=? WHERE id=? AND project_id=?",
                (
                    args.get("content", note["content"]),
                    args.get("category", note["category"]),
                    note["id"],
                    project,
                ),
            )
            entity = note["id"]
        elif name == "update_scheduled_reminder":
            reminder = self.resolve_scheduled_reminder(str(args["reminder"]))
            if {
                "body": reminder["body"],
                "scheduled_for": reminder["scheduled_for"],
            } != action.get("expected_reminder"):
                raise DomainError(
                    "El recordatorio cambió o ya se envió. Consulta tus recordatorios y vuelve a intentarlo.",
                    "The reminder changed or was already sent. Read your reminders and try again.",
                )
            next_time = args.get("scheduled_for", reminder["scheduled_for"])
            if "scheduled_for" in args:
                self.validate_inspection_time(args["scheduled_for"])
            self.c.execute(
                "UPDATE outbox SET body=?,scheduled_for=?,next_attempt=? "
                "WHERE id=? AND cancelled_at IS NULL AND sent_at IS NULL",
                (
                    args.get("message", reminder["body"]),
                    next_time,
                    datetime.fromisoformat(next_time).timestamp(),
                    reminder["id"],
                ),
            )
            entity = str(reminder["id"])
        elif name == "create_routine":
            project, _ = self.scope()
            if project != action.get("expected_project_id"):
                raise DomainError(
                    "La familia cambió. Vuelve a solicitar la rutina.",
                    "The project changed. Request the routine again.",
                )
            target = action["default_notification_user"]
            active = self.c.execute(
                "SELECT 1 FROM memberships WHERE project_id=? AND user_id=?",
                (project, target),
            ).fetchone()
            if not active:
                raise DomainError(
                    "La persona que recibiría los avisos ya no está en la familia. Vuelve a solicitar la rutina.",
                    "The notification recipient is no longer in the project. Request the routine again.",
                )
            profile = self.resolve_worksite(args["worksite"])
            next_summary = next_weekly_summary(
                datetime.fromisoformat(action["first_at_utc"]),
                ZoneInfo(self.context()["timezone"]),
            )
            entity = uid()
            self.c.execute(
                "INSERT INTO recurring_routines "
                "(id,project_id,worksite_id,created_by,default_user_id,description,kind,interval_value,"
                "interval_unit,first_at,next_at,timezone,next_summary_at,last_summary_at,"
                "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entity,
                    project,
                    profile["id"],
                    self.actor,
                    target,
                    args["description"],
                    args["kind"],
                    args["interval_value"],
                    args["interval_unit"],
                    action["first_at_utc"],
                    action["first_at_utc"],
                    self.context()["timezone"],
                    next_summary.isoformat(),
                    stamp,
                    stamp,
                    stamp,
                ),
            )
            self.c.execute(
                "INSERT INTO routine_notifications "
                "(routine_id,user_id,enabled,created_at,updated_at) VALUES (?,?,1,?,?)",
                (entity, target, stamp, stamp),
            )
        elif name == "update_routine":
            routine = self.resolve_routine(args["routine"])
            current = {
                field: routine[field]
                for field in (
                    "description",
                    "kind",
                    "interval_value",
                    "interval_unit",
                    "next_at",
                    "active",
                )
            }
            if current != action.get("expected_routine"):
                raise DomainError(
                    "La rutina cambió. Consulta las rutinas y vuelve a intentarlo.",
                    "The routine changed. Read routines and try again.",
                )
            updated = {
                field: args.get(field, routine[field])
                for field in (
                    "description",
                    "kind",
                    "interval_value",
                    "interval_unit",
                    "next_at",
                    "active",
                )
            }
            if "next_at" in args:
                updated["next_at"] = datetime.fromisoformat(
                    args["next_at"]
                ).astimezone(timezone.utc).isoformat()
            self.c.execute(
                "UPDATE recurring_routines SET description=?,kind=?,interval_value=?,"
                "interval_unit=?,next_at=?,active=?,updated_at=? WHERE id=? AND project_id=?",
                (
                    updated["description"],
                    updated["kind"],
                    updated["interval_value"],
                    updated["interval_unit"],
                    updated["next_at"],
                    int(updated["active"]),
                    stamp,
                    routine["id"],
                    project,
                ),
            )
            entity = routine["id"]
        elif name == "set_routine_notifications":
            routine = self.resolve_routine(args["routine"])
            current = self.c.execute(
                "SELECT enabled FROM routine_notifications "
                "WHERE routine_id=? AND user_id=?",
                (routine["id"], self.actor),
            ).fetchone()
            if (bool(current["enabled"]) if current else False) != action.get(
                "expected_enabled"
            ):
                raise DomainError(
                    "La suscripción a notificaciones cambió. Revisa la rutina.",
                    "The notification subscription changed. Review the routine.",
                )
            self.c.execute(
                "INSERT INTO routine_notifications "
                "(routine_id,user_id,enabled,created_at,updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(routine_id,user_id) DO UPDATE SET "
                "enabled=excluded.enabled,updated_at=excluded.updated_at",
                (
                    routine["id"],
                    self.actor,
                    int(args["enabled"]),
                    stamp,
                    stamp,
                ),
            )
            entity = routine["id"]
        elif name == "save_site_note":
            profile = self.resolve_worksite(args.get("worksite"))["id"]
            self.c.execute(
                "INSERT INTO site_notes VALUES (?,?,?,?,?,?,?)",
                (entity, project, profile, args["content"], args["category"], self.actor, stamp),
            )
        elif name == "save_materials":
            self.replace_materials(
                args["worksite"],
                args["materials"],
                action.get("source_text", ""),
                mode="add",
                expected=action.get("expected_materials"),
            )
            entity = args["worksite"]
        elif name == "update_task_status":
            task = self.resolve_task(args["task"])
            if task["status"] != action["expected_status"]:
                raise DomainError(
                    "La tarea cambió desde tu solicitud. Consulta las tareas y vuelve a intentarlo.",
                    "The task changed since your request. Read the task list and try again.",
                )
            completed = args["status"] == "completed"
            self.c.execute(
                "UPDATE tasks SET status=?,completed_by=?,completed_at=? WHERE id=? AND project_id=?",
                (
                    args["status"],
                    self.actor if completed else None,
                    stamp if completed else None,
                    task["id"],
                    project,
                ),
            )
            entity = task["id"]
        else:
            raise DomainError("Acción no permitida.", "Operation not allowed.")
        metadata = (
            {"from": action["expected_status"], "to": args["status"]} if name == "update_task_status" else {}
        )
        if name == "assign_task":
            metadata = {"from": action["expected_assigned_to"], "to": assignee}
        if name != "save_materials":
            self.audit(name, entity, metadata)
        return entity

    def inspections(self, worksite=None):
        project, _ = self.scope()
        query = (
            "SELECT a.*,o.name AS worksite_name FROM inspections a "
            "JOIN worksites o ON o.id=a.worksite_id WHERE a.project_id=? "
            "AND NOT EXISTS (SELECT 1 FROM inspection_cancellations x WHERE x.inspection_id=a.id)"
        )
        params = [project]
        if worksite:
            query += " AND a.worksite_id=?"
            params.append(self.resolve_worksite(worksite)["id"])
        return [
            dict(r)
            for r in self.c.execute(
                query + " ORDER BY a.date_time IS NULL,a.date_time", params
            )
        ]

    def routines(self, worksite=None):
        project, _ = self.scope()
        query = (
            "SELECT r.*,o.name AS worksite_name FROM recurring_routines r "
            "JOIN worksites o ON o.id=r.worksite_id WHERE r.project_id=?"
        )
        params = [project]
        if worksite:
            query += " AND r.worksite_id=?"
            params.append(self.resolve_worksite(worksite)["id"])
        return [
            dict(row)
            for row in self.c.execute(
                query + " ORDER BY r.active DESC,r.next_at,r.id", params
            )
        ]

    def notes(self, worksite=None):
        project, _ = self.scope()
        query = (
            "SELECT n.*,u.name AS author,o.name AS worksite_name "
            "FROM site_notes n JOIN users u ON u.id=n.created_by "
            "JOIN worksites o ON o.id=n.worksite_id WHERE n.project_id=?"
        )
        params = [project]
        if worksite:
            query += " AND n.worksite_id=?"
            params.append(self.resolve_worksite(worksite)["id"])
        return [
            dict(r)
            for r in self.c.execute(
                query + " ORDER BY n.created_at", params
            )
        ]

    def record_catalog(self, limit=50):
        """Bounded semantic-selection context; every entry is scoped to this actor."""
        records = []
        for kind, rows in [("task", self.tasks(status="all")), ("note", self.notes()), ("inspection", self.inspections())]:
            for row in rows:
                text = row.get("description", row.get("content", row.get("title", "")))
                if kind == "inspection" and row.get("details"):
                    text += "; " + row["details"]
                records.append({
                    "id": kind + ":" + row["id"], "kind": kind, "text": text,
                    "created_at": row["created_at"], "status": row.get("status"),
                    "assignee": row.get("assignee_name"),
                    "date": row.get("due_date", row.get("date_time")),
                    "worksite": row.get("worksite_name"),
                })
        for routine in self.routines():
            records.append({
                "id": "routine:" + routine["id"],
                "kind": "routine",
                "text": (
                    f"{routine['description']}; {routine['kind']}; cada "
                    f"{routine['interval_value']} {routine['interval_unit']}"
                ),
                "created_at": routine["created_at"],
                "status": "active" if routine["active"] else "paused",
                "date": routine["next_at"],
                "worksite": routine["worksite_name"],
            })
        project, _ = self.scope()
        phone = self.c.execute(
            "SELECT phone_number FROM users WHERE id=?", (self.actor,)
        ).fetchone()["phone_number"]
        for reminder in self.c.execute(
            "SELECT id,body,scheduled_for FROM outbox "
            "WHERE notification_project_id=? AND notification_actor_id=? "
            "AND phone_number=? AND template_name!='' AND sent_at IS NULL "
            "AND cancelled_at IS NULL",
            (project, self.actor, phone),
        ):
            records.append({
                "id": "reminder:" + str(reminder["id"]),
                "kind": "reminder",
                "text": reminder["body"],
                "created_at": reminder["scheduled_for"],
                "status": "scheduled",
                "date": reminder["scheduled_for"],
                "worksite": None,
            })
        records.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
        return records if limit is None else [{**r, "text": r["text"][:250]} for r in records[:limit]]

    def selected_records(self, identifiers):
        available = {r["id"]: r for r in self.record_catalog(limit=None)}
        if any(identifier not in available for identifier in identifiers):
            raise DomainError("No pude verificar las referencias a los registros. Reformula tu pregunta.", "I could not verify those record references. Please rephrase your question.")
        return [available[identifier] for identifier in dict.fromkeys(identifiers)]

    def leave(self):
        project, _ = self.scope()
        m = self.membership()
        self.audit("member_left", self.actor)
        self.c.execute(
            "UPDATE invitations SET revoked_at=? WHERE project_id=? AND created_by=? AND used_at IS NULL",
            (now(), project, self.actor),
        )
        self.c.execute(
            "UPDATE tasks SET assigned_to=NULL WHERE project_id=? AND assigned_to=? AND status!='completed'",
            (project, self.actor),
        )
        self.c.execute("DELETE FROM member_relationships WHERE user_id=? AND project_id=?", (self.actor, project))
        self.c.execute("DELETE FROM memberships WHERE user_id=? AND project_id=?", (self.actor, project))
        if m["role"] == "admin":
            successor = self.c.execute(
                "SELECT user_id FROM memberships WHERE project_id=? ORDER BY joined_at,user_id LIMIT 1",
                (project,),
            ).fetchone()
            if successor:
                self.c.execute(
                    "UPDATE memberships SET role='admin' WHERE user_id=? AND project_id=?",
                    (successor["user_id"], project),
                )
            else:
                self.c.execute(
                    "UPDATE invitations SET revoked_at=? WHERE project_id=? AND used_at IS NULL",
                    (now(), project),
                )
