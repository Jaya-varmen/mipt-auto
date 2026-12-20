from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import re
import unicodedata

from .errors import AppError, TaskUnavailable

TASK_PATTERN = re.compile(r"^Задача\s+(\d+(?:\.\d+){2,})\.?\s+(.+)$", re.IGNORECASE)


class Result(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class Task:
    task_id: str
    title: str
    url: str
    status: str = "unknown"


MANDATORY_LESSONS = {
    f"2.{topic}": frozenset(f"2.{topic}.{number}" for number in range(1, 16))
    for topic in range(1, 7)
}
MANDATORY_IDS = frozenset().union(*MANDATORY_LESSONS.values())
LESSON_MINIMUM = 3
MANDATORY_TARGET = 73


@dataclass
class MandatoryProgress:
    accepted: set[str]
    unknown: set[str]

    @classmethod
    def from_tasks(cls, tasks):
        accepted = {t.task_id for t in tasks if t.status == "completed"} & MANDATORY_IDS
        pending = {t.task_id for t in tasks if t.status in {"incomplete", "not_started"}}
        return cls(accepted, set(MANDATORY_IDS.difference(accepted, pending)))

    @staticmethod
    def short_lessons(done):
        counts = {lesson: len(done & ids) for lesson, ids in MANDATORY_LESSONS.items()}
        return {lesson: count for lesson, count in counts.items() if count < LESSON_MINIMUM}

    @property
    def target_met(self):
        return len(self.accepted) >= MANDATORY_TARGET and not self.short_lessons(self.accepted)

    @property
    def label(self):
        prefix = "≥" if self.unknown else ""
        return f"{prefix}{len(self.accepted)}/{len(MANDATORY_IDS)}"


@dataclass(frozen=True)
class Solution:
    course_key: str
    task_id: str
    title: str
    code: str


def normalize_title(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split()).replace("ё", "е")


def parse_task_title(text: str):
    match = TASK_PATTERN.fullmatch(" ".join(text.split()))
    return (match.group(1), match.group(2)) if match else None


def load_solution(path: Path, course_key: str, task: Task) -> Solution:
    solution = SolutionLibrary.from_file(path).find(course_key, task)
    if solution is None:
        raise TaskUnavailable("Для этого курса и ID нужно ровно одно решение.")
    return solution


class SolutionLibrary:
    def __init__(self, entries: list[Solution]):
        self.entries = {}
        for entry in entries:
            if not all(isinstance(v, str) and v.strip() for v in (entry.course_key, entry.task_id, entry.title, entry.code)):
                raise AppError("В библиотеке есть пустые или некорректные поля.")
            key = (entry.course_key, entry.task_id)
            if key in self.entries:
                raise AppError("В библиотеке повторяются курс и ID задачи.")
            self.entries[key] = entry

    @classmethod
    def from_file(cls, path):
        return cls(_read_solutions(path))

    @classmethod
    def for_module(cls, path, course_key):
        entries = [item for item in _read_solutions(path)
                   if item.course_key == course_key and item.task_id.startswith("2.")]
        if not entries:
            raise TaskUnavailable("Выберите JSON с решениями второго модуля для этого курса.")
        return cls(entries)

    def find(self, course_key, task):
        solution = self.entries.get((course_key, task.task_id))
        if solution and normalize_title(solution.title) != normalize_title(task.title):
            raise TaskUnavailable("Название задачи не совпадает с библиотекой решений.")
        return solution


def _read_solutions(path: Path) -> list[Solution]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError
        entries = [Solution(**item) for item in raw]
        if any(not all(isinstance(v, str) for v in (e.course_key, e.task_id, e.title, e.code)) for e in entries):
            raise ValueError
    except (OSError, ValueError, TypeError):
        raise AppError("Не удалось прочитать библиотеку решений.") from None
    return entries

