"""Проверяет код всех задач ПА на примерах из собранных условий."""
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
source = json.loads((ROOT / "data/attestation-2-conditions-8-9.json").read_text(encoding="utf-8"))
bundle = json.loads((ROOT / "src/mipt_auto/resources/attestation-solutions-8-9.json").read_text(encoding="utf-8"))
solutions = {(r["task_number"], r["fingerprint"]): r for r in bundle["solutions"]}
pattern = re.compile(r"Пример \d+\n\nВвод:\n\n(.*?)\n\nВывод:\n\n(.*?)(?=\nПример \d+\n|\Z)", re.S)
checked = 0
errors = []
for record in source["records"]:
    key = (record["task_number"], record["fingerprint"])
    solution = solutions[key]
    for number, (input_text, expected) in enumerate(pattern.findall(record["condition"]), 1):
        run = subprocess.run([sys.executable, "-c", solution["code"]],
                             input=input_text + "\n", text=True, capture_output=True, timeout=3)
        actual = run.stdout.rstrip("\n")
        if run.returncode or actual != expected.rstrip("\n"):
            errors.append((key[0], key[1][:8], number, run.stderr[:300], repr(actual), repr(expected.rstrip("\n"))))
        checked += 1
print(f"Проверено примеров: {checked}; ошибок: {len(errors)}")
for error in errors[:30]:
    print(error)
if errors:
    raise SystemExit(1)
