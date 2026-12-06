"""Удаление файлов снятой с поддержки отправки отчётов в установках 0.3.x."""
import logging
import os
from pathlib import Path
import re
import sys

from PySide6.QtCore import QLockFile


def remove_old_reports(profile=None, package=None):
    if profile is None:
        if os.name == "nt":
            profile = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "MIPT Auto"
        elif sys.platform == "darwin":
            profile = Path.home() / "Library/Application Support/MIPT Auto"
        else:
            profile = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "mipt-auto"
    package = package or Path(__file__).parent
    try:
        # Установщик 0.3.x заменяет файлы архива, но не удаляет устаревшие модули.
        for stem in ("telegram_reports", "run_diagnostics"):
            (package / f"{stem}.py").unlink(missing_ok=True)
            for cache in (package / "__pycache__").glob(f"{stem}.*.pyc"):
                cache.unlink(missing_ok=True)
        if not profile.is_dir() or profile.is_symlink():
            return
        files = list(profile.iterdir())
        session = re.compile(r"session-[0-9a-f]{32}\.(?:lock|json|fault|tmp)")
        for path in files:
            if session.fullmatch(path.name) and path.suffix == ".lock":
                guard = QLockFile(str(path))
                guard.setStaleLockTime(0)
                if not guard.tryLock(0):
                    return  # Старый экземпляр ещё работает. Повторим при следующем запуске.
                guard.unlock()
        owned = {"telegram.json", "reports.sqlite3", "reports.sqlite3-wal",
                 "reports.sqlite3-shm", "reports.sqlite3-journal"}
        for path in files:
            if path.name in owned or session.fullmatch(path.name):
                path.unlink(missing_ok=True)
        if not any(profile.iterdir()):
            profile.rmdir()
    except OSError as exc:
        logging.getLogger("mipt_auto").warning("Очистка файлов старой версии отложена (%s).", type(exc).__name__)
