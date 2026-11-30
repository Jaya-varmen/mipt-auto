"""Условия обычных задач выбранного модуля, отдельно от аттестации."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path

from .attestation import AttestationCollector, ConditionBank, condition_hash, normalize_condition
from .errors import AppError
from .models import Task


MODULE_BANK_NAMES = {
    "python-10-11": "module-conditions-10-11.json",
    "python-8-9": "module-conditions-8-9.json",
}


def module_bank_path(data_dir: Path, course_key: str) -> Path:
    try:
        return Path(data_dir) / MODULE_BANK_NAMES[course_key]
    except KeyError:
        raise AppError("Неизвестный курс для базы условий модуля.") from None


@dataclass(frozen=True)
class ModuleConditionRecord:
    course_key: str
    account_id: str
    task_id: str
    title: str
    condition: str
    fingerprint: str
    collected_at: str


class ModuleConditionBank(ConditionBank):
    """Одно условие на курс и ID задачи, независимо от аккаунта."""

    schema_version = 1

    @classmethod
    def for_course(cls, data_dir: Path, course_key: str) -> "ModuleConditionBank":
        path = module_bank_path(data_dir, course_key)
        if path.exists():
            return cls(path)
        legacy_path = Path(data_dir) / "module-conditions.json"
        legacy = cls(legacy_path)
        bank = cls(path)
        bank.records = [record.copy() for record in legacy.records
                        if record["course_key"] == course_key]
        try:
            bank._save()
        except OSError:
            raise AppError("Не удалось создать базу условий курса; исходный файл сохранён.") from None
        return bank

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {"schema_version": 1, "records": []}
        except (OSError, ValueError):
            raise AppError("Не удалось прочитать базу условий модуля; файл не изменён.") from None
        if (not isinstance(raw, dict) or raw.get("schema_version") != 1
                or not isinstance(raw.get("records"), list)):
            raise AppError("Неизвестный формат базы условий модуля; файл не изменён.")
        required = {"course_key", "account_id", "task_id", "title", "condition", "fingerprint", "collected_at"}
        self.records = raw["records"]
        if any(not isinstance(record, dict) or not required <= record.keys()
               or not isinstance(record["task_id"], str) for record in self.records):
            raise AppError("База условий модуля повреждена; файл не изменён.")

    def has(self, course_key: str, task_id: str) -> bool:
        return any(r["course_key"] == course_key and r["task_id"] == task_id
                   for r in self.records)

    def task_count(self, course_key: str) -> int:
        return len({r["task_id"] for r in self.records if r["course_key"] == course_key})

    def add(self, course_key: str, account_id: str, task_id: str,
            title: str, condition: str) -> tuple[ModuleConditionRecord, bool]:
        if self.has(course_key, task_id):
            raise AppError("Условие этой задачи для курса уже сохранено.")
        normalized = normalize_condition(condition)
        fingerprint = condition_hash(normalized)
        record = ModuleConditionRecord(course_key, account_id, task_id, title,
                                       normalized, fingerprint, datetime.now(timezone.utc).isoformat())
        is_new = not any(r["course_key"] == course_key and r["task_id"] == task_id
                         and r["fingerprint"] == fingerprint for r in self.records)
        self.records.append(record.__dict__)
        try:
            self._save()
        except OSError:
            self.records.pop()
            raise AppError("Не удалось сохранить условие; база не изменена.") from None
        return record, is_new


class ModuleConditionCollector(AttestationCollector):
    """Использует проверенную панель задания для обычных задач модуля."""

    def collect_one(self, task: Task) -> str:
        self.portal.open_task(task)
        self.portal.ensure_origin()
        self.portal.verify_task(task)
        return self._read_condition(task)
