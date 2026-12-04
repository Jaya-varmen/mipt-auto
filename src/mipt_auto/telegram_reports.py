"""Настройки на компьютере и надёжная доставка диагностических JSON через Bot API."""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, Request
from uuid import uuid4

from .errors import AppError
from .updater import _https_context


def user_directory():
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "MIPT Auto"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/MIPT Auto"
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "mipt-auto"


@dataclass(frozen=True)
class TelegramSettings:
    enabled: bool = False
    token: str = field(default="", repr=False)
    chat_id: str = ""
    device: str = ""

    def validate(self):
        if not isinstance(self.enabled, bool) or any(
            not isinstance(value, str) for value in (self.token, self.chat_id, self.device)
        ):
            raise AppError("Не удалось прочитать настройки Telegram.")
        if self.enabled and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", self.token):
            raise AppError("Проверьте токен бота из BotFather.")
        if self.enabled and not re.fullmatch(r"-?[1-9]\d*", self.chat_id):
            raise AppError("Введите числовой ID чата Telegram.")
        if self.enabled and not 1 <= len(self.device.strip()) <= 80:
            raise AppError("Введите название компьютера длиной до 80 символов.")

    @property
    def destination(self):
        return hashlib.sha256(f"{self.token.partition(':')[0]}/{self.chat_id}".encode()).hexdigest()


class DeliveryError(Exception):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def send_document(settings, reports):
    """Один запрос на файл и подпись. Ответы Telegram и URL с токеном в лог не пишутся."""
    first = reports[0]
    caption = f"MIPT Auto · {settings.device}\n{first['kind']} · {first['app_version']}"
    context = first.get("context", {})
    if context.get("course"):
        caption += f" · {context['course']}"
    if task := context.get("task"):
        caption += f"\nЗадача {task['id']} · {task.get('title', '')}"
    caption += "\n" + first.get("summary", "")
    if phase := context.get("phase"):
        caption += f"\nЭтап: {phase}"
    if exc := first.get("exceptions"):
        caption += "\n" + exc[0]["type"] + " " + exc[0].get("message", "")[:160]
    if submission := context.get("submission"):
        if submission.get("click_event_seen"):
            caption += "\nНажатие «Проверить код» подтверждено."
        elif submission["click_attempted"]:
            caption += "\nБыла попытка отправки. Нажатие не подтверждено."
        else:
            caption += "\nДо нажатия «Проверить код» дело не дошло."
    if len(reports) > 1:
        caption += f"\nВ сводке событий: {len(reports)}"
    boundary = uuid4().hex
    filename = "mipt-" + first["id"] + ".json"
    document = json.dumps(reports if len(reports) > 1 else first, ensure_ascii=False, indent=2)
    parts = []
    for name, value in (("chat_id", settings.chat_id), ("caption", caption[:850])):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n')
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                 f'Content-Type: application/json\r\n\r\n{document}\r\n--{boundary}--\r\n')
    request = Request("https://api.telegram.org/bot" + settings.token + "/sendDocument",
                      data="".join(parts).encode(), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        opener = build_opener(_NoRedirect(), HTTPSHandler(context=_https_context()))
        with opener.open(request, timeout=10) as response:
            payload = json.load(response)
        if not payload.get("ok"):
            raise DeliveryError("Telegram не подтвердил доставку.")
    except HTTPError as exc:
        with closing(exc):
            if exc.code == 429:
                try:
                    wait = int(json.loads(exc.read(4096)).get("parameters", {}).get("retry_after", 60))
                except (ValueError, TypeError, AttributeError):
                    wait = 60
                raise DeliveryError("Telegram попросил отложить отправку.", max(1, wait)) from None
            hint = {400: "Проверьте ID чата и отправьте боту /start.", 401: "Проверьте токен бота.",
                    403: "Разрешите боту сообщения и отправьте /start."}.get(exc.code, "Запрос будет повторён.")
            raise DeliveryError(f"Telegram HTTP {exc.code}. {hint}") from None
    except (OSError, URLError, ValueError) as exc:
        raise DeliveryError(f"Нет подтверждения доставки ({type(exc).__name__}).") from None


_LEGACY_TASK_NOTICES = frozenset({
    "В базе нет решения для выбранных курса, ID и названия задачи.",
    "Выбранная задача не найдена в модуле.",
    "Эта задача уже отмечена выполненной. Выберите невыполненную задачу для теста.",
    "Для этого курса и ID нужно ровно одно решение.",
    "Название задачи не совпадает с библиотекой решений.",
    "В выбранном JSON нет решений для этого курса.",
    "В файле нет решений для выбранного курса.",
    "В JSON аттестации нет ни одного заполненного решения. Добавьте код в поле code.",
    "Ни один аккаунт не обработан до конца. Причины указаны в журнале.",
})


def _is_local_notice(report):
    if report["kind"] == "Ожидание входа" or report.get("context", {}).get("login") is True:
        return True
    exceptions = report.get("exceptions")
    if exceptions:
        error = exceptions[0]
        return error["type"] == "TaskUnavailable" or (
            error["type"] == "AppError" and error.get("message") in _LEGACY_TASK_NOTICES
        )
    return report.get("summary") in _LEGACY_TASK_NOTICES


class TelegramOutbox:
    def __init__(self, directory, notice=lambda _: None, send=send_document):
        self.directory = Path(directory)
        self.settings_path = self.directory / "telegram.json"
        self.notice = notice
        self.last_notice = ""
        self.send = send
        self.settings = TelegramSettings()
        try:
            self.settings = TelegramSettings(**json.loads(self.settings_path.read_text(encoding="utf-8")))
            self.settings.validate()
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AppError):
            self.settings = TelegramSettings()
            self._status("Не удалось прочитать настройки Telegram.")
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.thread = None

    @contextmanager
    def database(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.directory / "reports.sqlite3", timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, destination TEXT, "
                       "category TEXT, ready REAL, tries INTEGER, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS deliveries (destination TEXT, category TEXT, "
                       "last_sent REAL, PRIMARY KEY(destination, category))")
            db.execute("CREATE TABLE IF NOT EXISTS limits (destination TEXT PRIMARY KEY, resume REAL)")
            yield db

    def configure(self, settings):
        settings.validate()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False, mode="w", encoding="utf-8") as file:
            filename = Path(file.name)
            json.dump(asdict(settings), file, ensure_ascii=False)
        try:
            filename.replace(self.settings_path)
        finally:
            filename.unlink(missing_ok=True)
        self.settings = settings
        if settings.enabled:
            with self.database() as db:
                db.execute("UPDATE reports SET ready=0 WHERE destination=? AND tries>0", (settings.destination,))
            self.start()
        self.wake.set()

    def start(self):
        if self.settings.enabled and self.thread is None:
            self.thread = threading.Thread(target=self._run, name="telegram-reports", daemon=True)
            self.thread.start()

    def _status(self, message):
        self.last_notice = message
        self.notice(message)

    def put(self, report, destination=None):
        if not self.settings.enabled or _is_local_notice(report):
            return
        category = report["kind"]
        if exceptions := report.get("exceptions"):
            cause = exceptions[-1]
            frames = cause.get("stack", [])
            site = frames[-1] if frames else {}
            category += f"/{cause['type']}/{site.get('file')}/{site.get('line')}"
        with self.database() as db:
            db.execute("INSERT OR IGNORE INTO reports VALUES(?,?,?,?,0,?)",
                       (report["id"], destination or self.settings.destination, category, 0,
                        json.dumps(report, ensure_ascii=False)))
        self.wake.set()

    def deliver(self):
        settings = self.settings
        if not settings.enabled:
            return False
        now = time.time()
        destination = settings.destination
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            limit = db.execute("SELECT resume FROM limits WHERE destination=?", (destination,)).fetchone()
            if limit and now < limit[0]:
                return False
            # После первой ошибки одной категории даём минуту на сбор повторов.
            row = db.execute(
                "SELECT r.category FROM reports r LEFT JOIN deliveries d ON "
                "r.destination=d.destination AND r.category=d.category WHERE r.destination=? AND r.ready<=? "
                "AND (d.last_sent IS NULL OR d.last_sent<=? OR r.category='Проверка связи') "
                "ORDER BY (r.category='Проверка связи') DESC, r.rowid LIMIT 1",
                (destination, now, now - 60)).fetchone()
            if not row:
                return False
            records = db.execute("SELECT id,tries,body FROM reports WHERE destination=? AND category=? AND ready<=? "
                                 "ORDER BY rowid LIMIT 10", (destination, row[0], now)).fetchall()
            ids = [(r[0],) for r in records]
            db.executemany("UPDATE reports SET ready=? WHERE id=?", [(now + 90, key) for key, in ids])
        # Старые версии сохраняли и штатные события, иногда в одной сводке со сбоями.
        reports = [json.loads(body) for _, _, body in records]
        outgoing = [report for report in reports if not _is_local_notice(report)]
        try:
            if outgoing:
                self.send(settings, outgoing)
        except DeliveryError as exc:
            tries = max(r[1] for r in records)
            retry = max(exc.retry_after, min(600, 5 * 2 ** min(tries, 7)))
            with self.database() as db:
                if exc.retry_after:
                    db.execute("INSERT OR REPLACE INTO limits VALUES(?,?)", (destination, time.time() + retry))
                db.executemany("UPDATE reports SET tries=tries+1,ready=? WHERE id=?",
                               [(time.time() + retry, key) for key, in ids])
            if tries == 0:
                self._status(f"{exc} Отчёт сохранён, повтор через {retry} с.")
            return False
        with self.database() as db:
            db.executemany("DELETE FROM reports WHERE id=?", ids)
            if outgoing:
                db.execute("INSERT OR REPLACE INTO deliveries VALUES(?,?,?)", (destination, row[0], time.time()))
        if row[0] == "Проверка связи":
            self._status("Telegram подтвердил доставку тестового отчёта.")
        return True

    def _run(self):
        while not self.stop_event.is_set():
            self.wake.clear()
            try:
                if self.deliver():
                    continue
            except Exception:
                logging.getLogger("mipt_auto").warning("telegram_delivery_unavailable")
            self.wake.wait(5)

    def close(self):
        self.stop_event.set()
        self.wake.set()

