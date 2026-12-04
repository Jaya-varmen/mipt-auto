from types import SimpleNamespace

import pytest

from mipt_auto.control import RunControl, TimingPolicy
from mipt_auto.models import MandatoryProgress, Result, Solution, SolutionLibrary, Task
from mipt_auto.runner import run_sequence


def module(done):
    ids = [(topic, number) for topic in range(1, 7) for number in range(1, 16)]
    accepted = set(sorted(ids, key=lambda pair: pair[1] > 3)[:done])
    tasks = [Task(f"1.{topic}.{number}", "Задача", "", "completed" if (topic, number) in accepted else "incomplete")
             for topic in range(1, 7) for number in range(1, 16)]
    return [Task("1.1.16", "Дополнительная", "", "incomplete"), *tasks,
            Task("1.6.20", "Дополнительная", "", "completed"), Task("1", "ПА", "", "completed")]


def queue(tasks, outcomes, target=True, refresh=None):
    calls, events = [], []
    def execute(task, *_args, **_kwargs):
        calls.append(task.task_id)
        return next(outcomes)
    portal = SimpleNamespace(config=SimpleNamespace(course_key="course"), open_task=lambda _: None,
                             next_task=lambda _: None, execute_one=execute)
    library = SolutionLibrary([Solution("course", t.task_id, t.title, "print(1)") for t in tasks])
    progress = MandatoryProgress.from_tasks(tasks)
    run_sequence(portal, tasks, library, SimpleNamespace(was_accepted=lambda *_: False),
                 RunControl(), TimingPolicy(), lambda *event: events.append(event), lambda *_: True, True,
                 progress=progress, until_target=target, refresh_progress=refresh)
    return progress.label, calls


@pytest.mark.parametrize("done", [0, 15, 72, 73, 84, 90])
def test_per_account_target_counts_whole_module_before_any_work(done):
    tasks = list(reversed(module(done)))
    label, calls = queue(tasks, iter([Result.ACCEPTED] * 73))
    assert label == f"{max(73, done)}/90"
    assert len(calls) == max(0, 73 - done)
    assert all(t not in calls for t in ["1", "1.1.16", "1.6.20"])


def test_failed_task_and_optional_task_do_not_advance_target():
    assert queue(module(72), iter([Result.REJECTED, Result.ACCEPTED])) == ("73/90", ["1.5.10", "1.5.11"])


def test_uncertain_last_submission_is_reconciled_without_repeat():
    assert queue(module(72), iter([Result.TIMEOUT]),
                 refresh=lambda: MandatoryProgress.from_tasks(module(73))) == ("73/90", ["1.5.10"])
    assert queue(module(72), iter([Result.TIMEOUT, Result.ACCEPTED]),
                 refresh=lambda: MandatoryProgress.from_tasks(module(72))) == ("73/90", ["1.5.10", "1.5.11"])


def test_unresolved_status_keeps_lower_bound_and_skips_account_at_limit():
    tasks = module(72)
    tasks.remove(next(t for t in tasks if t.task_id == "1.6.15"))
    assert queue(tasks, iter([]), refresh=lambda: MandatoryProgress.from_tasks(tasks)) == ("≥72/90", [])


def test_full_queue_still_runs_optional_tasks_and_exceeds_73():
    label, calls = queue(module(89), iter([Result.ACCEPTED]*2), target=False)
    assert label == "90/90" and calls == ["1.1.16", "1.6.15"]


@pytest.mark.parametrize("done", [72, 73, 75])
def test_three_per_lesson_can_require_more_than_73(done):
    tasks = module(0)
    regular = tasks[1:-2]
    for i, task in enumerate(regular):
        regular[i] = Task(task.task_id, task.title, "", "completed" if i < done else "incomplete")
    label, calls = queue(regular, iter([Result.ACCEPTED] * 3))
    assert calls == ["1.6.1", "1.6.2", "1.6.3"]
    assert label == f"{done + 3}/90"


def test_rejection_in_short_lesson_selects_another_mandatory_task():
    tasks = [Task(t.task_id, t.title, t.url, "incomplete" if t.task_id.startswith("1.6.") else "completed")
             for t in module(90)]
    label, calls = queue(tasks, iter([Result.REJECTED] + [Result.ACCEPTED] * 3))
    assert label == "78/90"
    assert calls == ["1.6.1", "1.6.2", "1.6.3", "1.6.4"]


def test_unknown_elsewhere_does_not_block_known_lesson_deficit():
    tasks = [Task(t.task_id, t.title, t.url, "unknown" if t.task_id == "1.1.1" else
                  "incomplete" if t.task_id in {"1.6." + str(i) for i in range(3, 16)} else "completed")
             for t in module(90)]
    label, calls = queue(tasks, iter([Result.ACCEPTED]))
    assert calls == ["1.6.3"]
    assert label == "≥77/90"


def test_unconfirmed_third_task_is_not_repeated_or_counted_as_lesson_minimum():
    tasks = [Task(t.task_id, t.title, t.url, "incomplete" if t.task_id.startswith("1.6.") else "completed")
             for t in module(90)]
    def refresh():
        return MandatoryProgress({"1.6.1", "1.6.2"} | {t.task_id for t in tasks[1:76]}, {"1.6.3"})
    label, calls = queue(tasks, iter([Result.ACCEPTED, Result.ACCEPTED, Result.TIMEOUT, Result.ACCEPTED]), refresh=refresh)
    assert calls == ["1.6.1", "1.6.2", "1.6.3", "1.6.4"]
    assert label == "≥78/90"


def test_worker_reads_each_child_before_applying_target(monkeypatch, tmp_path):
    import json
    from contextlib import nullcontext
    from pathlib import Path
    from mipt_auto import worker

    accounts = [{"id": name, "email": name + "@example.test"} for name in ("first", "second")]
    profiles = {"first": module(80), "second": module(72)}
    config = Path(__file__).parents[1] / "config/edu-observed.json"
    library = tmp_path / "custom.json"
    library.write_text(json.dumps([{"course_key": "python-10-11", "task_id": "1.5.10", "title": "Задача",
                                    "code": "print(1)"}]), encoding="utf-8")
    opened = []
    options = worker.RunOptions(accounts=accounts, mode="execute", config_path=config,
                                solutions_path=library, data_dir=tmp_path, until_target=True)
    job = worker.RunnerWorker(options)
    monkeypatch.setattr(job, "login_account", lambda ctx, page, account, vault: account["id"])
    monkeypatch.setattr(worker, "browser_engine", lambda *a, **k: nullcontext(None))
    monkeypatch.setattr(worker, "account_session", lambda *a: nullcontext((None, None)))

    def portal(child, config, *args, **kwargs):
        return SimpleNamespace(config=config, navigate=lambda _: None,
                               collect_tasks=lambda **kwargs: profiles[child],
                               open_task=lambda t: opened.append((child, t.task_id)),
                               execute_one=lambda *a, **k: Result.ACCEPTED)

    monkeypatch.setattr(worker, "Portal", portal)
    counts, finished = [], []
    job.event.connect(lambda key, value: counts.append(value) if key == "mandatory" else None)
    job.completed.connect(lambda message, ok: finished.append(ok))
    job.run()
    assert finished == [True]
    assert counts == ["80/90", "72/90", "73/90"]
    assert opened == [("second", "1.5.10")]
