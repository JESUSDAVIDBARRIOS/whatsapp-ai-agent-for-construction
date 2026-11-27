"""Run a synthetic construction project walkthrough in a temporary database."""
import argparse
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from fieldops.config import Settings
from fieldops.db import Database
from fieldops.engine import ConversationEngine
from fieldops.providers import DemoInterpreter, build_interpreter

def run(language="en", offline=False):
    with TemporaryDirectory(prefix="fieldops-demo-") as directory:
        settings = Settings(_env_file=None, ai_provider="demo") if offline else Settings()
        settings = settings.model_copy(update={"whatsapp_enabled": False, "database_path": str(Path(directory) / "demo.sqlite3")})
        interpreter = DemoInterpreter(settings.project_timezone) if offline else build_interpreter(settings)
        engine = ConversationEngine(Database(settings.db_path), interpreter, settings)
        phone = "+999000000101"
        def send(text):
            reply = str(engine.handle(phone, text, uuid4().hex))
            print(f"You: {text}\nFieldOps: {reply}\n")
            return reply
        es = language == "es"
        for text in (["Crear proyecto", "Northstar Build", "North Site", "s?"] if es else
                     ["Create project", "Northstar Build", "North Site", "yes"]): send(text)
        draft = send("Crear tarea inspeccionar andamio en North Site" if es else "Create task inspect scaffold at North Site")
        if "confirm" in draft.lower() or "confirmar" in draft.lower() or "guardar" in draft.lower():
            send("s?" if es else "yes")
        send("Resumen" if es else "Summary")

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser=argparse.ArgumentParser(); parser.add_argument("--language",choices=["es","en"],default="en"); parser.add_argument("--offline",action="store_true"); args=parser.parse_args()
    run(args.language,args.offline)
