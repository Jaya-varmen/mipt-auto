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
from .storage import prepare_data_dir, private_json


ASSESSMENT_TITLE = "Промежуточная аттестация по модулю 1"
TASK_TITLE = re.compile(r"Задача промежуточной аттестации\s+([1-8])\b", re.I)
ATTESTATION_BANK_NAMES = {
    "python-10-11": "attestation-conditions-10-11.json",
    "python-8-9": "attestation-conditions-8-9.json",
}


def attestation_bank_path(data_dir: Path, course_key: str) -> Path:
    try:
        return Path(data_dir) / ATTESTATION_BANK_NAMES[course_key]
    except KeyError:
        raise AppError("Неизвестный курс для базы аттестации.") from None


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
    task_number: int
    title: str
    condition: str
    fingerprint: str
    collected_at: str


class ConditionBank:
    """Уникальные варианты условий и отдельный журнал уже просмотренных аккаунтов."""

    schema_version = 2

    @classmethod
    def for_course(cls, data_dir: Path, course_key: str) -> "ConditionBank":
        path = attestation_bank_path(data_dir, course_key)
        if path.exists():
            return cls(path)
        legacy = cls(Path(data_dir) / "attestation-conditions.json")
        bank = cls(path)
        bank.records = [record.copy() for record in legacy.records
                        if record["course_key"] == course_key]
        bank.seen = [item.copy() for item in legacy.seen
                     if item["course_key"] == course_key]
        try:
            bank._save()
        except OSError:
            raise AppError("Не удалось создать базу аттестации курса; исходный файл сохранён.") from None
        return bank

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {"schema_version": 2, "records": [], "seen": []}
        except (OSError, ValueError):
            raise AppError("Не удалось прочитать базу условий аттестации; файл не изменён.") from None
        if (not isinstance(raw, dict) or raw.get("schema_version") not in {1, 2}
                or not isinstance(raw.get("records"), list)):
            raise AppError("Неизвестный формат базы условий аттестации; файл не изменён.")
        required = {"course_key", "task_number", "title", "condition", "fingerprint", "collected_at"}
        source = raw["records"]
        if any(not isinstance(record, dict) or not required <= record.keys()
               or not isinstance(record["task_number"], int)
               or (raw["schema_version"] == 1 and "account_id" not in record)
               for record in source):
            raise AppError("База условий аттестации повреждена; файл не изменён.")
        if raw["schema_version"] == 1:
            unique = {}
            seen = {}
            for record in source:
                key = (record["course_key"], record["task_number"], record["fingerprint"])
                unique.setdefault(key, {field: record[field] for field in required})
                observation = (record["course_key"], record["account_id"], record["task_number"])
                seen.setdefault(observation, {"course_key": record["course_key"],
                                              "account_id": record["account_id"],
                                              "task_number": record["task_number"],
                                              "fingerprint": record["fingerprint"]})
            self.records = list(unique.values())
            self.seen = list(seen.values())
        else:
            seen = raw.get("seen")
            required_seen = {"course_key", "account_id", "task_number", "fingerprint"}
            if not isinstance(seen, list) or any(
                    not isinstance(item, dict) or not required_seen <= item.keys()
                    for item in seen):
                raise AppError("База условий аттестации повреждена; файл не изменён.")
            self.records = source
            self.seen = seen

    def has(self, course_key: str, account_id: str, task_number: int) -> bool:
        return any(r["course_key"] == course_key and r["account_id"] == account_id
                   and r["task_number"] == task_number for r in self.seen)

    def add(self, course_key: str, account_id: str, task_number: int,
            title: str, condition: str) -> tuple[ConditionRecord, bool]:
        if self.has(course_key, account_id, task_number):
            raise AppError("Условие этой задачи для аккаунта уже сохранено.")
        normalized = normalize_condition(condition)
        fingerprint = condition_hash(normalized)
        record = ConditionRecord(course_key, task_number, title, normalized,
                                 fingerprint, datetime.now(timezone.utc).isoformat())
        is_new = not any(r["course_key"] == course_key and r["task_number"] == task_number
                         and r["fingerprint"] == fingerprint for r in self.records)
        if is_new:
            self.records.append(record.__dict__)
        self.seen.append({"course_key": course_key, "account_id": account_id,
                          "task_number": task_number, "fingerprint": fingerprint})
        try:
            self._save()
        except OSError:
            self.seen.pop()
            if is_new:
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
                payload = {"schema_version": self.schema_version, "records": self.records}
                if hasattr(self, "seen"):
                    payload["seen"] = self.seen
                json.dump(payload, stream,
                          ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class AttestationCollector:
    def __init__(self, portal, diagnostic_path: Path | None = None):
        self.portal = portal
        self.page = portal.page
        self.config = portal.config
        self.diagnostic_path = diagnostic_path
        self.last_condition_diagnostic = {}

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
                href: link.getAttribute('href'),
                status: link.querySelector('svg.check_yes') ? 'completed' : 'unknown'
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
                tasks[number] = Task(str(number), f"Задача промежуточной аттестации {number}",
                                     url, record["status"])
            if set(tasks) == set(range(1, 9)):
                break
            if time.monotonic() >= deadline:
                raise AppError(f"Найдено {len(tasks)} из 8 задач аттестации. Проверьте открытый раздел курса.")
            self.page.wait_for_timeout(250)
        return [tasks[number] for number in range(1, 9)]

    def condition_panel_text(self) -> str | None:
        # Панель может находиться и вне web-component-trenajer, и внутри Shadow DOM.
        # Поэтому обходим всё дерево, но читаем только видимую панель задания.
        result = self.page.evaluate("""() => {
            const queryDeep = (root, selector) => {
                const found = [...root.querySelectorAll(selector)];
                for (const el of root.querySelectorAll('*')) {
                    if (el.shadowRoot) found.push(...queryDeep(el.shadowRoot, selector));
                }
                return found;
            };
            const visible = node => node.getClientRects().length &&
                getComputedStyle(node).visibility !== 'hidden';
            const composedText = node => {
                if (node.nodeType === Node.TEXT_NODE) {
                    return node.textContent.trim() ? node.textContent : '';
                }
                if (node.nodeType === Node.DOCUMENT_FRAGMENT_NODE) {
                    return [...node.childNodes].map(composedText).filter(Boolean).join('\\n');
                }
                if (node.nodeType !== Node.ELEMENT_NODE ||
                    getComputedStyle(node).visibility === 'hidden') return '';
                if (node.shadowRoot) return composedText(node.shadowRoot);
                if (!visible(node)) return '';
                // innerText не проходит сквозь Shadow DOM вложенных компонентов.
                if (![...node.querySelectorAll('*')].some(el => el.shadowRoot)) {
                    return node.innerText || '';
                }
                return [...node.childNodes].map(composedText).filter(Boolean).join('\\n');
            };
            const panels = queryDeep(document, '[role="tabpanel"]');
            const entries = panels.map(panel => {
                const text = composedText(panel);
                const root = panel.getRootNode();
                const label = panel.getAttribute('aria-labelledby');
                const tab = label && (root.getElementById?.(label) ||
                    panel.ownerDocument.getElementById(label));
                const namedTask = (tab?.textContent || '').trim() === 'Задание';
                const namedOutput = (tab?.textContent || '').trim() === 'Вывод';
                const input = /Входные\\s+данные/i.test(text);
                const output = /Выходные\\s+данные/i.test(text);
                const example = /Пример\\s*1/i.test(text);
                const isOutputPanel = panel.id.endsWith('-content-output') || namedOutput;
                const hasEditor = !!panel.querySelector('.monaco-editor');
                const isVisible = !!visible(panel);
                const isCandidate = isVisible && !isOutputPanel && !hasEditor &&
                    text.trim().length >= 15 && (namedTask || input || output || example);
                return {text, isCandidate, diagnostic: {
                    visible: isVisible,
                    length: text.length,
                    native_length: (panel.innerText || '').length,
                    named_task: namedTask,
                    output_panel: isOutputPanel,
                    has_editor: hasEditor,
                    input_heading: input,
                    output_heading: output,
                    example_heading: example,
                    candidate: isCandidate
                }};
            });
            return {
                candidates: entries.filter(entry => entry.isCandidate).map(entry => entry.text),
                diagnostic: {
                    panel_count: panels.length,
                    panels: entries.slice(0, 20).map(entry => entry.diagnostic),
                    panels_truncated: panels.length > 20,
                    editor_count: queryDeep(document, '.monaco-editor').length
                }
            };
        }""")
        self.last_condition_diagnostic = result["diagnostic"]
        candidates = result["candidates"]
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
        return self._read_condition(task)

    def _read_condition(self, task: Task) -> str:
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
                diagnostic_note = ""
                if self.diagnostic_path:
                    try:
                        private_json(self.diagnostic_path, self.last_condition_diagnostic)
                        diagnostic_note = f" Диагностика: {self.diagnostic_path.resolve()}."
                    except OSError:
                        pass
                raise AppError("Условие не появилось за 30 секунд; отправки не было." + diagnostic_note)
            self.page.wait_for_timeout(250)
