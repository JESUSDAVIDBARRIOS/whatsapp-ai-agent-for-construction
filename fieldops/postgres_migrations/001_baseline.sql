-- Fresh-install PostgreSQL schema for FieldOps.

CREATE TABLE demo_sessions (
 token_hash TEXT PRIMARY KEY,
 expires REAL NOT NULL,
 created_at TEXT NOT NULL
);

CREATE TABLE research_pages (
 id TEXT PRIMARY KEY,
 answer TEXT NOT NULL,
 sources_json TEXT NOT NULL,
 suggestions_html TEXT NOT NULL,
 created_at TEXT NOT NULL,
 expires_at TEXT NOT NULL
);

CREATE TABLE users (
 id TEXT PRIMARY KEY, phone_number TEXT NOT NULL UNIQUE, name TEXT,
 language TEXT NOT NULL DEFAULT 'es' CHECK(language IN ('es','en')),
 created_at TEXT NOT NULL
, language_selected INTEGER NOT NULL DEFAULT 0
 CHECK(language_selected IN (0,1)));

CREATE TABLE web_codes (
 phone TEXT PRIMARY KEY, code_hash TEXT NOT NULL, salt TEXT NOT NULL,
 expires REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, requested REAL NOT NULL
);

CREATE TABLE web_link_requests (
 message_hash TEXT PRIMARY KEY,
 browser_hash TEXT NOT NULL UNIQUE,
 expires REAL NOT NULL,
 phone TEXT,
 consumed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE web_rate_limits (key TEXT PRIMARY KEY, count INTEGER NOT NULL, window_start REAL NOT NULL);

CREATE TABLE web_sessions (
 token_hash TEXT PRIMARY KEY, phone TEXT NOT NULL, expires REAL NOT NULL
);

CREATE TABLE conversation_states (
 user_id TEXT PRIMARY KEY REFERENCES users(id), state_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL
);

CREATE TABLE demo_profiles (
 session_hash TEXT NOT NULL REFERENCES demo_sessions(token_hash) ON DELETE CASCADE,
 profile TEXT NOT NULL CHECK(profile IN ('jordan','taylor','site_lead','visitor')),
 phone_number TEXT NOT NULL UNIQUE,
 PRIMARY KEY(session_hash,profile)
);

CREATE TABLE projects (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES users(id),
 timezone TEXT NOT NULL, synthetic INTEGER NOT NULL DEFAULT 1 CHECK(synthetic=1), created_at TEXT NOT NULL
);

CREATE TABLE user_crisis_locations (
 user_id TEXT PRIMARY KEY REFERENCES users(id),
 region TEXT NOT NULL CHECK(region IN ('us', 'bogota')),
 updated_at TEXT NOT NULL
);

CREATE TABLE audit_events (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), actor_id TEXT NOT NULL REFERENCES users(id),
 action TEXT NOT NULL, entity_id TEXT NOT NULL, created_at TEXT NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE demo_catalog_profiles (
 profile TEXT PRIMARY KEY CHECK(profile IN ('jordan','taylor','site_lead','visitor')),
 phone_number TEXT NOT NULL UNIQUE REFERENCES users(phone_number),
 project_id TEXT REFERENCES projects(id),
 created_at TEXT NOT NULL
);

CREATE TABLE invitations (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), code_hash TEXT NOT NULL UNIQUE,
 created_by TEXT NOT NULL REFERENCES users(id), expires_at TEXT NOT NULL,
 used_at TEXT, used_by TEXT REFERENCES users(id), revoked_at TEXT
);

CREATE TABLE memberships (
 user_id TEXT PRIMARY KEY REFERENCES users(id), project_id TEXT NOT NULL REFERENCES projects(id),
 role TEXT NOT NULL CHECK(role IN ('admin','member','worksite')),
 persona TEXT NOT NULL CHECK(persona IN ('project_member','worksite')), joined_at TEXT NOT NULL,
 UNIQUE(user_id,project_id)
);

CREATE TABLE messages (
 id BIGSERIAL PRIMARY KEY, channel TEXT NOT NULL CHECK(channel IN ('simulator','whatsapp')),
 external_id TEXT NOT NULL, phone_number TEXT NOT NULL, body TEXT NOT NULL,
 response TEXT, received_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, audio_media_id TEXT, access_project_id TEXT REFERENCES projects(id), access_user_id TEXT REFERENCES users(id), access_joined_at TEXT, access_checked INTEGER NOT NULL DEFAULT 0,
 UNIQUE(channel,external_id)
);

CREATE TABLE "worksites" (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), name TEXT NOT NULL,
 consent_basis TEXT NOT NULL CHECK(consent_basis IN ('synthetic_demo','self')),
 consented_by TEXT NOT NULL REFERENCES users(id), consented_at TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(id,project_id)
);

CREATE TABLE inspections (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), worksite_id TEXT NOT NULL REFERENCES worksites(id),
 title TEXT NOT NULL, date_time TEXT, details TEXT NOT NULL DEFAULT '',
 created_by TEXT NOT NULL REFERENCES users(id), created_at TEXT NOT NULL
);

CREATE TABLE care_context_entries (
 id TEXT PRIMARY KEY,
 project_id TEXT NOT NULL REFERENCES projects(id),
 worksite_id TEXT NOT NULL REFERENCES worksites(id) ON DELETE CASCADE,
 topic TEXT NOT NULL CHECK(topic IN ('food','activity','routine','social','operations','preferences')),
 kind TEXT NOT NULL CHECK(kind IN ('request','goal','constraints','reported_fact')),
 question TEXT NOT NULL DEFAULT '',
 content TEXT NOT NULL,
 reported_by TEXT NOT NULL REFERENCES users(id),
 created_at TEXT NOT NULL
);

CREATE TABLE site_notes (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), worksite_id TEXT NOT NULL REFERENCES worksites(id),
 content TEXT NOT NULL, category TEXT NOT NULL CHECK(category IN ('general','material','treatment','administrative')),
 created_by TEXT NOT NULL REFERENCES users(id), created_at TEXT NOT NULL
);

CREATE TABLE worksite_profile_details (
 id TEXT PRIMARY KEY,
 project_id TEXT NOT NULL REFERENCES projects(id),
 worksite_id TEXT NOT NULL REFERENCES worksites(id) ON DELETE CASCADE,
 detail_type TEXT NOT NULL CHECK(detail_type IN (
  'conditions','allergies','insurer','treating_site supervisor','records_location',
  'project_participants','emergency_decider','emergency_contact','caregiver_schedule',
  'usual_companion','transport','insurer_requires_companion'
 )),
 content TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 updated_by TEXT NOT NULL REFERENCES users(id),
 UNIQUE(worksite_id,detail_type)
);

CREATE TABLE worksite_profiles (
 worksite_id TEXT PRIMARY KEY REFERENCES worksites(id) ON DELETE CASCADE,
 age INTEGER CHECK(age IS NULL OR age BETWEEN 0 AND 125),
 birth_year INTEGER CHECK(birth_year IS NULL OR birth_year >= 1900),
 living_arrangement TEXT,
 can_go_out TEXT CHECK(can_go_out IS NULL OR can_go_out IN ('independently','accompanied','does_not_go_out','unknown')),
 material_management TEXT CHECK(material_management IS NULL OR material_management IN ('independently','reminders','assisted','not_applicable','unknown')),
 bathing_dressing TEXT CHECK(bathing_dressing IS NULL OR bathing_dressing IN ('no_help','sometimes','always','unknown')),
 interests TEXT,
 materials_updated_at TEXT,
 updated_at TEXT NOT NULL,
 CHECK(age IS NULL OR birth_year IS NULL)
);

CREATE TABLE materials (
 id TEXT PRIMARY KEY,
 project_id TEXT NOT NULL REFERENCES projects(id),
 worksite_id TEXT NOT NULL REFERENCES worksites(id) ON DELETE CASCADE,
 name TEXT NOT NULL,
 dose TEXT NOT NULL DEFAULT '',
 frequency TEXT NOT NULL DEFAULT '',
 refill_responsible TEXT NOT NULL DEFAULT '',
 source_text TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 updated_by TEXT NOT NULL REFERENCES users(id)
);

CREATE TABLE member_relationships (
 project_id TEXT NOT NULL REFERENCES projects(id),
 user_id TEXT NOT NULL REFERENCES users(id),
 worksite_id TEXT NOT NULL REFERENCES worksites(id),
 relationship TEXT NOT NULL,
 PRIMARY KEY(user_id,worksite_id),
 FOREIGN KEY(user_id,project_id) REFERENCES memberships(user_id,project_id) ON DELETE CASCADE,
 FOREIGN KEY(worksite_id,project_id) REFERENCES worksites(id,project_id)
);

CREATE TABLE recurring_routines (
 id TEXT PRIMARY KEY,
 project_id TEXT NOT NULL REFERENCES projects(id),
 worksite_id TEXT NOT NULL REFERENCES worksites(id),
 created_by TEXT NOT NULL REFERENCES users(id),
 default_user_id TEXT NOT NULL REFERENCES users(id),
 description TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('reminder','task','both')),
 interval_value INTEGER NOT NULL CHECK(interval_value > 0),
 interval_unit TEXT NOT NULL CHECK(interval_unit IN ('minutes','hours','days','weeks')),
 first_at TEXT NOT NULL,
 next_at TEXT NOT NULL,
 timezone TEXT NOT NULL,
 next_summary_at TEXT NOT NULL,
 last_summary_at TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);

CREATE TABLE tasks (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), worksite_id TEXT NOT NULL REFERENCES worksites(id),
 description TEXT NOT NULL, assigned_to TEXT REFERENCES users(id), due_date TEXT,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','in_progress','completed')),
 created_by TEXT NOT NULL REFERENCES users(id), created_at TEXT NOT NULL,
 completed_by TEXT REFERENCES users(id), completed_at TEXT,
 CHECK((status='completed' AND completed_by IS NOT NULL AND completed_at IS NOT NULL)
 OR (status!='completed' AND completed_by IS NULL AND completed_at IS NULL))
);

CREATE TABLE inspection_cancellations (
 inspection_id TEXT PRIMARY KEY REFERENCES inspections(id),
 cancelled_by TEXT NOT NULL REFERENCES users(id),
 cancelled_at TEXT NOT NULL
);

CREATE TABLE "outbox" (
 id BIGSERIAL PRIMARY KEY,
 message_id BIGINT NOT NULL REFERENCES messages(id),
 phone_number TEXT NOT NULL, body TEXT NOT NULL, sent_at TEXT,
 attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
 failed INTEGER NOT NULL DEFAULT 0, buttons_json TEXT NOT NULL DEFAULT '[]',
 notification_project_id TEXT REFERENCES projects(id), cancelled_at TEXT,
 notification_kind TEXT NOT NULL DEFAULT 'join'
  CHECK(notification_kind IN ('join','reminder','task_offer','task_update')),
 notification_actor_id TEXT REFERENCES users(id),
 template_name TEXT NOT NULL DEFAULT '', template_language TEXT NOT NULL DEFAULT '',
 scheduled_for TEXT, template_parameter_name TEXT NOT NULL DEFAULT '',
 access_project_id TEXT REFERENCES projects(id),
 access_user_id TEXT REFERENCES users(id), access_joined_at TEXT,
 sequence INTEGER NOT NULL DEFAULT 0, routine_id TEXT REFERENCES recurring_routines(id),
 UNIQUE(message_id,phone_number,sequence)
);

CREATE TABLE routine_notifications (
 routine_id TEXT NOT NULL REFERENCES recurring_routines(id) ON DELETE CASCADE,
 user_id TEXT NOT NULL REFERENCES users(id),
 enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(routine_id,user_id)
);

CREATE TABLE routine_occurrences (
 id TEXT PRIMARY KEY,
 routine_id TEXT NOT NULL REFERENCES recurring_routines(id),
 due_at TEXT NOT NULL,
 task_id TEXT UNIQUE REFERENCES tasks(id),
 created_at TEXT NOT NULL,
 UNIQUE(routine_id,due_at)
);

CREATE TABLE task_offers (
 id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 project_id TEXT NOT NULL REFERENCES projects(id),
 offered_to TEXT NOT NULL REFERENCES users(id),
 created_by TEXT NOT NULL REFERENCES users(id),
 outbox_id BIGINT REFERENCES outbox(id),
 status TEXT NOT NULL CHECK(status IN ('pending','accepted','declined','cancelled','expired')),
 created_at TEXT NOT NULL,
 expires_at TEXT NOT NULL,
 responded_at TEXT
);

CREATE INDEX idx_inspections_project_date ON inspections(project_id,date_time);

CREATE INDEX idx_care_context_recipient ON care_context_entries(project_id,worksite_id,created_at);

CREATE INDEX idx_demo_sessions_expiry ON demo_sessions(expires);

CREATE INDEX idx_materials_profile ON materials(worksite_id,updated_at);

CREATE INDEX idx_memberships_project ON memberships(project_id);

CREATE INDEX idx_messages_pending ON messages(channel,failed,next_attempt);

CREATE INDEX idx_notes_project ON site_notes(project_id);

CREATE INDEX idx_worksites_project ON worksites(project_id);

CREATE INDEX idx_outbox_recipient ON outbox(phone_number,id);

CREATE INDEX idx_outbox_routine_pending
 ON outbox(routine_id,sent_at,cancelled_at);

CREATE INDEX idx_recurring_routines_due
 ON recurring_routines(active,next_at);

CREATE INDEX idx_research_pages_expiry ON research_pages(expires_at);

CREATE INDEX idx_routine_occurrences_due
 ON routine_occurrences(routine_id,due_at);

CREATE INDEX idx_task_offers_recipient
 ON task_offers(offered_to,status,expires_at);

CREATE INDEX idx_tasks_project_status ON tasks(project_id,status);

CREATE INDEX idx_web_link_expiry ON web_link_requests(expires);

CREATE UNIQUE INDEX idx_task_offers_pending
 ON task_offers(task_id,offered_to) WHERE status='pending';

CREATE TABLE demo_notifications (
 id TEXT PRIMARY KEY,
 message_id BIGINT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
 recipient_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 sender_user_id TEXT NOT NULL REFERENCES users(id),
 kind TEXT NOT NULL CHECK(kind IN ('reminder','task_offer','task_update')),
 body TEXT NOT NULL,
 created_at TEXT NOT NULL,
 UNIQUE(message_id,recipient_user_id)
);
CREATE INDEX idx_demo_notifications_recipient ON demo_notifications(recipient_user_id,created_at,id);

CREATE TABLE inspection_followups (
 inspection_id TEXT PRIMARY KEY REFERENCES inspections(id) ON DELETE CASCADE,
 due_at TEXT NOT NULL,
 outbox_id BIGINT REFERENCES outbox(id),
 completed_at TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE INDEX idx_inspection_followups_due
 ON inspection_followups(due_at,completed_at,outbox_id);

ALTER TABLE inspections
 ADD COLUMN duration_minutes INTEGER NOT NULL DEFAULT 30
 CHECK(duration_minutes BETWEEN 5 AND 480);

CREATE TABLE inspection_followup_recipients (
 inspection_id TEXT NOT NULL REFERENCES inspection_followups(inspection_id) ON DELETE CASCADE,
 user_id TEXT NOT NULL REFERENCES users(id),
 outbox_id BIGINT NOT NULL REFERENCES outbox(id),
 completed_at TEXT,
 created_at TEXT NOT NULL,
 PRIMARY KEY(inspection_id,user_id)
);
INSERT INTO inspection_followup_recipients (inspection_id,user_id,outbox_id,created_at)
 SELECT f.inspection_id,x.notification_actor_id,f.outbox_id,f.created_at
 FROM inspection_followups f JOIN outbox x ON x.id=f.outbox_id
 WHERE x.notification_actor_id IS NOT NULL;
