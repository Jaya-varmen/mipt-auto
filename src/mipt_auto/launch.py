"""Подключаем запись аварий до создания окна и загрузки графических компонентов."""
from .run_diagnostics import Diagnostics
from .telegram_reports import user_directory


def main(argv=None):
    diagnostics = Diagnostics(user_directory(), native=True)
    diagnostics.start()
    try:
        with diagnostics.exception_hooks():
            from .gui import ReportNotices, run_gui
            notices = ReportNotices()
            diagnostics.notice = diagnostics.outbox.notice = notices.message.emit
            return run_gui(diagnostics, notices)
    finally:
        diagnostics.close()


if __name__ == "__main__":
    raise SystemExit(main())

