"""Update draft construction cases to use first-person project language."""
import json
from pathlib import Path

PATH = Path(__file__).resolve().parent / "data" / "tasks.jsonl"
PROMPTS = {
    "TASK-OPS-001-EN": ["Show me my tasks at North Site."],
    "TASK-OPS-001-ES": ["Muestra mis tareas en North Site."],
}

def main():
    cases=[json.loads(line) for line in PATH.read_text(encoding="utf-8").splitlines() if line]
    for case in cases:
        if case["id"] in PROMPTS:
            if case["review"] != "pending":
                raise ValueError("Refusing to change an already reviewed case")
            case["turns"]=PROMPTS[case["id"]]
    PATH.write_text("".join(json.dumps(case,ensure_ascii=False)+"\n" for case in cases),encoding="utf-8")

if __name__ == "__main__": main()
