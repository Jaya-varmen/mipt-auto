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


def run_sequence(portal, tasks, library, store, control: RunControl,
                 timing: TimingPolicy, notify=lambda *_: None, on_error=None,
                 continue_on_rejected: bool = False, *, progress: MandatoryProgress | None = None,
                 until_target: bool = False, refresh_progress=None) -> QueueResult:
    """Порядок соответствует курсу. Повторных отправок после неопределённого итога нет."""
    result = QueueResult()
    if until_target:
        if progress is None:
            raise ValueError("Для цели нужен актуальный прогресс аккаунта")
        tasks = [task for task in tasks if task.task_id in MANDATORY_IDS]
    previous_accepted = False
    for index, task in enumerate(tasks):
        control.check()
        if until_target:
            if len(progress.accepted) >= MANDATORY_TARGET:
                break
            if len(progress.accepted) + len(progress.unknown) >= MANDATORY_TARGET:
                if refresh_progress is not None:
                    fresh = refresh_progress()
                    progress.accepted.update(fresh.accepted)
                    progress.unknown = fresh.unknown - progress.accepted
                    notify("mandatory", progress.label)
                    previous_accepted = False
                if len(progress.accepted) + len(progress.unknown) >= MANDATORY_TARGET:
                    break
        notify("task", {"index": index + 1, "total": len(tasks), "id": task.task_id, "title": task.title})
        if until_target and task.task_id in progress.unknown:
            notify("task_state", "Статус задачи не подтверждён — пропуск")
            previous_accepted = False
            continue
        completed = (task.task_id in progress.accepted if until_target else
                     task.status == "completed" or store.was_accepted(portal.config.course_key, task.task_id))
        if completed:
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
