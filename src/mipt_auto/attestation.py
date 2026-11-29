"""Сбор условий программных задач промежуточной аттестации."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urljoin

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from .config import origin
from .errors import AppError
from .models import Task, normalize_title
from .portal import one_visible
from .storage import prepare_data_dir


ASSESSMENT_TITLE = "Промежуточная аттестация по модулю 1"
TASK_TITLE = re.compile(r"Задача промежуточной аттестации\s+([1-8])\b", re.I)


def normalize_condition(value: str) -> str:
    """Сохраняем пробелы и строки примеров: отличия вывода могут быть существенны."""
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").strip("\n")


def condition_hash(text: str) -> str:
    normalized = normalize_condition(text)
    if not normalized.strip():
        raise AppError("Условие задачи пустое; запись не сохранена.")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConditionRecord:
    course_key: str
    account_id: str
    task_number: int
    title: str
    condition: str
    fingerprint: str
    collected_at: str


class ConditionBank:
    """Локальный журнал: одна запись на аккаунт и номер задачи, без паролей и email."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {"schema_version": 1, "records": []}
        except (OSError, ValueError):
            raise AppError("Не удалось прочитать базу условий аттестации; файл не изменён.") from None
        if (not isinstance(raw, dict) or raw.get("schema_version") != 1
                or not isinstance(raw.get("records"), list)):
            raise AppError("Неизвестный формат базы условий аттестации; файл не изменён.")
        self.records = raw["records"]
        if any(not isinstance(record, dict) or
               not {"course_key", "account_id", "task_number", "title", "condition", "fingerprint", "collected_at"} <= record.keys()
               for record in self.records):
            raise AppError("База условий аттестации повреждена; файл не изменён.")

    def has(self, course_key: str, account_id: str, task_number: int) -> bool:
        return any(r["course_key"] == course_key and r["account_id"] == account_id
                   and r["task_number"] == task_number for r in self.records)

    def add(self, course_key: str, account_id: str, task_number: int,
            title: str, condition: str) -> tuple[ConditionRecord, bool]:
        if self.has(course_key, account_id, task_number):
            raise AppError("Условие этой задачи для аккаунта уже сохранено.")
        normalized = normalize_condition(condition)
        fingerprint = condition_hash(normalized)
        record = ConditionRecord(course_key, account_id, task_number, title,
                                 normalized, fingerprint, datetime.now(timezone.utc).isoformat())
        is_new = not any(r["course_key"] == course_key and r["fingerprint"] == fingerprint
                         for r in self.records)
        self.records.append(record.__dict__)
        try:
            self._save()
        except OSError:
            self.records.pop()
            raise AppError("Не удалось сохранить условие; база не изменена.") from None
        return record, is_new

    def unique_count(self, course_key: str) -> int:
        return len({r["fingerprint"] for r in self.records if r["course_key"] == course_key})

    def _save(self):
        prepare_data_dir(self.path.parent)
        descriptor, temporary = tempfile.mkstemp(prefix=".conditions-", suffix=".json", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"schema_version": 1, "records": self.records}, stream,
                          ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class AttestationCollector:
    def __init__(self, portal):
        self.portal = portal
        self.page = portal.page
        self.config = portal.config

    def collect_tasks(self) -> list[Task]:
        if not self.config.course_url:
            raise AppError("В профиле не указан адрес курса для сбора аттестации.")
        if self.page.url.rstrip("/") != self.config.course_url.rstrip("/"):
            self.portal.go(self.config.course_url)
        self.portal.ensure_origin()
        section = self.page.locator(
            f'details:has(> summary:has-text("{ASSESSMENT_TITLE}"))'
        ).filter(visible=True)
        section = one_visible(section, "раздел промежуточной аттестации", timeout_ms=30000)
        summary = section.locator(":scope > summary")
        if summary.count() != 1:
            raise AppError("Не найден заголовок раздела аттестации.")
        if section.get_attribute("open") is None:
            summary.click()
        try:
            section.locator("a[href]").filter(visible=True).first.wait_for(state="visible", timeout=10000)
        except PlaywrightTimeout:
            raise AppError("В разделе аттестации не появились ссылки на задачи.") from None
        deadline = time.monotonic() + 15
        while True:
            if self.portal.control:
                self.portal.control.check()
            records = section.locator("a[href]").evaluate_all("""links => links.map(link => ({
                title: link.innerText.replace(/\\s+/g, ' ').trim(),
                href: link.getAttribute('href')
            }))""")
            tasks = {}
            for record in records:
                match = TASK_TITLE.search(record["title"])
                if not match or not record["href"]:
                    continue  # Два теста в начале раздела не относятся к программным задачам.
                number = int(match[1])
                url = urljoin(self.page.url, record["href"])
                if (origin(url) != self.config.portal_origin or
                        not url.startswith(self.config.course_url.rstrip("/") + "/")):
                    raise AppError("Ссылка задачи аттестации ведёт вне выбранного курса.")
                if number in tasks:
                    raise AppError(f"Найдено несколько ссылок для задачи аттестации {number}.")
                tasks[number] = Task(str(number), f"Задача промежуточной аттестации {number}", url)
            if set(tasks) == set(range(1, 9)):
                break
            if time.monotonic() >= deadline:
                raise AppError(f"Найдено {len(tasks)} из 8 задач аттестации. Проверьте открытый раздел курса.")
            self.page.wait_for_timeout(250)
        return [tasks[number] for number in range(1, 9)]

    def condition_panel_text(self) -> str | None:
        # На реальной платформе вкладка «Задание» не всегда содержит aria-controls.
        # Содержимое читаем из самой видимой панели слева от редактора.
        host = self.page.locator("web-component-trenajer")
        scope = host if host.count() == 1 else self.page
        candidates = scope.locator('[role="tabpanel"]').evaluate_all("""panels => {
            const visible = node => node.getClientRects().length &&
                getComputedStyle(node).visibility !== 'hidden';
            return panels.filter(visible).filter(panel => {
                if (panel.querySelector('.monaco-editor') ||
                    panel.id.endsWith('-content-output')) return false;
                const text = panel.innerText || '';
                const root = panel.getRootNode();
                const editor = [...root.querySelectorAll('.monaco-editor')].find(visible);
                const editorX = editor?.getBoundingClientRect().left;
                const label = panel.getAttribute('aria-labelledby');
                const tab = label && (root.getElementById?.(label) ||
                    panel.ownerDocument.getElementById(label));
                const namedTask = tab?.textContent?.trim() === 'Задание';
                const hasStatementSections = /Входные данные|Выходные данные|Пример\\s*1/i.test(text);
                const leftOfEditor = editorX === undefined ||
                    panel.getBoundingClientRect().left < editorX;
                return leftOfEditor && (namedTask || hasStatementSections);
            }).map(panel => panel.innerText);
        }""")
        if len(candidates) != 1:
            return None
        normalized = normalize_condition(candidates[0])
        return normalized if len(normalized) >= 15 else None

    def collect_one(self, task: Task) -> str:
        self.portal.open_task(task)
        self.portal.ensure_origin()
        heading = one_visible(self.page.locator("h2.title_course"), "заголовок задачи аттестации", timeout_ms=30000)
        if normalize_title(heading.inner_text()) != normalize_title(task.title):
            raise AppError("Открыта другая задача аттестации; условие не сохранено.")
        deadline = time.monotonic() + 30
        started = False
        while True:
            if self.portal.control:
                self.portal.control.check()
            statement = self.condition_panel_text()
            if statement:
                return statement
            start = self.page.get_by_role("button", name=re.compile(r"начать\s+(?:новую\s+)?попытку", re.I)).filter(visible=True)
            if not started and start.count() == 1:
                start.click()
                started = True
                self.portal.notify("phase", f"{task.title}: попытка начата, читаю условие")
            if time.monotonic() >= deadline:
                raise AppError("Условие не появилось за 30 секунд; отправки не было.")
            self.page.wait_for_timeout(250)
