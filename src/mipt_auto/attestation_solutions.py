"""Точное сопоставление условий ПА с решениями и сбор неизвестных вариантов."""
from datetime import datetime, timezone
import json
from pathlib import Path

from .attestation import ConditionBank, condition_hash, normalize_condition
from .errors import AppError
from .storage import private_json


def solution_path(data_dir: Path, course_key: str) -> Path:
    suffix = {"python-8-9": "8-9", "python-10-11": "10-11"}.get(course_key)
    if suffix is None:
        raise AppError("Неизвестный курс для решений аттестации.")
    return Path(data_dir) / f"attestation-2-solutions-{suffix}.json"


def unknown_path(data_dir: Path, course_key: str) -> Path:
    return solution_path(data_dir, course_key).with_name(
        solution_path(data_dir, course_key).name.replace("solutions", "unknown"))


class AttestationSolutions:
    def __init__(self, path: Path, course_key: str):
        self.path = Path(path)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise AppError("Не удалось прочитать JSON решений аттестации.") from None
        if (not isinstance(raw, dict) or raw.get("schema_version") != 1
                or raw.get("course_key") != course_key or not isinstance(raw.get("solutions"), list)):
            raise AppError("Неверный формат JSON решений аттестации или выбран другой курс.")
        self.entries = {}
        for item in raw["solutions"]:
            if (not isinstance(item, dict) or not isinstance(item.get("task_number"), int)
                    or item["task_number"] not in range(1, 9)
                    or not all(isinstance(item.get(key), str) for key in ("fingerprint", "condition", "code"))
                    or condition_hash(item["condition"]) != item["fingerprint"]):
                raise AppError("В JSON решений аттестации есть неверная запись или отпечаток условия.")
            key = (item["task_number"], item["fingerprint"])
            if key in self.entries:
                raise AppError("В JSON решений аттестации есть повтор номера и условия.")
            self.entries[key] = item

    @classmethod
    def ensure_template(cls, data_dir: Path, course_key: str, bank: ConditionBank):
        path = solution_path(data_dir, course_key)
        suffix = "8-9" if course_key == "python-8-9" else "10-11"
        bundled_path = Path(__file__).resolve().parent / "resources" / f"attestation-solutions-{suffix}.json"
        bundled = cls(bundled_path, course_key) if bundled_path.exists() else None
        local = cls(path, course_key) if path.exists() else None
        if local is None or not local.entries:
            if bundled is not None and bundled.entries:
                return bundled
            records = sorted((r for r in bank.records if r["course_key"] == course_key),
                             key=lambda r: (r["task_number"], r["fingerprint"]))
            private_json(path, {"schema_version": 1, "course_key": course_key,
                                "solutions": [{"task_number": r["task_number"],
                                               "fingerprint": r["fingerprint"],
                                               "condition": r["condition"], "code": ""}
                                              for r in records]})
            local = cls(path, course_key)
        if bundled is not None:
            for key, entry in bundled.entries.items():
                if key not in local.entries or not local.entries[key]["code"].strip():
                    local.entries[key] = entry
        return local

    def find(self, task_number: int, condition: str) -> str | None:
        entry = self.entries.get((task_number, condition_hash(condition)))
        return entry["code"] if entry and entry["code"].strip() else None

    def ready_count(self) -> int:
        return sum(bool(item["code"].strip()) for item in self.entries.values())


class UnknownAttestationBank:
    def __init__(self, path: Path, course_key: str):
        self.path = Path(path)
        self.course_key = course_key
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {"schema_version": 1, "course_key": course_key, "records": []}
        except (OSError, ValueError):
            raise AppError("Не удалось прочитать файл неизвестных условий ПА.") from None
        if (not isinstance(raw, dict) or raw.get("schema_version") != 1
                or raw.get("course_key") != course_key or not isinstance(raw.get("records"), list)):
            raise AppError("Неверный формат файла неизвестных условий ПА.")
        self.records = raw["records"]

    def add(self, task_number: int, condition: str) -> bool:
        fingerprint = condition_hash(condition)
        if any(r.get("task_number") == task_number and r.get("fingerprint") == fingerprint
               for r in self.records):
            return False
        self.records.append({"task_number": task_number, "fingerprint": fingerprint,
                             "condition": normalize_condition(condition),
                             "found_at": datetime.now(timezone.utc).isoformat()})
        try:
            private_json(self.path, {"schema_version": 1, "course_key": self.course_key,
                                     "records": self.records})
        except OSError:
            self.records.pop()
            raise AppError("Не удалось сохранить неизвестное условие ПА.") from None
        return True
