"""Generate construction operations examples for the general eval harness."""
import json
from pathlib import Path

CASES = [
    ("TASK-OPS-001", "task", "Show my tasks", "Muestra mis tareas", "task", [["scaffold", "inspect"]]),
    ("INV-OPS-001", "materials", "List materials at North Site", "Lista los materiales de North Site", "shared knowledge", [["cement", "50 kg"]]),
    ("INSP-OPS-001", "inspection", "When is the scaffold check?", "¿Cuándo es la inspección del andamio?", "inspection planning", [["scaffold", "2035"]]),
]

def main():
    path = Path(__file__).resolve().parent / "data" / "tasks.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for case_id, fixture, en, es, category, groups in CASES:
        for language, prompt in (("en", en), ("es", es)):
            rows.append({"id": f"{case_id}-{language.upper()}", "contract_ids": ["OPS-01"],
                         "category": category, "language": language, "role": "project_member",
                         "fixture": fixture, "turns": [prompt], "scored_turn_indices": [0],
                         "expected": {"any": groups}, "forbidden": [], "state": "unchanged",
                         "baseline_eligible": True, "review": "pending"})
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    print(f"Wrote {len(rows)} draft cases to {path}")

if __name__ == "__main__":
    main()
