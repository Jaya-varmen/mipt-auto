import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QScrollArea

from mipt_auto.control import TimingPolicy
from mipt_auto.gui import MainWindow, STYLE, QFileDialog
from mipt_auto.course_profiles import bundled_solution_path
from mipt_auto.storage import Store
from mipt_auto.worker import RunOptions, RunnerWorker
from mipt_auto.qt_runtime import prepare_qt_plugins


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    prepare_qt_plugins(tmp_path_factory.mktemp("qt-plugins"))
    instance = QApplication.instance() or QApplication([])
    instance.setStyleSheet(STYLE)
    yield instance


def test_gui_selects_only_checked_accounts(app, tmp_path):
    with Store(tmp_path / "data") as store:
        first = store.upsert_account("one@example.test")
        second = store.upsert_account("two@example.test")
    window = MainWindow(project_dir=tmp_path)
    try:
        assert window.mode.currentData() == "execute"
        assert window.selected_course() == "10-11"
        window.course_buttons["8-9"].click()
        assert window.config_path == tmp_path / "config" / "edu-8-9.json"
        assert not window.start_button.isEnabled()
        window.accounts_table.item(1, 0).setCheckState(Qt.CheckState.Checked)
        assert [a["id"] for a in window.selected_accounts()] == [second]
        assert window.start_button.isEnabled()
        assert window.delay_min.value() == 1 and window.delay_max.value() == 4
        window.delay_min.setValue(0)
        window.delay_max.setValue(0)
        assert (window.delay_min.value(), window.delay_max.value()) == (0, 0)
        window.delay_max.setValue(0.2)
        assert window.delay_max.value() == 0.2
        assert TimingPolicy(window.delay_min.value() * 60, window.delay_max.value() * 60).max_seconds == 12
        window.delay_min.setValue(4)
        window.delay_max.setValue(2)
        assert window.delay_min.value() == 2
        window.mode.setCurrentIndex(window.mode.findData("single"))
        assert window.task_id_input.isVisible() is False  # Окно не показано в offscreen тесте.
        assert not window.task_id_input.isHidden()
    finally:
        window.close()


def test_gui_selects_bundled_solutions_by_course_and_keeps_custom_choice(app, tmp_path, monkeypatch):
    window = MainWindow(project_dir=tmp_path)
    try:
        assert window.solutions_path == bundled_solution_path("10-11")
        assert window.solution_label.text().startswith("✓ Встроенная база · 90")
        assert "#166534" in window.solution_label.styleSheet()
        assert window.builtin_button.isHidden()
        window.course_buttons["8-9"].click()
        assert window.solutions_path == bundled_solution_path("8-9")
        assert window.solution_label.text().startswith("✓ Встроенная база · 90")

        custom = tmp_path / "own.json"
        custom.write_text('[{"course_key":"python-8-9","task_id":"1.1.1",'
                          '"title":"Пример","code":"print(1)"}]', encoding="utf-8")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(custom), ""))
        window.choose_solutions()
        assert window.solutions_path == custom
        assert window.solution_label.text().startswith("✓ Свой JSON: own.json · 1")
        assert not window.builtin_button.isHidden()
        window.course_buttons["10-11"].click()
        assert window.solutions_path == bundled_solution_path("10-11")
        window.course_buttons["8-9"].click()
        assert window.solutions_path == custom

        custom.write_text("[]", encoding="utf-8")
        window.update_solution_label()
        assert window.solution_label.text().startswith("✗ Свой JSON")
        assert "#991B1B" in window.solution_label.styleSheet()
        window.use_bundled_solutions()
        assert window.solutions_path == bundled_solution_path("8-9")
        assert window.solution_label.text().startswith("✓ Встроенная база · 90")
        assert window.builtin_button.isHidden()
    finally:
        window.close()


def test_demo_account_does_not_pollute_real_database(app, tmp_path):
    window = MainWindow(project_dir=tmp_path)
    try:
        window.mode.setCurrentIndex(window.mode.findData("demo"))
        assert window.selected_accounts()[0]["email"] == "demo@example.test"
        assert window.store.accounts() == []
        window.mode.setCurrentIndex(window.mode.findData("read"))
        assert window.selected_accounts() == []
        assert not window.start_button.isEnabled()
    finally:
        window.close()


def test_gui_reads_accounts_and_password_flags_from_csv(app, tmp_path):
    (tmp_path / "accounts.csv").write_text("email,password\nuser@example.test,secret\n", encoding="utf-8")
    window = MainWindow(project_dir=tmp_path)
    try:
        assert window.store.accounts()[0]["has_password"] == 1
        assert window.credential_vault().get("user@example.test") == "secret"
        (tmp_path / "accounts.csv").write_text("email,password\nuser@example.test,\n", encoding="utf-8")
        window._sync_accounts_csv()
        assert window.store.accounts()[0]["has_password"] == 0
    finally:
        window.close()


def test_gui_keeps_inspection_action_explicit(app, tmp_path):
    window = MainWindow(project_dir=tmp_path)
    try:
        window.request_user("Проверьте попытку", inspection=True)
        assert window.continue_button.text() == "Закрыть браузер"
        assert window.continue_button.isEnabled()
        assert window.status.text() == "Ожидаю проверки браузера"
        window.run_completed("Остановлено", False)
        assert window.continue_button.text() == "Продолжить после входа"
    finally:
        window.close()


def test_worker_continues_after_unconfirmed_result(app):
    from mipt_auto.models import Result, Task
    worker = RunnerWorker(RunOptions(accounts=[]))
    events = []
    worker.event.connect(lambda kind, message: events.append((kind, message)))
    page = type("Page", (), {"is_closed": lambda self: False})()
    assert worker.skip_failed_task(Task("1.1.9", "Маскирование", ""), Result.TIMEOUT, page)
    assert events[0][0] == "log" and "1.1.9" in events[0][1]


def test_gui_offers_automatic_login_retry(app, tmp_path):
    window = MainWindow(project_dir=tmp_path)
    try:
        window.request_login_retry("Форма Leader ID ещё загружается")
        assert window.continue_button.text() == "Продолжить вход"
        assert window.continue_button.isEnabled()
        assert window.status.text() == "Ожидаю продолжения входа"
    finally:
        window.close()


def test_gui_has_separate_attestation_collection_mode(app, tmp_path):
    window = MainWindow(project_dir=tmp_path)
    try:
        window.mode.setCurrentIndex(window.mode.findData("attestation_collect"))
        assert window.mode.currentData() == "attestation_collect"
        assert window.solutions_button.isHidden()
        assert window.builtin_button.isHidden()
        assert "Номер задачи" in window.task_id_label.text()
        assert not window.task_id_input.isHidden()
        assert window.explanation.isHidden()
        assert "attestation-conditions-10-11.json" in window.solution_label.text()
    finally:
        window.close()


def test_gui_has_module_collection_mode(app, tmp_path):
    window = MainWindow(project_dir=tmp_path)
    try:
        window.mode.setCurrentIndex(window.mode.findData("module_collect"))
        assert window.mode.currentData() == "module_collect"
        assert window.solutions_button.isHidden()
        assert window.builtin_button.isHidden()
        assert "весь модуль" in window.task_id_label.text()
        assert window.explanation.isHidden()
        assert "module-conditions-10-11.json" in window.solution_label.text()
    finally:
        window.close()


def test_settings_controls_keep_their_height_in_small_window(app, tmp_path):
    window = MainWindow(project_dir=tmp_path)
    try:
        window.resize(1000, 760)
        window.show()
        app.processEvents()
        assert isinstance(window.centralWidget(), QScrollArea)
        assert all(button.height() >= 38 for button in window.course_buttons.values())
        assert window.mode.height() >= 34
        assert window.solutions_button.height() >= 38
        assert window.settings_box.height() >= window.settings_box.minimumSizeHint().height()
    finally:
        window.close()


def test_header_keeps_contrast_and_wraps_long_status_on_dark_desktop(app, tmp_path):
    from PySide6.QtGui import QColor, QPalette

    window = MainWindow(project_dir=tmp_path)
    try:
        palette = window.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#303030"))
        palette.setColor(QPalette.ColorRole.Base, QColor("#303030"))
        window.setPalette(palette)
        window.resize(1000, 760)
        window.accounts_box.setEnabled(False)
        window.settings_box.setEnabled(False)
        window.update_button.setEnabled(False)
        window.status.setText("Код не совпал · задача пропущена без отправки")
        window.show()
        app.processEvents()
        scroll = window.centralWidget()
        assert scroll.widget().grab().toImage().pixelColor(5, 5).name() == "#f3f5fa"
        assert scroll.horizontalScrollBar().maximum() == 0
        assert window.status.height() >= window.status.heightForWidth(window.status.width())
        assert window.status.geometry().right() < window.update_button.geometry().left()
    finally:
        window.close()


@pytest.mark.browser
def test_worker_runs_two_isolated_accounts_and_keeps_gui_responsive(app, tmp_path):
    accounts = [{"id": "a", "email": "one@example.test"}, {"id": "b", "email": "two@example.test"}]
    options = RunOptions(accounts=accounts, mode="demo", data_dir=tmp_path / "data", headless=True, fast_demo=True,
                         timing=TimingPolicy(60, 240))
    worker = RunnerWorker(options)
    results, events = [], []
    worker.completed.connect(lambda message, ok: results.append((message, ok)))
    worker.event.connect(lambda name, value: events.append((name, value)))
    worker.start()
    deadline = time.monotonic() + 45
    iterations = 0
    while worker.isRunning() and time.monotonic() < deadline:
        app.processEvents()
        iterations += 1
        time.sleep(0.01)
    if worker.isRunning():
        worker.stop()
    assert worker.wait(5000)
    app.processEvents()
    assert results and results[-1][1], results
    assert iterations > 1
    assert [event[1]["email"] for event in events if event[0] == "account"] == ["one@example.test", "two@example.test"]
    with Store(tmp_path / "data") as store:
        runs = store.recent_runs()
        assert len(runs) == 4
        assert {run["account_id"] for run in runs} == {"a", "b"}
        assert all(run["state"] == "accepted" for run in runs)


def test_mandatory_counter_is_live_and_separate_by_account_and_course(app, tmp_path):
    with Store(tmp_path / "data") as store:
        first = store.upsert_account("a@example.test")
        store.upsert_account("b@example.test")
    window = MainWindow(project_dir=tmp_path)
    try:
        assert window.accounts_table.item(0, 3).text() == "—"
        window.handle_event("account", {"id": first, "email": "a@example.test", "index": 1, "total": 2})
        window.handle_event("mandatory", "15/90")
        assert window.accounts_table.item(0, 3).text() == "15/90"
        assert window.accounts_table.item(1, 3).text() == "—"
        window.course_buttons["8-9"].click()
        assert window.accounts_table.item(0, 3).text() == "—"
        window.course_buttons["10-11"].click()
        assert window.accounts_table.item(0, 3).text() == "15/90"
        assert not window.until_target.isChecked()
        window.until_target.setChecked(True)
        window.mode.setCurrentIndex(window.mode.findData("single"))
        assert window.until_target.isHidden()
    finally:
        window.close()
    reopened = MainWindow(project_dir=tmp_path)
    try:
        assert reopened.until_target.isChecked()
        assert reopened.accounts_table.item(0, 3).text() == "—"
    finally:
        reopened.close()


def test_telegram_setup_survives_reopen_and_delivers_in_background(app, tmp_path):
    import threading
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QCheckBox, QDialogButtonBox, QLineEdit
    from mipt_auto.run_diagnostics import Diagnostics

    profile = tmp_path / "device"
    diagnostics = Diagnostics(profile)
    delivered = threading.Event()
    messages = []
    def receive(settings, batch):
        messages.extend(batch)
        assert threading.current_thread() is not threading.main_thread()
        delivered.set()
    diagnostics.outbox.send = receive
    window = MainWindow(project_dir=tmp_path, diagnostics=diagnostics)
    def fill_dialog():
        dialog = app.activeModalWidget()
        assert dialog.findChild(QCheckBox) is None
        token, chat, device = dialog.findChildren(QLineEdit)
        assert token.echoMode() == QLineEdit.EchoMode.Password
        token.setText("123456:" + "z" * 36)
        chat.setText("777")
        device.setText("Офис № 2")
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    try:
        QTimer.singleShot(0, fill_dialog)
        window.telegram_button.click()
        assert delivered.wait(3)
        assert messages[0]["kind"] == "Проверка связи"
        assert messages[0]["context"] == {}
        reopened = Diagnostics(profile)
        assert reopened.outbox.settings == diagnostics.outbox.settings
        reopened.close()
    finally:
        window.close()
        diagnostics.close()


@pytest.mark.parametrize("saved, expected_prompts", [
    (None, 2),
    ({"enabled": True, "token": "123456:" + "z" * 36, "chat_id": "777", "device": "Офис"}, 0),
    ({"enabled": False, "token": "123456:" + "z" * 36, "chat_id": "777", "device": "Офис"}, 2),
    ({"enabled": True, "token": "123456:" + "z" * 36, "chat_id": "777", "device": None}, 2),
])
def test_telegram_prompt_on_start_and_after_deferral(app, tmp_path, monkeypatch, saved, expected_prompts):
    import json
    from PySide6.QtWidgets import QDialog, QDialogButtonBox
    from mipt_auto.gui import ReportNotices, run_gui
    from mipt_auto.run_diagnostics import Diagnostics

    profile = tmp_path / "device"
    profile.mkdir()
    settings_file = profile / "telegram.json"
    if saved is not None:
        settings_file.write_text(json.dumps(saved), encoding="utf-8")
    prompts = []

    def defer(dialog):
        button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel)
        prompts.append(button.text())
        button.click()
        return dialog.result()

    def process_startup(application):
        application.processEvents()
        window = next(w for w in application.topLevelWidgets() if isinstance(w, MainWindow) and w.isVisible())
        assert window.telegram_button.isEnabled()
        window.close()
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("mipt_auto.gui.configure_logging", lambda _: None)
    monkeypatch.setattr(QDialog, "exec", defer)
    monkeypatch.setattr(QApplication, "exec", process_startup)
    for _ in range(2):
        diagnostics = Diagnostics(profile)
        try:
            assert run_gui(diagnostics, ReportNotices()) == 0
        finally:
            diagnostics.close()
    assert prompts == ["Настроить потом"] * expected_prompts
    assert not (profile / "reports.sqlite3").exists()
    assert (json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.exists() else None) == saved
