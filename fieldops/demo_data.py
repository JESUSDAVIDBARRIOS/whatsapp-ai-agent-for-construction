"""Create the shared, synthetic browser demo project and its starter records."""

from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from fieldops.db import now


DEMO_PROFILES = {
    "jordan": ("+999000000000101", "Jordan", "admin", "project_member"),
    "taylor": ("+999000000000102", "Taylor", "member", "project_member"),
    "site_lead": ("+999000000000103", "North Site", "worksite", "worksite"),
    "visitor": ("+999000000000104", "Visitor", None, None),
}


def ensure_demo_data(db, timezone):
    """Idempotently create profiles, project membership, and clearly synthetic records."""
    stamp = now()
    project_id, worksite_id = uuid4().hex, uuid4().hex
    with db.transaction() as c:
        if c.execute("SELECT 1 FROM demo_catalog_profiles LIMIT 1").fetchone():
            # Refresh only the starter content we own. Preserve any records added
            # by demo visitors after initialization.
            for phone, name, _, _ in DEMO_PROFILES.values():
                c.execute("UPDATE users SET name=? WHERE phone_number=?", (name, phone))
            phone = DEMO_PROFILES["site_lead"][0]
            maria_id = c.execute("SELECT id FROM users WHERE phone_number=?", (phone,)).fetchone()[0]
            demo = c.execute(
                "SELECT id,project_id FROM worksites WHERE name=? AND consent_basis='synthetic_demo'",
                ("North Site",),
            ).fetchone()
            if demo:
                c.execute(
                    "DELETE FROM site_notes WHERE worksite_id=? AND content=?",
                    (demo["id"], "DEMO: Sample materials entry for the operations workflow."),
                )
                c.execute(
                    "UPDATE site_notes SET content=? WHERE worksite_id=? AND content=?",
                    ("Deliveries require gate access before the morning shift; Jordan coordinates the crew.", demo["id"],
                     "DEMO: North Site prefers morning inspections and would like Taylor to accompany her when possible."),
                )
                c.execute(
                    "UPDATE site_notes SET content=? WHERE worksite_id=? AND content=?",
                    ("Deliveries require gate access before the morning shift; Jordan coordinates the crew.", demo["id"],
                     "North Site prefers morning inspections. Taylor usually accompanies her."),
                )
                c.execute(
                    "UPDATE materials SET refill_responsible='Jordan' WHERE worksite_id=? "
                    "AND refill_responsible='Jordan' AND source_text=?",
                    (demo["id"], "Synthetic materials records for the public demo."),
                )
                if not c.execute("SELECT 1 FROM materials WHERE worksite_id=? LIMIT 1", (demo["id"],)).fetchone():
                    for name, dose, frequency, refill_by in (
                        ("Cement bags", "50 kg bags", "deliver before 08:00", "Taylor"),
                        ("Rebar bundles", "12 mm bars", "deliver by end of shift", "Jordan"),
                    ):
                        c.execute(
                            "INSERT INTO materials (id,project_id,worksite_id,name,dose,frequency,refill_responsible,source_text,updated_at,updated_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (uuid4().hex, demo["project_id"], demo["id"], name, dose, frequency, refill_by,
                             "Synthetic materials records for the public demo.", stamp, maria_id),
                        )
                    c.execute("UPDATE worksite_profiles SET materials_updated_at=?,updated_at=? WHERE worksite_id=?", (stamp, stamp, demo["id"]))
            return

        for phone, name, _, _ in DEMO_PROFILES.values():
            c.execute(
                "INSERT OR IGNORE INTO users(id,phone_number,name,language,created_at) VALUES (?,?,?,?,?)",
                (uuid4().hex, phone, name, "en", stamp),
            )
            row = c.execute("SELECT id,name FROM users WHERE phone_number=?", (phone,)).fetchone()
            if row["name"] != name:
                c.execute("UPDATE users SET name=? WHERE phone_number=?", (name, phone))

        coordinator_phone, _, _, _ = DEMO_PROFILES["jordan"]
        ana_phone, _, _, _ = DEMO_PROFILES["taylor"]
        maria_phone, _, _, _ = DEMO_PROFILES["site_lead"]
        coordinator_id = c.execute("SELECT id FROM users WHERE phone_number=?", (coordinator_phone,)).fetchone()[0]
        ana_id = c.execute("SELECT id FROM users WHERE phone_number=?", (ana_phone,)).fetchone()[0]
        maria_id = c.execute("SELECT id FROM users WHERE phone_number=?", (maria_phone,)).fetchone()[0]

        c.execute("INSERT INTO projects VALUES (?,?,?,?,1,?)", (project_id, "DEMO - Northstar Build Team", coordinator_id, timezone, stamp))
        c.execute("INSERT INTO worksites VALUES (?,?,?,?,?,?,?)", (
            worksite_id, project_id, "North Site", "synthetic_demo", coordinator_id, stamp, stamp,
        ))
        c.execute("INSERT INTO worksite_profiles(worksite_id,updated_at) VALUES (?,?)", (worksite_id, stamp))
        for user_id, role, persona, relationship in (
            (coordinator_id, "admin", "project_member", "supervisor"),
            (ana_id, "member", "project_member", "coordinator"),
            (maria_id, "worksite", "worksite", "self"),
        ):
            c.execute("INSERT INTO memberships VALUES (?,?,?,?,?)", (user_id, project_id, role, persona, stamp))
            c.execute("INSERT INTO member_relationships VALUES (?,?,?,?)", (project_id, user_id, worksite_id, relationship))
        for profile, (phone, _, _, _) in DEMO_PROFILES.items():
            c.execute("INSERT INTO demo_catalog_profiles VALUES (?,?,?,?)", (profile, phone, None if profile == "visitor" else project_id, stamp))

        local_today = datetime.now(ZoneInfo(timezone)).date()
        cardiology = datetime.combine(local_today + timedelta(days=10), datetime.min.time().replace(hour=10), ZoneInfo(timezone)).isoformat()
        lab = datetime.combine(local_today + timedelta(days=14), datetime.min.time().replace(hour=9), ZoneInfo(timezone)).isoformat()
        c.execute("INSERT INTO inspections "
                  "(id,project_id,worksite_id,title,date_time,details,created_by,created_at) "
                  "VALUES (?,?,?,?,?,?,?,?)", (
            uuid4().hex, project_id, worksite_id, "North Site scaffold inspection", cardiology,
            "Synthetic inspection record for the Northstar Build demo.", coordinator_id, stamp,
        ))
        c.execute("INSERT INTO inspections "
                  "(id,project_id,worksite_id,title,date_time,details,created_by,created_at) "
                  "VALUES (?,?,?,?,?,?,?,?)", (
            uuid4().hex, project_id, worksite_id, "East Yard concrete delivery check", lab,
            "Synthetic delivery inspection record for the East Yard demo.", ana_id, stamp,
        ))
        c.execute("INSERT INTO site_notes VALUES (?,?,?,?,?,?,?)", (
            uuid4().hex, project_id, worksite_id,
            "Deliveries require gate access before the morning shift; Jordan coordinates the crew.",
            "general", coordinator_id, stamp,
        ))
        for name, dose, frequency, refill_by in (
            ("Cement bags", "50 kg bags", "deliver before 08:00", "Taylor"),
            ("Rebar bundles", "12 mm bars", "deliver by end of shift", "Jordan"),
        ):
            c.execute(
                "INSERT INTO materials (id,project_id,worksite_id,name,dose,frequency,refill_responsible,source_text,updated_at,updated_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uuid4().hex, project_id, worksite_id, name, dose, frequency, refill_by,
                 "Synthetic materials records for the public demo.", stamp, ana_id),
            )
        c.execute("UPDATE worksite_profiles SET materials_updated_at=?,updated_at=? WHERE worksite_id=?", (stamp, stamp, worksite_id))
        c.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?, 'pending', ?, ?, NULL, NULL)", (
            uuid4().hex, project_id, worksite_id, "Confirm access equipment for scaffold inspection", ana_id,
            (local_today + timedelta(days=8)).isoformat(), coordinator_id, stamp,
        ))
        c.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?, 'pending', ?, ?, NULL, NULL)", (
            uuid4().hex, project_id, worksite_id, "Receive concrete delivery tickets", coordinator_id,
            (local_today + timedelta(days=9)).isoformat(), ana_id, stamp,
        ))
