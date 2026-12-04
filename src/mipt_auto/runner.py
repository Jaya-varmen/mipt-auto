from dataclasses import dataclass
from playwright.sync_api import Error as PlaywrightError

from .control import Cancelled, RunControl, TimingPolicy
from .errors import AppError, EditorMismatch
from .models import MANDATORY_IDS, MANDATORY_TARGET, MandatoryProgress, Result


@dataclass
class QueueResult:
    accepted: int = 0
    completed: int = 0
    missing: int = 0
    rejected: int = 0
    skipped_errors: int = 0
    stopped: str = ""


def _tasks_until_target(tasks, progress, refresh_progress, notify):
    remaining = {task.task_id: task for task in tasks}
    refreshed = False
    while not progress.target_met:
        # Не отправляем повторно задачу, которая уже могла быть принята.
        possible = progress.accepted | progress.unknown
        # Рядом с порогом сначала уточняем неизвестный статус. Если уточнить
        # его не удалось, минимум урока добираем другими заведомо нерешёнными задачами.
        near_target = len(possible) >= MANDATORY_TARGET
        lesson_basis = possible if near_target and refresh_progress and not refreshed else progress.accepted
        short_lessons = progress.short_lessons(lesson_basis)
        pending = [task for key, task in remaining.items() if key not in possible]
        task = next((t for t in pending if t.task_id.rsplit(".", 1)[0] in short_lessons), None)
        if task is None and pending and not near_target:
            task = pending[0]
        if task is not None:
            del remaining[task.task_id]
            refreshed = False
            yield task
            continue
        if refreshed or not progress.unknown or refresh_progress is None:
            return
        fresh = refresh_progress()
        refreshed = True
        accepted = progress.accepted | fresh.accepted
        unknown = fresh.unknown - accepted
        if accepted != progress.accepted or unknown != progress.unknown:
            progress.accepted, progress.unknown = accepted, unknown
            notify("mandatory", progress.label)


def run_sequence(portal, tasks, library, store, control: RunControl,
                 timing: TimingPolicy, notify=lambda *_: None, on_error=None,
                 continue_on_rejected: bool = False, *, progress: MandatoryProgress | None = None,
                 until_target: bool = False, refresh_progress=None) -> QueueResult:
    """Обычная очередь идёт по курсу, целевая сначала добирает минимум в каждом уроке."""
    result = QueueResult()
    if until_target:
        if progress is None:
            raise ValueError("Для цели нужен актуальный прогресс аккаунта")
        mandatory = [task for task in tasks if task.task_id in MANDATORY_IDS]
        total = len(mandatory)
        result.completed = sum(task.task_id in progress.accepted for task in mandatory)
        tasks = _tasks_until_target(mandatory, progress, refresh_progress, notify)
    else:
        total = len(tasks)
    previous_accepted = False
    for index, task in enumerate(tasks):
        control.check()
        notify("task", {"index": index + 1, "total": total, "id": task.task_id, "title": task.title})
        if not until_target and (task.status == "completed" or store.was_accepted(portal.config.course_key, task.task_id)):
            result.completed += 1
            notify("task_state", "Уже выполнена — пропуск")
            previous_accepted = False
            continue
        try:
            solution = library.find(portal.config.course_key, task)
            if solution is None:
                result.missing += 1
                notify("task_state", "Нет решения в базе — пропуск")
                previous_accepted = False
                continue
            notify("solution_code", solution.code)
            notify("task_state", "Открываю задачу")
            if previous_accepted:
                portal.next_task(task)
            else:
                portal.open_task(task)
            control.check()
            state = portal.execute_one(task, solution, store, lambda *_: True, timing=timing, control=control)
        except Cancelled:
            raise
        except EditorMismatch as exc:
            notify("incident", {"kind": "Сбой ввода", "summary": "После попыток восстановления код не подтверждён. Задача пропущена без отправки.", "error": exc})
            result.skipped_errors += 1
            notify("task_state", "Код не совпал · задача пропущена без отправки")
            notify("log", f"{task.task_id}: {exc} Перехожу к следующей задаче.")
            previous_accepted = False
            continue
        except (AppError, PlaywrightError) as exc:
            if on_error is None:
                raise
            notify("task_state", "Ошибка выполнения задачи")
            if not on_error(task, exc):
                result.stopped = "error"
                return result
            result.skipped_errors += 1
            notify("task_state", "Пропущена после ошибки")
            previous_accepted = False
            continue
        notify("task_state", state.value)
        if state == Result.REJECTED:
            notify("incident", {"kind": "Решение отклонено", "summary": "Проверка сайта отклонила отправленный код."})
        if state == Result.REJECTED and continue_on_rejected:
            result.rejected += 1
            notify("log", f"{task.task_id}: решение не прошло проверку; перехожу к следующей задаче.")
            previous_accepted = False
            continue
        if state in {Result.TIMEOUT, Result.UNKNOWN} and progress is not None and task.task_id in MANDATORY_IDS:
            progress.unknown.add(task.task_id)
            notify("mandatory", progress.label)
        if state in {Result.TIMEOUT, Result.UNKNOWN} and on_error is not None:
            if not on_error(task, state):
                result.stopped = state.value
                return result
            result.skipped_errors += 1
            notify("task_state", "Пропущена после проверки")
            previous_accepted = False
            continue
        if state != Result.ACCEPTED:
            result.stopped = state.value
            return result
        result.accepted += 1
        if progress is not None and task.task_id in MANDATORY_IDS:
            progress.accepted.add(task.task_id)
            progress.unknown.discard(task.task_id)
            notify("mandatory", progress.label)
        previous_accepted = True
    return result
