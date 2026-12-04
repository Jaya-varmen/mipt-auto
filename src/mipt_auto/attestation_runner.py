"""Прохождение программных задач ПА до 30 подтверждённых баллов."""
from dataclasses import dataclass

from playwright.sync_api import Error as PlaywrightError

from .attestation_solutions import AttestationSolutions, UnknownAttestationBank
from .control import Cancelled
from .errors import AppError, EditorMismatch
from .models import Result, Solution


@dataclass
class AttestationResult:
    points: int = 0
    accepted: int = 0
    completed: int = 0
    missing: int = 0
    rejected: int = 0
    skipped_errors: int = 0
    stopped: str = ""


def run_attestation(portal, collector, tasks, library: AttestationSolutions,
                    unknown: UnknownAttestationBank, store, control, timing,
                    notify=lambda *_: None, on_error=None) -> AttestationResult:
    result = AttestationResult()
    for index, task in enumerate(tasks):
        control.check()
        if result.points >= 30:
            break
        notify("task", {"index": index + 1, "total": len(tasks),
                        "id": task.task_id, "title": task.title})
        if task.status == "completed" or store.was_accepted(portal.config.course_key, task.task_id):
            result.completed += 1
            result.points += 5
            notify("task_state", "Уже решена · +5 баллов")
            continue
        try:
            notify("task_state", "Читаю условие")
            condition = collector.collect_one(task)
            code = library.find(int(task.task_id), condition)
            if code is None:
                unknown.add(int(task.task_id), condition)
                result.missing += 1
                notify("task_state", "Нет решения · условие сохранено, пропуск")
                continue
            solution = Solution(portal.config.course_key, task.task_id, task.title, code)
            notify("solution_code", solution.code)
            notify("task_state", "Решение найдено · выполняю")
            state = portal.execute_one(task, solution, store, lambda *_: True,
                                       timing=timing, control=control)
        except Cancelled:
            raise
        except EditorMismatch as exc:
            notify("incident", {"kind": "Сбой ввода", "summary": "После попыток восстановления код не подтверждён. Задача пропущена без отправки.", "error": exc})
            result.skipped_errors += 1
            notify("task_state", "Код не совпал · задача пропущена без отправки")
            notify("log", f"ПА {task.task_id}: {exc} Перехожу к следующей задаче.")
            continue
        except (AppError, PlaywrightError) as exc:
            notify("task_state", "Ошибка выполнения задачи")
            if on_error is None or not on_error(task, exc):
                result.stopped = "error"
                return result
            result.skipped_errors += 1
            continue
        if state == Result.ACCEPTED:
            result.accepted += 1
            result.points += 5
            notify("task_state", f"Принята · {result.points}/30 баллов")
        elif state == Result.REJECTED:
            notify("incident", {"kind": "Решение отклонено", "summary": "Проверка аттестации отклонила отправленный код."})
            result.rejected += 1
            notify("task_state", "Решение не принято · следующая задача")
        elif state in {Result.TIMEOUT, Result.UNKNOWN}:
            notify("task_state", "Результат не подтверждён")
            if on_error is None or not on_error(task, state):
                result.stopped = state.value
                return result
            result.skipped_errors += 1
        else:
            result.stopped = state.value
            return result
    return result
