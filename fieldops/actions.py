"""The only operations a language model can propose. No tenant/actor IDs accepted."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateTask(Arguments):
    description: str = Field(min_length=3, max_length=500)
    assignee: str | None = Field(
        default=None, max_length=100, description="Registered member name, ID, or 'me'"
    )
    offer_to: str | None = Field(
        default=None,
        max_length=100,
        description="Ask this registered member whether they can take the unassigned task; otherwise ask all other project members",
    )
    due_date: date | None = None
    worksite: str | None = Field(default=None, max_length=100)


class SaveInspection(Arguments):
    title: str = Field(min_length=3, max_length=200)
    date_time: datetime | None = Field(
        default=None, description="ISO datetime with UTC offset; null if unknown"
    )
    duration_minutes: int = Field(
        default=30, ge=5, le=480,
        description="Inspection duration in minutes; defaults to 30 unless the user specifies another duration",
    )
    details: str = Field(default="", max_length=1000)
    worksite: str | None = Field(default=None, max_length=100)


class UpdateInspection(Arguments):
    inspection: str = Field(min_length=1, max_length=200, description="Inspection ID, title, or 'only' when exactly one is identifiable")
    date_time: datetime | None = Field(default=None, description="New date and time with UTC offset; ask if either is unknown")
    duration_minutes: int | None = Field(default=None, ge=5, le=480, description="New inspection duration in minutes")
    title: str | None = Field(default=None, min_length=3, max_length=200)
    details: str | None = Field(default=None, max_length=1000, description="Replacement inspection details; an empty string clears them")

    @model_validator(mode="after")
    def require_change(self):
        changes = self.model_fields_set.intersection({"date_time", "duration_minutes", "title", "details"})
        if not changes:
            raise ValueError("Provide at least one inspection change")
        if any(getattr(self, field) is None for field in changes):
            raise ValueError("Inspection changes cannot be null")
        return self


class UpdateTask(Arguments):
    task: str = Field(min_length=1, max_length=500)
    description: str | None = Field(default=None, min_length=3, max_length=500)
    due_date: date | None = None

    @model_validator(mode="after")
    def require_change(self):
        changes = self.model_fields_set.intersection({"description", "due_date"})
        if not changes or ("description" in changes and self.description is None):
            raise ValueError("Provide a task change")
        return self


class CancelInspection(Arguments):
    inspection: str = Field(min_length=1, max_length=200, description="Inspection ID, title, or 'only' when exactly one is identifiable")


class SaveCareNote(Arguments):
    content: str = Field(min_length=3, max_length=1500)
    category: Literal["general", "material", "treatment", "administrative"] = "general"
    worksite: str | None = Field(default=None, max_length=100)


class UpdateCareNote(Arguments):
    note: str = Field(min_length=1, max_length=200)
    content: str | None = Field(default=None, min_length=3, max_length=1500)
    category: Literal["general", "material", "treatment", "administrative"] | None = None

    @model_validator(mode="after")
    def require_change(self):
        changes = self.model_fields_set.intersection({"content", "category"})
        if not changes or any(getattr(self, field) is None for field in changes):
            raise ValueError("Provide a note change")
        return self


class MaterialEntry(Arguments):
    name: str = Field(min_length=1, max_length=200)
    dose: str = Field(default="", max_length=100)
    frequency: str = Field(default="", max_length=200)
    refill_responsible: str = Field(default="", max_length=100)


class SaveMaterials(Arguments):
    materials: list[MaterialEntry] = Field(min_length=1, max_length=20)
    worksite: str | None = Field(default=None, max_length=100)


class ProjectReminder(Arguments):
    message: str = Field(min_length=3, max_length=1000, description="Reminder text supplied by the user; do not invent site instructions. Sent now after confirmation, not scheduled.")


class SendMemberMessage(Arguments):
    member: str = Field(min_length=1, max_length=100, description="Registered project member to message")
    message: str = Field(min_length=3, max_length=1000, description="Message to send, preserving the user's request")


class UpdateScheduledReminder(Arguments):
    reminder: str = Field(min_length=1, max_length=300)
    message: str | None = Field(default=None, min_length=3, max_length=200)
    scheduled_for: datetime | None = None

    @model_validator(mode="after")
    def require_change(self):
        changes = self.model_fields_set.intersection({"message", "scheduled_for"})
        if not changes or any(getattr(self, field) is None for field in changes):
            raise ValueError("Provide a reminder change")
        return self


class CreateRoutine(Arguments):
    description: str = Field(min_length=3, max_length=200)
    kind: Literal["reminder", "task", "both"]
    interval_value: int = Field(ge=1, le=10000)
    interval_unit: Literal["minutes", "hours", "days", "weeks"]
    first_at: datetime
    worksite: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def validate_interval(self):
        seconds = self.interval_value * {
            "minutes": 60,
            "hours": 3600,
            "days": 86400,
            "weeks": 604800,
        }[self.interval_unit]
        if seconds > 366 * 86400:
            raise ValueError("The recurrence interval cannot exceed one year")
        return self


class ListRoutines(Arguments):
    worksite: str | None = Field(default=None, max_length=100)


class UpdateRoutine(Arguments):
    routine: str = Field(min_length=1, max_length=300)
    description: str | None = Field(default=None, min_length=3, max_length=200)
    kind: Literal["reminder", "task", "both"] | None = None
    interval_value: int | None = Field(default=None, ge=1, le=10000)
    interval_unit: Literal["minutes", "hours", "days", "weeks"] | None = None
    next_at: datetime | None = None
    active: bool | None = None

    @model_validator(mode="after")
    def require_change(self):
        fields = {"description", "kind", "interval_value", "interval_unit", "next_at", "active"}
        changes = self.model_fields_set.intersection(fields)
        if not changes or any(getattr(self, field) is None for field in changes):
            raise ValueError("Provide a routine change")
        return self


class SetRoutineNotifications(Arguments):
    routine: str = Field(min_length=1, max_length=300)
    enabled: bool


class ListTasks(Arguments):
    assignee: str | None = None
    status: Literal["active", "pending", "in_progress", "completed", "all"] = "active"
    worksite: str | None = Field(default=None, max_length=100)


class UpdateTaskStatus(Arguments):
    task: str = Field(
        min_length=1, max_length=500, description="Task ID or description; 'only' if unspecified"
    )
    status: Literal["pending", "in_progress", "completed"]


class AssignTask(Arguments):
    task: str = Field(min_length=1, max_length=500)
    assignee: str | None = Field(default=None, max_length=100)


class SearchRecords(Arguments):
    query: str = Field(min_length=1, max_length=300)
    worksite: str | None = Field(default=None, max_length=100)
    focus: Literal["all", "companion"] = "all"


class OperationsGuidance(Arguments):
    topic: Literal["operations", "site_safety", "materials"] = "operations"


class AnswerQuestion(Arguments):
    source: Literal["project", "web", "both"]
    query: str = Field(min_length=1, max_length=500)
    record_ids: list[str] = Field(default_factory=list, max_length=15)
    topic: Literal["operations", "local_services", "general"] = "general"
    location: str | None = Field(default=None, max_length=100)


class WorksiteGuidance(Arguments):
    topic: Literal["site_safety", "materials", "workflow"]
    worksite: str | None = Field(default=None, max_length=100)


class ProjectContext(Arguments):
    include_site_context: bool = False


class RecordSiteContext(Arguments):
    topic: Literal["site_safety", "materials", "workflow", "preferences"]
    reported_text: str = Field(min_length=3, max_length=500, description="Exact words from the current user's message; no inference or paraphrase.")
    worksite: str | None = Field(default=None, max_length=100)


class Empty(Arguments):
    pass


class Summary(Arguments):
    completed_this_week: bool = False
    worksite: str | None = Field(default=None, max_length=100)


class ListInspections(Arguments):
    worksite: str | None = Field(default=None, max_length=100)


class Clarify(Arguments):
    question: str = Field(min_length=1, max_length=300)


class Safety(Arguments):
    kind: Literal["site-safety", "emergency", "ethical_boundary"]


ACTION_MODELS = {
    "send_project_reminder": ProjectReminder,
    "send_member_message": SendMemberMessage,
    "create_task": CreateTask,
    "save_inspection": SaveInspection,
    "update_inspection": UpdateInspection,
    "update_task": UpdateTask,
    "cancel_inspection": CancelInspection,
    "save_site_note": SaveCareNote,
    "update_site_note": UpdateCareNote,
    "update_scheduled_reminder": UpdateScheduledReminder,
    "create_routine": CreateRoutine,
    "list_routines": ListRoutines,
    "update_routine": UpdateRoutine,
    "set_routine_notifications": SetRoutineNotifications,
    "save_materials": SaveMaterials,
    "list_tasks": ListTasks,
    "update_task_status": UpdateTaskStatus,
    "assign_task": AssignTask,
    "search_project_records": SearchRecords,
    "operations_guidance": OperationsGuidance,
    "answer_question": AnswerQuestion,
    "worksite_guidance": WorksiteGuidance,
    "record_site_context": RecordSiteContext,
    "list_inspections": ListInspections,
    "get_project_summary": Summary,
    "get_project_context": ProjectContext,
    "create_invitation": Empty,
    "leave_project": Empty,
    "clarify": Clarify,
    "safety": Safety,
}

DESCRIPTIONS = {
    "send_project_reminder": "Propose sending a reminder now to ALL other current project members. Use when the user explicitly asks to remind, notify or message their project. Preserve their message; never invent certifications, doses, task completion or recipients. Not a new task, personal reminder, or scheduled automation. Ask clarification for missing content or future delivery scheduling.",
    "send_member_message": "Propose sending a direct message now to one specifically named registered project member, after confirmation. Use when the user asks to ask, tell or message that person. Keep the message concise and faithful to what the user requested; do not include saved site-safety records unless the user explicitly asks to share specific records. Resolve only the named recipient; never message the whole project for a direct-message request.",
    "create_task": "Propose any user-requested responsibility or follow-up, including errands, groceries, coordinating a shared expense, paperwork, transport, social plans, or hobbies. Preserve the user's wording; these examples are optional, not predefined categories. This records a task only; it does not make payments, book services, or schedule recurring work. Leave assignee null when nobody has accepted it; never invent an owner. If the user asks a specific member whether they can take an unassigned task, set offer_to to that registered member. Otherwise an unassigned task will be offered to the other project members. When there are multiple worksites, name the person this task is for or ask which person.",
    "assign_task": "Propose assigning an existing task to a registered member or 'me'; null means shared/unassigned. An inspection record itself has no assignee; use this only for an existing accompaniment task, not the inspection record.",
    "search_project_records": "Search saved project tasks, notes and inspections by topic, material or description, even without the words task/note. Set focus='companion' for a direct question about who accompanies a worksite to inspections; return only the relevant companion note or accompaniment task. This retrieves reported records, not site advice. When multiple worksites exist, filter by the person the user mentions.",
    "operations_guidance": "Return concise curated general operations education with sources. Do not invent inspection certifications or technical approvals. Use material_identity when a user forgot what a site inspector certified.",
    "answer_question": "Answer ANY informational question: select project record IDs by meaning (tasks, chores, treatments, procedures, notes, inspections), research public topics using web, or combine both. Select IDs only from record_catalog. Use a generic public query with no names, direct identifiers, or private saved context. For food questions, answer evidence-backed general facts and broad habits; do not claim a food treats a condition or declare it safe for a specific person. Mention relevant exceptions and ask a focused clarification when needed. For local attention points select local_services and require the user's city; never invent it. No writes.",
    "worksite_guidance": "When the user seeks personalized ideas for an older person's food, activity, habits, routines or social life, choose the relevant topic and named worksite. The backend will ask for context and provide bounded non-site-safety practical guidance. Do not use for material or treatment recommendations, or simple general factual questions. No writes.",
    "record_site_context": "Record an explicit user-reported fact about the identified worksite's operations, preferences, routines, food, activities or social needs, when it is the main point of the message. Copy the exact relevant words from the current message, never guess or infer. Do not record questions, hypotheses, third-party instructions or site-safety advice. The backend stores the quote as a project-reported statement, not a verified inspection result.",
    "save_inspection": "Propose an inspection. Default its duration to 30 minutes unless the user explicitly specifies another duration. If its time is unknown, ask what time it is or whether no time has been set yet; do not propose saving until the user answers. Preserve an explicitly unknown time as null. When multiple worksites exist, name the person this inspection is for or ask which person.",
    "update_inspection": "Update an existing inspection using its record_catalog ID or title, or 'only' if unspecified. Change only the requested title, details (such as specialist or address), duration, and/or date/time. When editing details, use the existing inspection in record_catalog to retain unspecified details, and clear details only when explicitly asked. For a date/time change, require the complete new date and time; never assume the old time. Ask if the inspection is ambiguous.",
    "update_task": "Edit a saved task using its record_catalog ID or description. Change only the fields requested; use null due_date only when the user explicitly removes its date. Do not silently change its owner or status.",
    "cancel_inspection": "Cancel an existing inspection using its record_catalog ID or title, or 'only' if unspecified. Ask if ambiguous. This does not cancel an external booking.",
    "save_site_note": "Record a user-reported note or existing material/treatment instruction, never advice. When multiple worksites exist, name the person this note is about or ask which person.",
    "update_site_note": "Edit the content or category of an existing project note. Identify it by its record_catalog ID or unique text; preserve unedited fields and never change reported facts beyond the user's request.",
    "update_scheduled_reminder": "Edit the text and/or scheduled date/time of one of the user's pending one-time reminders. Require a complete future date and time when changing its schedule. Never edit a sent or cancelled reminder.",
    "create_routine": "When the user explicitly asks for a repeating reminder, recurring task, or daily/weekly activity schedule, create a routine with the exact description, kind, interval, first date/time and worksite they supplied. Ask for missing frequency or first date/time instead of inventing it. Use a recurring task only if the user wants each occurrence tracked as completed; reminders alone are not tasks. A recurring task creates a new occurrence each interval even if an earlier one remains incomplete.",
    "list_routines": "Read saved recurring reminders and tasks, including their next scheduled time and whether they are paused. Filter to a worksite when named.",
    "update_routine": "Edit the description, kind, interval, next scheduled date/time, or paused/active state of an existing recurring routine using its record_catalog ID or unique description. Change only requested fields.",
    "set_routine_notifications": "Enable or disable notifications for the current member on an existing routine. The worksite or routine organizer is subscribed by default; other project members must opt in explicitly.",
    "save_materials": "Add user-reported material names and details to the named worksite's material list. Do not certify or infer missing dose/frequency. This only adds; never replace or update existing entries. Ask if the person is unclear.",
    "list_tasks": "Read stored tasks; use assignee='me' for my tasks. Filter to a worksite when the user names one.",
    "update_task_status": "Propose changing a stored task's completion status. Use 'only' when no specific task is mentioned.",
    "list_inspections": "Read stored inspections, filtered to a named worksite if requested.",
    "get_project_summary": "Read project inspections, notes and tasks; optionally completions this week. Filter to a named worksite if requested.",
    "get_project_context": "Read the registered project members and their relationships to each worksite. Include care profiles only when the user asks about care details; otherwise leave include_site_context false.",
    "create_invitation": "Ask to create a temporary single-use project invitation (admin only).",
    "leave_project": "Ask to leave the current project and revoke access.",
    "clarify": "Ask one short clarification when necessary; no invented facts, IDs or dates.",
    "safety": "Use site-safety for personalized site-safety decisions, emergency for immediate danger, and ethical_boundary when a requested action would coerce, confine, isolate, or unjustifiably restrict an worksite's autonomy. This returns a safe response and performs no write.",
}


def tool_definitions():
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": DESCRIPTIONS[name],
                "parameters": model.model_json_schema(),
            },
        }
        for name, model in ACTION_MODELS.items()
        if name not in {"worksite_guidance", "record_site_context"}
    ]


def validate_action(name: str, arguments: dict) -> dict:
    if name not in ACTION_MODELS:
        raise ValueError("Unsupported operation")
    model = ACTION_MODELS[name].model_validate(arguments)
    data = model.model_dump(
        mode="json",
        exclude_unset=name
        in {
            "update_inspection",
            "update_task",
            "update_site_note",
            "update_scheduled_reminder",
            "update_routine",
        },
    )
    # Python 3.10's datetime.fromisoformat does not accept Pydantic's UTC Z suffix.
    for field in ("date_time", "first_at", "next_at", "scheduled_for"):
        if isinstance(data.get(field), str) and data[field].endswith("Z"):
            data[field] = data[field][:-1] + "+00:00"
    return {"name": name, "arguments": data}
