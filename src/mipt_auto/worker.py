from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
import re
import threading
import time

from PySide6.QtCore import QThread, Signal
from playwright.sync_api import Error as PlaywrightError

from .accounts import CredentialVault
from .attestation import AttestationCollector, ConditionBank
from .attestation_runner import run_attestation
from .attestation_solutions import AttestationSolutions, UnknownAttestationBank, unknown_path
from .browser import account_session, browser_engine
from .config import load_config
from .control import Cancelled, RunControl, TimingPolicy
from .demo import demo_config, demo_server
from .diagnostics import capture_editor_structure
from .errors import AppError
from .login import authenticated_page, prepare_login, wait_for_automatic_login
from .models import Result, Solution, SolutionLibrary
from .module_conditions import ModuleConditionBank, ModuleConditionCollector
from .portal import Portal
from .runner import run_sequence
from .storage import Store


def select_single_task(tasks, task_id, library, course_key):
    matches = [task for task in tasks if task.task_id == task_id]
    if len(matches) != 1:
        raise AppError("Выбранная задача не найдена в модуле.")
    task = matches[0]
    if task.status == "completed":
        raise AppError("Эта задача уже отмечена выполненной. Выберите невыполненную задачу для теста.")
    if library.find(course_key, task) is None:
        raise AppError("В базе нет решения для выбранных курса, ID и названия задачи.")
    return [task]


@dataclass
class RunOptions:
    accounts: list[dict]
    mode: str = "demo"
    task_id: str = ""
    config_path: Path = Path("config.local.json")
    accounts_path: Path = Path("accounts.csv")
    solutions_path: Path = Path("solutions.local.json")
    data_dir: Path = Path("data")
    timing: TimingPolicy = field(default_factory=TimingPolicy)
    fast_demo: bool = False
    headless: bool = False


class RunnerWorker(QThread):
    event = Signal(str, object)
    needs_user = Signal(str, bool)
    needs_login_retry = Signal(str)
    needs_recovery = Signal(str)
    completed = Signal(str, bool)

    def __init__(self, options: RunOptions, parent=None):
        super().__init__(parent)
        self.options = options
        self.control = RunControl(self.event.emit)
        self.resume_event = threading.Event()
        self.last_phase = "запуск"

    def report_event(self, kind, value):
        if kind == "phase":
            self.last_phase = value
        self.event.emit(kind, value)

    def stop(self):
        self.control.stop()
        self.resume_event.set()

    def resume(self):
        self.resume_event.set()

    def ask_user(self, message, page, *, inspection=False, login_retry=False):
        self.control.check()
        self.resume_event.clear()
        if login_retry:
            self.needs_login_retry.emit(message)
        else:
            self.needs_user.emit(message, inspection)
        while not self.resume_event.is_set():
            self.control.check()
            if login_retry:
                # OAuth может закрыть исходную вкладку, пока ждём кнопку в GUI.
                time.sleep(0.1)
            else:
                page.wait_for_timeout(100)
        self.control.check()
        self.event.emit("resumed", None)

    def ask_recovery(self, task, problem, page) -> bool:
        """Оставляем браузер и аккаунт открытыми до явного решения оператора."""
        if page.is_closed():
            return False
        if isinstance(problem, Result):
            reason = ("Результат не появился за время ожидания" if problem == Result.TIMEOUT
                      else "Результат проверки неоднозначен")
        else:
            reason = str(problem) if isinstance(problem, AppError) else "Ошибка браузера"
        self.resume_event.clear()
        self.needs_recovery.emit(
            f"{task.task_id}: {reason}\nПроверьте задачу в открытом браузере. "
            "Кнопка «Продолжить после ошибки» пропустит её и откроет следующую "
            "без повторной авторизации и отправки."
        )
        while not self.resume_event.is_set():
            self.control.check()
            if page.is_closed():
                return False
            try:
                page.wait_for_timeout(100)
            except PlaywrightError:
                return False
        self.control.check()
        self.event.emit("resumed", None)
        return True

    def login_account(self, context, page, account, vault):
        """После кнопки продолжения повторяем автоматические шаги в том же контексте."""
        while True:
            self.control.check()
            ready = authenticated_page(context)
            if ready is not None:
                self.event.emit("log", "Вход на edu.mipt.ru подтверждён.")
                return ready
            message = prepare_login(context, page, account, vault, self.control)
            ready = wait_for_automatic_login(
                context, page, self.control,
                timeout_seconds=20 if account.get("has_password") else 2,
            )
            if ready is not None:
                self.event.emit("log", "Вход на edu.mipt.ru подтверждён.")
                return ready
            self.ask_user(
                f"{account['email']}\n{message}\n"
                "После нужного ручного шага нажмите «Продолжить вход»: "
                "программа проверит страницу и продолжит сама.",
                page, login_retry=True,
            )

    def run(self):
        opts = self.options
        try:
            opts.timing.validate()
            if not opts.accounts:
                raise AppError("Выберите хотя бы один аккаунт.")
            if opts.mode not in {"demo", "read", "execute", "single", "attestation_collect", "module_collect", "attestation_run"}:
                raise AppError("Неизвестный режим запуска.")
            if opts.mode == "single" and (len(opts.accounts) != 1 or not opts.task_id):
                raise AppError("Для теста укажите один аккаунт и ID задачи.")
            if opts.mode == "attestation_collect" and opts.task_id and opts.task_id not in {
                    str(number) for number in range(1, 9)}:
                raise AppError("Номер задачи аттестации должен быть от 1 до 8.")
            if opts.mode == "module_collect" and opts.task_id and not re.fullmatch(r"\d+(?:\.\d+){2,}", opts.task_id):
                raise AppError("ID задачи модуля должен выглядеть как 1.1.5.")
            with demo_server() if opts.mode == "demo" else nullcontext(None) as demo_url:
                config = demo_config(demo_url, "chrome") if demo_url else load_config(opts.config_path)
                if opts.mode in {"execute", "single", "attestation_run"} and not config.execution:
                    raise AppError("Профиль отправки ещё не проверен. Навигация доступна в режиме просмотра.")
                if demo_url:
                    library = SolutionLibrary([
                        Solution("demo", "1.1.1", "Приветствие стенда", "print('Привет, стенд!')\n"),
                        Solution("demo", "1.1.3", "Эхо тестирующей системы", "text = input()\nprint(text)\n"),
                    ])
                else:
                    library = SolutionLibrary.from_file(opts.solutions_path) if opts.mode in {"execute", "single"} else None
                timing = (TimingPolicy(0, 0, post_input_min_seconds=0, post_input_max_seconds=0)
                          if demo_url and opts.fast_demo else opts.timing)
                condition_bank = (ConditionBank.for_course(opts.data_dir, config.course_key)
                                  if opts.mode == "attestation_collect" else
                                  ModuleConditionBank.for_course(opts.data_dir, config.course_key)
                                  if opts.mode == "module_collect" else None)
                attestation_library = None
                unknown_bank = None
                if opts.mode == "attestation_run":
                    known_conditions = ConditionBank.for_course(opts.data_dir, config.course_key)
                    attestation_library = AttestationSolutions.ensure_template(
                        opts.data_dir, config.course_key, known_conditions)
                    unknown_bank = UnknownAttestationBank(
                        unknown_path(opts.data_dir, config.course_key), config.course_key)
                with browser_engine(config, headless=opts.headless) as browser:
                    total_accepted = 0
                    total_completed = 0
                    total_missing = 0
                    total_rejected = 0
                    total_skipped_errors = 0
                    total_conditions = 0
                    total_existing_conditions = 0
                    total_condition_errors = 0
                    attestation_reports = []
                    for index, account in enumerate(opts.accounts):
                        self.control.check()
                        self.event.emit("account", {"index": index + 1, "total": len(opts.accounts), "email": account["email"]})
                        with account_session(browser, config) as (context, page):
                            if not demo_url:
                                page = self.login_account(
                                    context, page, account, CredentialVault(opts.accounts_path)
                                )
                            portal = Portal(
                                page, config, self.report_event, self.control,
                                transition_pause_range=(0.0, 2.0)
                                if opts.mode in {"attestation_collect", "module_collect"} else None,
                            )
                            if opts.mode == "attestation_run":
                                collector = AttestationCollector(
                                    portal, opts.data_dir / "attestation-diagnostic.json")
                                tasks = collector.collect_tasks()
                                self.event.emit("tasks", [{"id": t.task_id, "title": t.title,
                                                           "status": t.status} for t in tasks])
                                with Store(opts.data_dir, account_id=account["id"]) as store:
                                    result = run_attestation(
                                        portal, collector, tasks, attestation_library, unknown_bank,
                                        store, self.control, timing, self.report_event,
                                        on_error=lambda task, problem: self.ask_recovery(task, problem, page),
                                    )
                                attestation_reports.append(
                                    f"{account['email']}: {result.points}/30 подтверждённых баллов; "
                                    f"новых принятых: {result.accepted}; без решения: {result.missing}; "
                                    f"отклонено: {result.rejected}")
                                if result.stopped:
                                    raise AppError("Прохождение ПА остановлено из-за неподтверждённого результата. "
                                                   "Проверьте браузер перед новым запуском.")
                                continue
                            if opts.mode in {"attestation_collect", "module_collect"}:
                                if opts.mode == "attestation_collect":
                                    collector = AttestationCollector(
                                        portal, opts.data_dir / "attestation-diagnostic.json")
                                    tasks = collector.collect_tasks()
                                else:
                                    portal.navigate(lambda text: self.ask_user(
                                        text.replace("Enter", "«Продолжить»"), page))
                                    collector = ModuleConditionCollector(
                                        portal, opts.data_dir / "module-diagnostic.json")
                                    tasks = portal.collect_tasks()
                                if opts.task_id:
                                    tasks = [task for task in tasks if task.task_id == opts.task_id]
                                    if not tasks:
                                        raise AppError("Выбранная задача не найдена в модуле.")
                                self.event.emit("tasks", [{"id": t.task_id, "title": t.title, "status": "Не собрано"}
                                                          for t in tasks])
                                for task_index, task in enumerate(tasks):
                                    self.control.check()
                                    self.event.emit("task", {"index": task_index + 1, "total": len(tasks),
                                                             "id": task.task_id, "title": task.title})
                                    key = int(task.task_id) if opts.mode == "attestation_collect" else task.task_id
                                    already_collected = (condition_bank.has(config.course_key, key)
                                                         if opts.mode == "module_collect" else
                                                         condition_bank.has(config.course_key, account["id"], key))
                                    if already_collected:
                                        total_existing_conditions += 1
                                        self.event.emit("task_state", "Уже собрано — пропуск")
                                        continue
                                    try:
                                        condition = collector.collect_one(task)
                                        record, is_new = condition_bank.add(
                                            config.course_key, account["id"], key, task.title, condition
                                        )
                                    except (AppError, PlaywrightError) as exc:
                                        self.event.emit("task_state", "Ошибка сбора — ожидаю решения оператора")
                                        if not self.ask_recovery(task, exc, page):
                                            raise AppError("Сбор условий остановлен: браузер закрыт.") from None
                                        total_condition_errors += 1
                                        self.event.emit("task_state", "Пропущена после ошибки")
                                        continue
                                    if is_new:
                                        total_conditions += 1
                                        self.event.emit("task_state", "Новый вариант сохранён")
                                    else:
                                        total_existing_conditions += 1
                                        self.event.emit("task_state", "Повтор — условие уже сохранено")
                                    self.event.emit("log", f"{task.title}: проверено; "
                                                    f"{'новый вариант' if is_new else 'вариант уже встречался'}; "
                                                    f"отпечаток {record.fingerprint[:12]}.")
                                if opts.mode == "module_collect" and all(
                                        condition_bank.has(config.course_key, task.task_id) for task in tasks):
                                    self.event.emit("log", "Все найденные задачи курса уже собраны. "
                                                    "Остальные аккаунты не нужны.")
                                    break
                                continue
                            portal.navigate(lambda text: self.ask_user(text.replace("Enter", "«Продолжить»"), page))
                            self.control.check()
                            required_ids = ({task_id for course_key, task_id in library.entries
                                             if course_key == config.course_key}
                                            if opts.mode == "execute" else
                                            {opts.task_id} if opts.mode == "single" else None)
                            tasks = portal.collect_tasks(expected_ids=required_ids)
                            self.event.emit("tasks", [{"id": t.task_id, "title": t.title, "status": t.status} for t in tasks])
                            if opts.mode == "single":
                                tasks = select_single_task(tasks, opts.task_id, library, config.course_key)
                            with Store(opts.data_dir, account_id=account["id"]) as store:
                                store.save_tasks(config.course_key, tasks)
                                if opts.mode == "read":
                                    self.event.emit("log", f"Список прочитан: {len(tasks)} задач.")
                                    continue
                                try:
                                    result = run_sequence(
                                        portal, tasks, library, store, self.control, timing, self.report_event,
                                        on_error=(lambda task, problem: self.ask_recovery(task, problem, page))
                                        if opts.mode in {"execute", "demo"} else None,
                                        continue_on_rejected=opts.mode in {"execute", "demo"},
                                    )
                                except (AppError, PlaywrightError) as exc:
                                    if not page.is_closed():
                                        diagnostic_note = ""
                                        try:
                                            diagnostic_path = (opts.data_dir / "editor-diagnostic.json").resolve()
                                            capture_editor_structure(page, config, diagnostic_path)
                                            diagnostic_note = f"\nДиагностика редактора: {diagnostic_path}"
                                        except (AppError, PlaywrightError, OSError):
                                            pass
                                        try:
                                            self.ask_user(
                                                f"{exc if isinstance(exc, AppError) else 'Ошибка браузера'}\n"
                                                "Попытка остановлена. Проверьте открытый браузер вручную; "
                                                f"затем нажмите «Закрыть браузер».{diagnostic_note}",
                                                page, inspection=True,
                                            )
                                        except PlaywrightError:
                                            pass
                                    raise
                                total_accepted += result.accepted
                                total_completed += result.completed
                                total_missing += result.missing
                                total_rejected += result.rejected
                                total_skipped_errors += result.skipped_errors
                                if result.stopped:
                                    reason = ("Результат проверки не подтверждён за время ожидания"
                                              if result.stopped == "timeout" else f"Результат: {result.stopped}")
                                    if not page.is_closed():
                                        diagnostic_note = ""
                                        try:
                                            diagnostic_path = (opts.data_dir / "editor-diagnostic.json").resolve()
                                            capture_editor_structure(page, config, diagnostic_path, portal.last_submission_trace)
                                            diagnostic_note = f" Диагностика: {diagnostic_path}."
                                        except (AppError, PlaywrightError, OSError):
                                            pass
                                        self.ask_user(
                                            f"{reason}. Очередь остановлена. "
                                            "Проверьте открытый браузер вручную; затем нажмите «Закрыть браузер»."
                                            f"{diagnostic_note}",
                                            page, inspection=True,
                                        )
                                    raise AppError(f"{reason}. Повторной отправки нет.")
                    if opts.mode == "attestation_run":
                        self.completed.emit(
                            "Прохождение ПА завершено. " + " | ".join(attestation_reports) +
                            f". Неизвестные условия: {unknown_bank.path.resolve()}", True)
                    elif opts.mode in {"attestation_collect", "module_collect"}:
                        self.completed.emit(
                            f"Сбор завершён. Новых записей: {total_conditions}; уже собраны: "
                            f"{total_existing_conditions}; пропущены после ошибки: {total_condition_errors}; "
                            f"собрано задач для курса: "
                            f"{condition_bank.task_count(config.course_key) if opts.mode == 'module_collect' else condition_bank.unique_count(config.course_key)}. "
                            f"Файл: {condition_bank.path.resolve()}", True
                        )
                    else:
                        self.completed.emit(
                            f"Готово. Принято: {total_accepted}; уже выполнены: {total_completed}; "
                            f"без решения: {total_missing}; отклонено: {total_rejected}; "
                            f"пропущено после ошибки: {total_skipped_errors}.", True)
        except Cancelled:
            self.completed.emit("Остановлено оператором. Неопределённую отправку проверьте на сайте.", False)
        except AppError as exc:
            self.completed.emit(str(exc), False)
        except PlaywrightError:
            self.completed.emit(f"Ошибка браузера на этапе «{self.last_phase}». Проверьте открытый экран; повторной отправки нет.", False)
        except Exception as exc:
            self.completed.emit(f"Не удалось завершить запуск ({type(exc).__name__}). Проверьте установку и локальные файлы.", False)
