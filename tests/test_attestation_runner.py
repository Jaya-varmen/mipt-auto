from pathlib import Path

from mipt_auto.attestation import ConditionBank
from mipt_auto.attestation_runner import run_attestation
from mipt_auto.attestation_solutions import (AttestationSolutions, UnknownAttestationBank,
                                             unknown_path)
from mipt_auto.models import Result, Task


def test_bundled_attestation_solutions_are_valid_and_complete(tmp_path):
    bank = ConditionBank.for_course(tmp_path, "python-8-9")
    library = AttestationSolutions.ensure_template(tmp_path, "python-8-9", bank)
    assert len(library.entries) == 70
    assert library.ready_count() == 70
    for entry in library.entries.values():
        compile(entry["code"], "attestation-solution", "exec")


def test_attestation_stops_at_30_points_and_saves_unknown_once(tmp_path):
    class Control:
        def check(self):
            pass

    class Portal:
        config = type("Config", (), {"course_key": "python-8-9"})()
        submitted = []

        def execute_one(self, task, solution, store, confirm, **kwargs):
            self.submitted.append(task.task_id)
            return Result.ACCEPTED

    class Collector:
        def collect_one(self, task):
            return f"Условие {task.task_id}"

    class Library:
        def find(self, number, condition):
            return None if number == 2 else "print(1)"

    class Store:
        def was_accepted(self, course_key, task_id):
            return False

    tasks = [Task(str(i), f"Задача промежуточной аттестации {i}", f"https://example.test/{i}",
                  "completed" if i == 1 else "unknown") for i in range(1, 9)]
    unknown = UnknownAttestationBank(unknown_path(tmp_path, "python-8-9"), "python-8-9")
    portal = Portal()
    result = run_attestation(portal, Collector(), tasks, Library(), unknown,
                             Store(), Control(), None)
    assert result.points == 30
    assert result.completed == 1
    assert result.accepted == 5
    assert result.missing == 1
    assert portal.submitted == ["3", "4", "5", "6", "7"]
    assert len(unknown.records) == 1
    assert unknown.add(2, "Условие 2") is False


def test_unknown_attestation_variants_are_separate_by_course(tmp_path):
    younger = UnknownAttestationBank(unknown_path(tmp_path, "python-8-9"), "python-8-9")
    older = UnknownAttestationBank(unknown_path(tmp_path, "python-10-11"), "python-10-11")
    assert younger.add(1, "Одинаковое условие")
    assert older.add(1, "Одинаковое условие")
    assert younger.path != older.path
    assert len(younger.records) == len(older.records) == 1
