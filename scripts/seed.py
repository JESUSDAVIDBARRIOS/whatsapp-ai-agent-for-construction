"""Seed a synthetic construction project into the configured local database."""
from uuid import uuid4
from fieldops.config import Settings
from fieldops.db import Database
from fieldops.engine import ConversationEngine
from fieldops.providers import DemoInterpreter

def main():
    settings=Settings(); engine=ConversationEngine(Database(settings.db_path),DemoInterpreter(settings.project_timezone),settings)
    phone="+999000000101"
    for text in ["Create project","Northstar Build","North Site","yes","Create task inspect scaffold at North Site","yes"]:
        engine.handle(phone,text,uuid4().hex)
    print("Seeded the synthetic Northstar Build project.")
    print("Open /demo and ask for a summary or task list.")

if __name__ == "__main__": main()
