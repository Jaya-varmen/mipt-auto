from contextlib import contextmanager, nullcontext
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
from .errors import AppError, TaskUnavailable
from .login import authenticated_page, prepare_login, wait_for_automatic_login
from .models import LESSON_MINIMUM, MANDATORY_IDS, MandatoryProgress, Result, Solution, SolutionLibrary
from .module_conditions import ModuleConditionBank, ModuleConditionCollector
from .portal import Portal
from .runner import run_sequence
from .storage import Store


def select_single_task(tasks, task_id, library, course_key):
    matches = [task for task in tasks if task.task_id == task_id]
    if len(matches) != 1:
        raise TaskUnavailable("Выбранная задача не найдена в модуле.")
    task = matches[0]
    if task.status == "completed":
        raise TaskUnavailable("Эта задача уже отмечена выполненной. Выберите невыполненную задачу для теста.")
    if library.find(course_key, task) is None:
        raise TaskUnavailable("В базе нет решения для выбранных курса, ID и названия задачи.")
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
    until_target: bool = False


class RunnerWorker(QThread):
    event = Signal(str, object)
    needs_user = Signal(str, bool)
    needs_login_retry = Signal(str)
    completed = Signal(str, bool)

    def __init__(self, options: RunOptions, parent=None, diagnostics=None):
        super().__init__(parent)
        self.options = options
        self.diagnostics = diagnostics
        self.report_page = None
        self.report_task_url = None
        self.task_urls = {}
        self.control = RunControl(self.report_event)
        self.resume_event = threading.Event()
        self.last_phase = "запуск"

    def report_event(self, kind, value):
        if kind == "task":
            self.report_task_url = self.task_urls.get(value["id"])
        if self.diagnostics:
            if kind == "incident":
                self.report_incident(**value)
            else:
                self.diagnostics.event(kind, value)
        if kind in {"solution_code", "editor", "submission", "incident", "attempt", "login_error"}:
            return
        if kind == "phase":
            self.last_phase = value
        self.event.emit(kind, value)

    def report_incident(self, kind, summary, error=None):
        diagnostics = self.diagnostics
        if not diagnostics or not diagnostics.outbox.settings.enabled:
            return
        # Привязываем вывод проверки к текущей странице задачи, а не к предыдущей.
        detail = {}
        page = self.report_page
        if page is not None:
            try:
                detail["page_closed"] = page.is_closed()
                if not detail["page_closed"] and self.report_task_url and page.url == self.report_task_url:
                    detail["editor_count"] = page.locator(".monaco-editor").count()
                    panels = page.locator("[role=tabpanel][id$='-content-output']:visible")
                    if panels.count() == 1:
                        from .run_diagnostics import clean
                        detail["output"] = clean(panels.first.inner_text(timeout=750), 4000)
            except Exception:
                detail["inspection"] = "Страница недоступна для диагностики"
        diagnostics.update(page=detail)
        diagnostics.incident(kind, summary, error)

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

    def skip_failed_task(self, task, problem, page):
        self.control.check()
        if isinstance(problem, Result):
            self.report_incident("Итог не подтверждён", f"После отправки получен статус {problem.value}. Повтора отправки нет.")
        else:
            self.report_incident("Ошибка выполнения задачи", "Сбой при обработке задачи.", problem)
        if page.is_closed():
            return False
        if isinstance(problem, Result):
            reason = "Результат отправки не подтверждён. Повторной отправки не будет."
        else:
            reason = str(problem) if isinstance(problem, AppError) else "Ошибка браузера."
        self.report_event("log", f"{task.task_id}: {reason} Задача пропущена.")
        return True

    @contextmanager
    def account_errors(self, browser, failures, account):
        try:
            yield
        except Cancelled:
            raise
        except (AppError, PlaywrightError) as exc:
            self.control.check()
            if not browser.is_connected():
                raise AppError("Браузер закрылся. Выполнение остановлено.") from exc
            reason = str(exc) if isinstance(exc, AppError) else "Ошибка вкладки браузера."
            self.report_incident("Сбой аккаунта", "Обработка аккаунта прервана.", exc)
            failures.append(account["email"])
            self.report_event("log", f"{account['email']}: {reason} Обработка аккаунта завершена.")

    def course_unavailable(self, _message):
        raise AppError("Не удалось автоматически открыть модуль выбранного курса.")

    def refresh_mandatory_progress(self, portal):
        self.report_event("phase", "Уточняю число выполненных задач перед достижением цели")
        portal.navigate(self.course_unavailable)
        return MandatoryProgress.from_tasks(portal.collect_tasks(progress_ids=MANDATORY_IDS))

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
            if self.diagnostics:
                self.diagnostics.begin_run(opts.mode)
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
                if self.diagnostics:
                    self.diagnostics.update(course=config.course_key, editor_kind=config.execution.get("editor_kind"),
                                            input_delay_seconds=[opts.timing.min_seconds, opts.timing.max_seconds],
                                            target_73=opts.until_target)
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
                    if self.diagnostics:
                        self.diagnostics.update(browser_version=getattr(browser, "version", None))
                    total_accepted = 0
                    total_completed = 0
                    total_missing = 0
                    total_rejected = 0
                    total_skipped_errors = 0
                    total_conditions = 0
                    total_existing_conditions = 0
                    total_condition_errors = 0
                    attestation_reports = []
                    account_failures = []
                    for index, account in enumerate(opts.accounts):
                        self.control.check()
                        self.task_urls = {}
                        self.report_page = self.report_task_url = None
                        if self.diagnostics:
                            self.diagnostics.update(reset=("task", "solution", "editor", "submission", "page", "attempt", "login_failure"),
                                                    account_index=index + 1, account_count=len(opts.accounts),
                                                    login=not demo_url, phase="Открытие курса" if demo_url else "Вход в аккаунт")
                        self.event.emit("account", {"index": index + 1, "total": len(opts.accounts), "email": account["email"], "id": account["id"]})
                        with self.account_errors(browser, account_failures, account), account_session(browser, config) as (context, page):
                            if not demo_url:
                                page = self.login_account(
                                    context, page, account, CredentialVault(opts.accounts_path)
                                )
                            self.report_page = page
                            if self.diagnostics:
                                self.diagnostics.update(reset=("login_failure",), login=False, phase="Открытие курса")
                            portal = Portal(
                                page, config, self.report_event, self.control,
                                transition_pause_range=(0.0, 2.0)
                                if opts.mode in {"attestation_collect", "module_collect"} else None,
                            )
                            until_target = opts.until_target and opts.mode == "execute"
                            required_ids = None
                            if opts.mode == "single":
                                required_ids = {opts.task_id}
                            elif opts.mode == "execute" and not until_target:
                                required_ids = {key for course, key in library.entries if course == config.course_key}
                            module_tasks = []
                            progress = None
                            try:
                                portal.navigate(self.course_unavailable)
                                module_tasks = portal.collect_tasks(expected_ids=required_ids,
                                                                    progress_ids=MANDATORY_IDS if not demo_url else set())
                            except Cancelled:
                                raise
                            except (AppError, PlaywrightError) as exc:
                                if opts.mode not in {"attestation_collect", "attestation_run"}:
                                    raise
                                self.report_incident("Сбой чтения модуля", "Переход к аттестации без счётчика модуля.", exc)
                                self.report_event("log", "Не удалось прочитать прогресс модуля перед аттестацией.")
                            self.task_urls = {t.task_id: t.url for t in module_tasks}
                            if not demo_url and module_tasks:
                                progress = MandatoryProgress.from_tasks(module_tasks)
                                self.report_event("mandatory", progress.label)
                            if opts.mode == "attestation_run":
                                collector = AttestationCollector(
                                    portal, opts.data_dir / "attestation-diagnostic.json")
                                tasks = collector.collect_tasks()
                                self.task_urls = {t.task_id: t.url for t in tasks}
                                self.event.emit("tasks", [{"id": t.task_id, "title": t.title,
                                                           "status": t.status} for t in tasks])
                                with Store(opts.data_dir, account_id=account["id"]) as store:
                                    result = run_attestation(
                                        portal, collector, tasks, attestation_library, unknown_bank,
                                        store, self.control, timing, self.report_event,
                                        on_error=lambda task, problem: self.skip_failed_task(task, problem, page),
                                    )
                                attestation_reports.append(
                                    f"{account['email']}: {result.points}/30 подтверждённых баллов; "
                                    f"новых принятых: {result.accepted}; без решения: {result.missing}; "
                                    f"отклонено: {result.rejected}; пропущено после ошибки: {result.skipped_errors}")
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
                                    collector = ModuleConditionCollector(
                                        portal, opts.data_dir / "module-diagnostic.json")
                                    tasks = module_tasks
                                if opts.task_id:
                                    tasks = [task for task in tasks if task.task_id == opts.task_id]
                                    if not tasks:
                                        raise TaskUnavailable("Выбранная задача не найдена в модуле.")
                                self.event.emit("tasks", [{"id": t.task_id, "title": t.title, "status": "Не собрано"}
                                                          for t in tasks])
                                self.task_urls = {t.task_id: t.url for t in tasks}
                                for task_index, task in enumerate(tasks):
                                    self.control.check()
                                    self.report_event("task", {"index": task_index + 1, "total": len(tasks),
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
                                    except Cancelled:
                                        raise
                                    except (AppError, PlaywrightError) as exc:
                                        if not self.skip_failed_task(task, exc, page):
                                            raise AppError("Вкладка сбора условий закрыта.") from exc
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
                            tasks = module_tasks
                            self.event.emit("tasks", [{"id": t.task_id, "title": t.title, "status": t.status} for t in tasks])
                            if opts.mode == "single":
                                tasks = select_single_task(tasks, opts.task_id, library, config.course_key)
                            with Store(opts.data_dir, account_id=account["id"]) as store:
                                store.save_tasks(config.course_key, tasks)
                                if opts.mode == "read":
                                    self.event.emit("log", f"Список прочитан: {len(tasks)} задач.")
                                    continue
                                result = run_sequence(
                                    portal, tasks, library, store, self.control, timing, self.report_event,
                                    on_error=lambda task, problem: self.skip_failed_task(task, problem, page),
                                    continue_on_rejected=True, progress=progress, until_target=until_target,
                                    refresh_progress=lambda: self.refresh_mandatory_progress(portal),
                                )
                                if until_target:
                                    if progress.target_met:
                                        outcome = "Цель достигнута."
                                    elif progress.unknown:
                                        outcome = f"Цель не подтверждена. Задач с неясным статусом: {len(progress.unknown)}."
                                    else:
                                        outcome = "Цель не достигнута. Доступные решения закончились."
                                    short = progress.short_lessons(progress.accepted)
                                    if short:
                                        details = ", ".join(f"{lesson} ({count}/{LESSON_MINIMUM})"
                                                            for lesson, count in short.items())
                                        outcome += f" Ниже минимума в уроках: {details}."
                                    self.report_event("log", f"{account['email']} · {progress.label}. {outcome}")
                                total_accepted += result.accepted
                                total_completed += result.completed
                                total_missing += result.missing
                                total_rejected += result.rejected
                                total_skipped_errors += result.skipped_errors
                                if result.stopped:
                                    raise AppError("Обработка задач аккаунта прервана.")
                    if len(account_failures) == len(opts.accounts):
                        self.completed.emit("Ни один аккаунт не обработан до конца. Причины указаны в журнале.", False)
                        return
                    account_note = f" Прервано аккаунтов: {len(account_failures)}." if account_failures else ""
                    if opts.mode == "attestation_run":
                        self.completed.emit(
                            "Прохождение ПА завершено. " + " | ".join(attestation_reports) +
                            f". Неизвестные условия: {unknown_bank.path.resolve()}.{account_note}", True)
                    elif opts.mode in {"attestation_collect", "module_collect"}:
                        self.completed.emit(
                            f"Сбор завершён. Новых записей: {total_conditions}; уже собраны: "
                            f"{total_existing_conditions}; пропущены после ошибки: {total_condition_errors}; "
                            f"собрано задач для курса: "
                            f"{condition_bank.task_count(config.course_key) if opts.mode == 'module_collect' else condition_bank.unique_count(config.course_key)}. "
                            f"Файл: {condition_bank.path.resolve()}.{account_note}", True
                        )
                    else:
                        self.completed.emit(
                            f"Готово. Принято: {total_accepted}; уже выполнены: {total_completed}; "
                            f"без решения: {total_missing}; отклонено: {total_rejected}; "
                            f"пропущено после ошибки: {total_skipped_errors}.{account_note}", True)
        except Cancelled:
            self.completed.emit("Остановлено оператором. Неопределённую отправку проверьте на сайте.", False)
        except AppError as exc:
            self.report_incident("Запуск остановлен", "Программа прервала запуск.", exc)
            self.completed.emit(str(exc), False)
        except PlaywrightError as exc:
            self.report_incident("Сбой браузера", "Управляемый браузер остановился.", exc)
            self.completed.emit(f"Ошибка браузера на этапе «{self.last_phase}». Проверьте открытый экран; повторной отправки нет.", False)
        except Exception as exc:
            self.report_incident("Исключение в очереди", "Необработанная ошибка рабочего потока.", exc)
            self.completed.emit(f"Не удалось завершить запуск ({type(exc).__name__}). Проверьте установку и локальные файлы.", False)
        finally:
            self.report_page = None
            if self.diagnostics:
                self.diagnostics.end_run()
