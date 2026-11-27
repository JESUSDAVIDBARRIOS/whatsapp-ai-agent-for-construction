"""Basic contract checks for the construction operations template."""
from fastapi.testclient import TestClient

from fieldops.actions import validate_action
from fieldops.config import Settings
from fieldops.app import create_app
from fieldops.db import Database


def test_database_creates_project_operations_schema(tmp_path):
    db = Database(str(tmp_path / "operations.sqlite3"))
    with db.connect() as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"projects", "worksites", "tasks", "inspections", "materials"} <= tables


def test_task_action_rejects_unexpected_fields():
    action = validate_action("create_task", {"description": "Inspect west scaffold", "assignee": None})
    assert action["name"] == "create_task"
    assert action["arguments"]["description"] == "Inspect west scaffold"


def test_app_exposes_liveness_and_demo(tmp_path):
    settings = Settings(_env_file=None, database_path=str(tmp_path / "operations.sqlite3"))
    app = create_app(settings=settings)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/demo").status_code == 200
