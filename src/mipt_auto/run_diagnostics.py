"""Контекст сбоя и восстановление незакрытого сеанса при следующем запуске."""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import faulthandler
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import logging
from pathlib import Path
import platform
import re
import sys
import threading
import traceback
from uuid import uuid4


from . import __version__
from .errors import AppError, TaskUnavailable
from .telegram_reports import TelegramOutbox


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def clean(value, limit=2000):
    text = re.sub(r"\b\d{5,}:[\w-]{20,}", "[токен]", str(value))
    text = re.sub(r"[\w.+%-]+@[\w.-]+\.[\w-]+", "[email]", text)
    text = re.sub(r"(https?://[^\s?#]+)[?#][^\s]*", r"\1", text)
    text = re.sub(r"(?i)([/\\](?:users|home)[/\\])[^/\\\s]+", r"\1[пользователь]", text)
    text = re.sub(r"(?i)\b(password|passwd|token|authorization|cookie|secret)(\s*[=:]\s*).+",
                  r"\1\2[скрыто]", text)
    return text[:limit]


def exception_details(error, login=False):
    chain = []
    seen = set()
    while error is not None and id(error) not in seen and len(chain) < 6:
        seen.add(id(error))
        frames = [{"file": Path(f.filename).name, "line": f.lineno, "function": f.name}
                  for f in traceback.extract_tb(error.__traceback__)[-35:]]
        entry = {"type": type(error).__name__, "stack": frames}
        # В журналах Playwright во время входа могут встречаться значения полей.
        if not login or isinstance(error, AppError):
            entry["message"] = clean(str(error).split("Call log:")[0].strip())
        chain.append(entry)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return chain


def runtime_info():
    info = {"os": platform.system(), "os_version": platform.release(),
            "os_build": platform.version(), "architecture": platform.machine(), "python": platform.python_version()}
    if sys.platform == "darwin":
        info["macOS"] = platform.mac_ver()[0]
    for package in ("playwright", "PySide6-Essentials"):
        try:
            info[package] = version(package)
        except PackageNotFoundError:
            pass
    return info


def native_trace(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8", errors="replace") as stream:
        raw = stream.read(96_000)
    lines = []
    for line in raw.splitlines():
        if line.startswith(("Fatal Python error:", "Windows fatal exception:", "Current thread ", "Thread ")):
            lines.append(clean(line, 180))
        elif frame := re.match(r'\s*File "([^"]+)", line (\d+) in (.*)', line):
            lines.append(f"{Path(frame[1]).name}:{frame[2]} {clean(frame[3], 100)}")
    return lines


class Diagnostics:
    def __init__(self, directory, notice=lambda _: None, *, native=False):
        self.outbox = TelegramOutbox(directory, notice)
        self.directory = self.outbox.directory
        self.native = native
        self.notice = notice
        self.runtime = runtime_info()
        self.lock = threading.RLock()
        self.context = {}
        self.history = deque(maxlen=32)
        self.session = uuid4().hex
        self.marker = self.directory / f"session-{self.session}.json"
        self.owner = None
        self.fault_file = None
        self.last_storage_error = False

    def _guard(self, action):
        try:
            return action()
        except Exception as exc:
            # Отказ хранилища диагностики не должен останавливать очередь задач.
            logging.getLogger("mipt_auto").warning("diagnostic_failure=%s", type(exc).__name__)
            if not self.last_storage_error:
                self.last_storage_error = True
                self.notice("Не удалось сохранить диагностику на этом компьютере.")

    def start(self):
        if self.outbox.settings.enabled:
            self._guard(self._activate)
            self.outbox.start()

    def _activate(self):
        from PySide6.QtCore import QLockFile
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.owner is None:
            self.owner = QLockFile(str(self.marker.with_suffix(".lock")))
            self.owner.setStaleLockTime(0)
            if not self.owner.tryLock(0):
                self.owner = None
                raise OSError("session lock")
        for marker in self.directory.glob("session-*.json"):
            if marker == self.marker:
                continue
            owner = QLockFile(str(marker.with_suffix(".lock")))
            owner.setStaleLockTime(0)
            if owner.tryLock(0):
                try:
                    saved = json.loads(marker.read_text(encoding="utf-8"))
                    saved["kind"] = "Нештатное завершение"
                    saved["summary"] = "Прошлый сеанс завершился без штатного выхода. Сохранён последний известный этап."
                    saved["detected_at"] = timestamp()
                    saved["native_stack"] = native_trace(marker.with_suffix(".fault"))
                    self.outbox.put(saved, saved["destination"])
                    marker.unlink()
                    marker.with_suffix(".fault").unlink(missing_ok=True)
                except FileNotFoundError:
                    # Другой экземпляр успел завершить восстановление этого сеанса.
                    pass
                except (ValueError, KeyError, TypeError):
                    self.notice("Пропущен повреждённый файл предыдущего сеанса.")
                finally:
                    owner.unlock()
        if self.native and self.fault_file is None:
            self.fault_file = self.marker.with_suffix(".fault").open("ab")
            faulthandler.enable(self.fault_file, all_threads=True)
        self._checkpoint()

    def configure(self, settings):
        with self.lock:
            self.outbox.configure(settings)
            if settings.enabled:
                self.start()
                report = self._report("Проверка связи", "Тест связи с этого компьютера.")
                report.update(context={}, history=[])
                self.outbox.put(report)
            else:
                self._guard(self._end_session)

    def begin_run(self, mode):
        with self.lock:
            self.history.clear()
            self.context.clear()
            self.update(run=uuid4().hex, mode=mode, phase="Начало очереди")

    def end_run(self):
        with self.lock:
            self.context.clear()
            self.update(phase="Очередь завершена, окно приложения открыто")

    def _report(self, kind, summary):
        return {"schema": 1, "id": uuid4().hex, "session": self.session, "time_utc": timestamp(),
                "kind": kind, "summary": clean(summary, 1000), "app_version": __version__,
                "device": self.outbox.settings.device, "runtime": self.runtime, "context": dict(self.context),
                "history": list(self.history)}

    def _checkpoint(self):
        if self.owner is None:
            return
        snapshot = self._report("Сеанс", "")
        snapshot.update(id=self.session, destination=self.outbox.settings.destination)
        tmp = self.marker.with_suffix(".tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.marker)

    def update(self, *, reset=(), **values):
        if not self.outbox.settings.enabled:
            return
        with self.lock:
            for key in reset:
                self.context.pop(key, None)
            self.context.update(values)
            self._guard(self._checkpoint)

    def event(self, kind, value):
        if not self.outbox.settings.enabled:
            return
        with self.lock:
            if kind == "task":
                task = {"id": value["id"], "title": clean(value["title"], 180), "index": value["index"]}
                self.update(reset=("solution", "editor", "page", "attempt"), task=task, phase="Открытие задачи",
                            submission={"click_attempted": False, "click_event_seen": None})
            elif kind in {"phase", "task_state", "delay", "post_delay", "navigation", "mandatory"}:
                self.history.append({"at": timestamp(), "event": kind, "value": clean(value, 700)})
                if kind in {"phase", "task_state"}:
                    self.context["phase"] = clean(value, 700)
                self._guard(self._checkpoint)
            elif kind == "solution_code":
                source = clean(value, 120_000)
                self.update(solution={"code": source, "characters": len(value), "lines": len(value.splitlines()),
                                      "sha256": hashlib.sha256(value.encode()).hexdigest(),
                                      "redacted_or_truncated": source != value})
            elif kind == "login_error":
                self.update(login_failure={"stage": value["stage"], "exceptions": exception_details(value["error"], login=True)})
            elif kind in {"editor", "submission", "attempt"}:
                self.update(**{kind: value})
            elif kind == "incident":
                self.incident(**value)

    def incident(self, kind, summary, error=None):
        if not self.outbox.settings.enabled:
            return
        with self.lock:
            if self.context.get("login") or isinstance(error, TaskUnavailable):
                return
            report = self._report(kind, summary)
            if error is not None:
                report["exceptions"] = exception_details(error, self.context.get("login", False))
            self._guard(lambda: self.outbox.put(report))

    def _end_session(self):
        if self.owner is None:
            return
        if self.fault_file is not None:
            faulthandler.disable()
            self.fault_file.close()
            self.fault_file = None
        self.marker.unlink(missing_ok=True)
        self.marker.with_suffix(".fault").unlink(missing_ok=True)
        if self.owner is not None:
            self.owner.unlock()
            self.owner = None

    def close(self):
        with self.lock:
            self._guard(self._end_session)
            self.outbox.close()

    @contextmanager
    def exception_hooks(self):
        previous, thread_previous = sys.excepthook, threading.excepthook

        def hook(exc_type, error, tb):
            self.incident("Необработанное исключение", "Исключение в интерфейсе приложения.", error)
            previous(exc_type, error, tb)

        def thread_hook(args):
            self.incident("Исключение в потоке", "Фоновый поток аварийно завершился.", args.exc_value)
            thread_previous(args)

        sys.excepthook, threading.excepthook = hook, thread_hook
        try:
            yield
        except Exception as exc:
            self.incident("Сбой приложения", "Исключение при запуске или работе приложения.", exc)
            raise
        finally:
            sys.excepthook, threading.excepthook = previous, thread_previous

