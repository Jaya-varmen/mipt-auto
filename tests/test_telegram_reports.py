import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from mipt_auto import telegram_reports as telegram
from mipt_auto.control import RunControl, TimingPolicy
from mipt_auto.errors import AppError, EditorMismatch, TaskUnavailable
from mipt_auto.models import Result, Solution, SolutionLibrary, Task
from mipt_auto.portal import Portal
from mipt_auto.run_diagnostics import Diagnostics
from mipt_auto.runner import run_sequence
from mipt_auto.worker import RunOptions, RunnerWorker, select_single_task


SETTINGS = telegram.TelegramSettings(True, "123456:" + "x" * 36, "98765", "Ноутбук № 2")


@pytest.fixture
def diagnostics(tmp_path, monkeypatch):
    # Сеть проверяется транспортным тестом. Очередью управляет тест.
    monkeypatch.setattr(telegram.TelegramOutbox, "start", lambda self: None)
    center = Diagnostics(tmp_path)
    center.configure(SETTINGS)
    center.outbox.send = lambda *_: None
    assert center.outbox.deliver()
    yield center
    center.close()


def test_editor_failure_reports_code_trace_and_scope_and_keeps_queue_running(diagnostics, tmp_path):
    tasks = [Task("1.1.1", "Первая", "https://example.test/1"), Task("1.1.2", "Вторая", "https://example.test/2")]
    code = "x = input()\nprint(x)\n"
    worker = RunnerWorker(RunOptions([]), diagnostics=diagnostics)
    compare = Portal(None, None, worker.report_event)
    def execute(task, *args, **kwargs):
        worker.report_event("attempt", 3)
        if task == tasks[0]:
            compare._compare_editor("x = input()\n", code)
        return Result.ACCEPTED

    diagnostics.begin_run("execute")
    library = SolutionLibrary([Solution("course", t.task_id, t.title, code) for t in tasks])
    portal = SimpleNamespace(config=SimpleNamespace(course_key="course"), open_task=lambda t: None, execute_one=execute)
    result = run_sequence(portal, tasks, library, SimpleNamespace(was_accepted=lambda *_: False),
                          RunControl(), TimingPolicy(), worker.report_event)
    assert (result.skipped_errors, result.accepted) == (1, 1)
    sent = []
    diagnostics.outbox.send = lambda settings, reports: sent.extend(reports)
    assert diagnostics.outbox.deliver()
    item, = sent
    assert item["context"]["task"]["id"] == "1.1.1"
    assert item["context"]["solution"]["code"] == code
    assert item["context"]["editor"]["first_difference_line"] == 2
    assert item["context"]["editor"]["actual_lines"] == 1
    assert item["context"]["attempt"] == 3
    assert item["exceptions"][0]["stack"][-1]["function"] == "_compare_editor"
    assert not diagnostics.outbox.deliver()
    assert "editor" not in diagnostics.context


def test_offline_restart_recipient_and_one_time_configuration(diagnostics, tmp_path):
    out = diagnostics.outbox
    diagnostics.incident("Итог не подтверждён", "Проверка результата")
    def offline(*_):
        raise telegram.DeliveryError("Нет сети")
    out.send = offline
    assert not out.deliver()
    diagnostics.close()
    second = Diagnostics(tmp_path)
    assert second.outbox.settings == SETTINGS
    second.start()
    try:
        # Другая настройка чата не даёт доступ к старым письмам.
        replacement = telegram.TelegramSettings(True, SETTINGS.token, "12345", "Второй чат")
        second.outbox.configure(replacement)
        assert not second.outbox.deliver()
        second.outbox.configure(SETTINGS)
        batch = []
        second.outbox.send = lambda settings, reports: batch.extend(reports)
        assert second.outbox.deliver()
        assert [x["kind"] for x in batch] == ["Итог не подтверждён"]
    finally:
        second.close()


def test_repeated_errors_send_first_then_summary_with_details(diagnostics, monkeypatch):
    clock = time.time()
    monkeypatch.setattr(telegram.time, "time", lambda: clock)
    sent = []
    diagnostics.outbox.send = lambda _, batch: sent.append(batch)
    for i in range(3):
        diagnostics.incident("Сбой ввода", str(i))
        assert diagnostics.outbox.deliver() == (i == 0)
    clock += 61
    assert diagnostics.outbox.deliver()
    assert [[r["summary"] for r in batch] for batch in sent] == [["0"], ["1", "2"]]


def test_transport_uses_single_multipart_request_and_scrubs_api_failure(diagnostics, monkeypatch):
    requests = []
    class Transport:
        def open(self, request, timeout):
            requests.append(request)
            return io.BytesIO(b'{"ok":true}')
    monkeypatch.setattr(telegram, "build_opener", lambda *_: Transport())
    diagnostics.outbox.send = telegram.send_document
    diagnostics.incident("Ошибка", "Пример")
    assert diagnostics.outbox.deliver()
    req, = requests
    assert req.full_url.endswith("/sendDocument")
    body = req.data.decode()
    assert SETTINGS.chat_id in body and SETTINGS.token not in body
    assert 'name="document"' in body and 'name="caption"' in body and "Пример" in body
    def fail(self, request, timeout):
        raise HTTPError(request.full_url, 429, "Too many", {}, io.BytesIO(b'{"parameters":{"retry_after":100}}'))
    monkeypatch.setattr(Transport, "open", fail)
    diagnostics.incident("Другая ошибка", "Пример")
    assert not diagnostics.outbox.deliver()
    assert SETTINGS.token not in diagnostics.outbox.last_notice
    with diagnostics.outbox.database() as db:
        assert db.execute("SELECT MIN(resume) FROM limits").fetchone()[0] >= time.time() + 95


def test_login_is_silent_and_reporting_resumes_after_login(diagnostics):
    diagnostics.update(login=True)
    diagnostics.incident("Ожидание входа", "На Leader ID появилась CAPTCHA.")
    diagnostics.incident("Сбой аккаунта", "Вход", RuntimeError("fill(value=secret_password)"))
    sent = []
    diagnostics.outbox.send = lambda settings, reports: sent.extend(reports)
    assert not diagnostics.outbox.deliver()
    diagnostics.update(login=False, phase="Открытие курса")
    diagnostics.incident("Сбой аккаунта", "Ошибка при открытии курса")
    assert diagnostics.outbox.deliver()
    assert [r["summary"] for r in sent] == ["Ошибка при открытии курса"]
    assert "secret_password" not in json.dumps(sent)
    diagnostics.configure(telegram.TelegramSettings())
    diagnostics.incident("Сбой", "Тест")
    assert not diagnostics.marker.exists()
    with diagnostics.outbox.database() as db:
        assert db.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0


def test_missing_solution_is_local_even_when_single_task_stops_the_account(diagnostics):
    task = Task("1.1.1", "Без решения", "https://example.test/1")
    worker = RunnerWorker(RunOptions([]), diagnostics=diagnostics)
    failures = []
    with worker.account_errors(SimpleNamespace(is_connected=lambda: True), failures, {"email": "a@example.test"}):
        select_single_task([task], task.task_id, SolutionLibrary([]), "course")
    assert failures == ["a@example.test"]
    diagnostics.incident("Ошибка интерфейса", "Нет решений для курса", TaskUnavailable("Нет решений для курса"))
    assert not diagnostics.outbox.deliver()
    diagnostics.incident("Сбой аккаунта", "Ошибка сохранения условия", AppError("Не удалось записать файл."))
    sent = []
    diagnostics.outbox.send = lambda _, batch: sent.extend(batch)
    assert diagnostics.outbox.deliver()
    assert [r["summary"] for r in sent] == ["Ошибка сохранения условия"]


def test_pending_local_notices_from_older_versions_are_filtered_individually(diagnostics):
    out = diagnostics.outbox
    with out.database() as db:
        for key, kind, context in [
            ("wait", "Ожидание входа", {}),
            ("authentication", "Сбой аккаунта", {"login": True}),
            ("missing", "Сбой аккаунта", {"login": False}),
            ("course", "Сбой аккаунта", {"login": False}),
        ]:
            old = {"id": key, "kind": kind, "context": context}
            if key == "missing":
                old["exceptions"] = [{"type": "AppError", "message": "В базе нет решения для выбранных курса, ID и названия задачи."}]
            db.execute("INSERT INTO reports VALUES(?,?,?,0,0,?)",
                       (key, SETTINGS.destination, kind, json.dumps(old)))
    batches = []
    out.send = lambda _, batch: batches.append([r["id"] for r in batch])
    assert out.deliver() and out.deliver()
    assert batches == [["course"]]
    with out.database() as db:
        assert db.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0


@pytest.mark.parametrize("during_login", [False, True])
def test_interrupted_process_is_reported_only_after_login(diagnostics, tmp_path, during_login):
    # Первый экземпляр остаётся запущен. Ещё один завершается как при принудительном закрытии.
    child = """
import os, sys
from mipt_auto.run_diagnostics import Diagnostics
d = Diagnostics(sys.argv[1], native=True)
d.outbox.start = lambda: None
d.start()
d.begin_run('execute')
d.update(login=sys.argv[2] == 'True')
if sys.argv[2] == 'False':
    d.event('task', {'id': '1.1.3', 'title':'Эхо', 'index': 3})
    d.event('solution_code', 'print(input())')
os._exit(27)
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).parents[1] / "src"))
    process = subprocess.run([sys.executable, "-c", child, str(tmp_path), str(during_login)], env=env, timeout=30)
    assert process.returncode == 27 and diagnostics.marker.exists()
    reopened = Diagnostics(tmp_path)
    try:
        reopened.start()
        reopened.start()
        assert diagnostics.marker.exists()
        sent = []
        reopened.outbox.send = lambda _, batch: sent.extend(batch)
        if during_login:
            assert not reopened.outbox.deliver()
            assert sent == []
            return
        assert reopened.outbox.deliver()
        assert not reopened.outbox.deliver()
        report, = sent
        assert report["kind"] == "Нештатное завершение"
        assert report["context"]["task"]["id"] == "1.1.3"
        assert report["context"]["solution"]["code"] == "print(input())"
    finally:
        reopened.close()

