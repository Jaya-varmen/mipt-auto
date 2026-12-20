import pytest

from mipt_auto.errors import AppError
from mipt_auto.models import Task
from mipt_auto.module_conditions import ModuleConditionBank, ModuleConditionCollector, module_bank_path
from mipt_auto.portal import Portal


def test_module_bank_skips_saved_task_across_accounts(tmp_path):
    path = module_bank_path(tmp_path, "python-8-9")
    bank = ModuleConditionBank.for_course(tmp_path, "python-8-9")
    first = "Найдите сумму.\nВыведите CASE i."
    second = "Найдите сумму.\nВыведите Case i."
    bank.add("python-8-9", "a", "2.3.1", "Сумма", first)
    bank.add("python-8-9", "b", "2.3.2", "Сумма", second)
    assert bank.task_count("python-8-9") == 2
    assert ModuleConditionBank(path).has("python-8-9", "2.3.1")
    assert not ModuleConditionBank(path).has("python-10-11", "2.3.1")
    with pytest.raises(AppError, match="уже сохранено"):
        bank.add("python-8-9", "b", "2.3.1", "Сумма", first)


def test_module_two_ignores_previous_files_and_resumes_by_course(tmp_path):
    old_paths = [tmp_path / name for name in ("module-conditions.json", "module-conditions-8-9.json")]
    for path in old_paths:
        ModuleConditionBank(path).add("python-8-9", "a", "1.1.1", "Старая", "Старое условие.")
    originals = [path.read_bytes() for path in old_paths]
    for key in ("python-8-9", "python-10-11"):
        bank = ModuleConditionBank.for_course(tmp_path, key)
        assert bank.records == []
        assert bank.path.name == f"module-2-conditions-{key.removeprefix('python-')}.json"
        bank.add(key, "a", "2.1.1", "Новая", "Условие новой задачи.")
        assert ModuleConditionBank.for_course(tmp_path, key).has(key, "2.1.1")
    assert [path.read_bytes() for path in old_paths] == originals


def test_module_bank_does_not_overwrite_invalid_file(tmp_path):
    path = tmp_path / "module-conditions.json"
    path.write_text("broken", encoding="utf-8")
    with pytest.raises(AppError, match="не изменён"):
        ModuleConditionBank(path)
    assert path.read_text(encoding="utf-8") == "broken"


@pytest.mark.browser
def test_module_collector_reads_existing_attempt_without_submitting(page, config):
    page.goto(config.base_url)
    task = Task("2.3.1", "Сумма", config.base_url + "/task/1")
    page.route("**/task/1", lambda route: route.fulfill(body='''
        <meta charset="utf-8"><h2>Задача 2.3.1. Сумма</h2>
        <div role="tabpanel"><p>Найдите сумму двух целых чисел.</p>
          <h3>Входные данные</h3><p>Числа a и b.</p>
          <h3>Выходные данные</h3><p>Выведите CASE i, затем сумму.</p></div>
        <button id="submit" onclick="window.submissions++">Проверить код</button>
        <script>window.submissions = 0</script>''', content_type="text/html"))
    config.execution["task_heading"] = {"css": "h2"}
    page.goto(task.url)
    assert page.locator("h2").inner_text() == "Задача 2.3.1. Сумма"
    collector = ModuleConditionCollector(Portal(page, config))
    statement = collector.collect_one(task)
    assert "Выведите CASE i, затем сумму." in statement
    assert page.evaluate("window.submissions") == 0


@pytest.mark.browser
@pytest.mark.parametrize("profile,heading", [
    ("edu-8-9.json", "Модуль 2. Работа со строками"),
    ("edu-observed.json", "МОДУЛЬ № 2 — Списки и функции"),
])
def test_module_two_collects_both_courses_and_resumes(page, tmp_path, monkeypatch, profile, heading):
    import json
    from contextlib import nullcontext
    from pathlib import Path
    from mipt_auto import worker
    from mipt_auto.config import load_config

    config_path = tmp_path / "config.local.json"
    saved = json.loads((Path(__file__).parents[1] / "config" / profile).read_text(encoding="utf-8"))
    saved["module_title"] = "Модуль 1. Старое название"
    saved["collection"].update(scope_css="#first", settle_seconds=0.4)
    saved.update(navigation_pause_min_seconds=0, navigation_pause_max_seconds=0)
    config_path.write_text(json.dumps(saved), encoding="utf-8")
    config = load_config(config_path)
    assert config.module_title == "Модуль 2"
    assert "scope_css" not in config.collection
    base = config.course_url
    html = f"""<meta charset="utf-8">
        <details open id="first"><summary>Модуль 1. Начало</summary>
          <a href="old"><span>Задача 1.1.1. Старая</span></a></details>
        <details open><summary>Модуль 20. Другой</summary>
          <a href="wrong"><span>Задача 2.1.1. Чужая</span></a></details>
        <details><summary><span>{heading}</span></summary>
          <div><details><summary>Тема 2.1</summary>
            <a class="link1" href="one"><span>Задача 2.1.1. Первая</span><span>обязательно</span></a>
            <a href="test">Тест 2.1</a></details>
            <details id="late"><summary>Тема 2.7</summary></details></div>
        </details>
        <details open><summary>Промежуточная аттестация по модулю 2</summary>
          <a href="pa">Задача промежуточной аттестации 1</a></details>
        <script>
        document.getElementById('late').ontoggle = function() {{
          if (this.open) setTimeout(() => this.insertAdjacentHTML('beforeend',
            '<a href="two">Задача 2.7.18. Вторая</a>'), 850)
        }}
        </script>"""
    opened = []

    def serve(route):
        url = route.request.url
        if url == base:
            body = html
        elif url == config.base_url:
            body = "ok"
        else:
            opened.append(url)
            body = """<meta charset="utf-8"><h2 class="title_course">Задача 2.7.18. Вторая</h2>
                <div role="tabpanel">Условие новой задачи.<h3>Выходные данные</h3>
                <pre>Сохранить  пробелы</pre></div>
                <button onclick="window.submitted=true">Проверить код</button>"""
        route.fulfill(body=body, content_type="text/html; charset=utf-8")

    page.route("**/*", serve)
    page.goto(config.base_url)
    bank = ModuleConditionBank.for_course(tmp_path, config.course_key)
    bank.add(config.course_key, "other", "2.1.1", "Первая", "Уже собрано другим аккаунтом.")
    options = worker.RunOptions(accounts=[{"id": "test", "email": "one@example.test"}],
                                mode="module_collect", config_path=config_path, data_dir=tmp_path)
    monkeypatch.setattr(worker, "browser_engine", lambda *a, **k: nullcontext(page.context.browser))
    monkeypatch.setattr(worker, "account_session", lambda *a: nullcontext((page.context, page)))
    job = worker.RunnerWorker(options)
    monkeypatch.setattr(job, "login_account", lambda *a: page)
    monkeypatch.setattr(job, "ask_user", lambda message, *_: pytest.fail(message))
    monkeypatch.setattr(Portal, "pause_before_transition", lambda *_: None)
    events, finished = [], []
    job.event.connect(lambda key, value: events.append((key, value)))
    job.completed.connect(lambda message, ok: finished.append(ok))
    job.run()
    assert finished == [True], events
    assert opened == [base + "two"], events
    assert not page.evaluate("window.submitted")
    records = ModuleConditionBank(bank.path).records
    assert [row["task_id"] for row in records] == ["2.1.1", "2.7.18"]
    assert "Сохранить  пробелы" in records[1]["condition"]
    job.run()
    assert finished == [True, True], events
    assert opened == [base + "two"]


@pytest.mark.browser
def test_module_two_stops_when_only_first_module_is_available(page, config):
    page.goto(config.base_url)
    config.course_key = "python-8-9"
    config.navigation_timeout_ms = 600
    page.route(config.course_url, lambda route: route.fulfill(
        body='<meta charset="utf-8"><details open><summary>Модуль 1. Старый</summary></details>',
        content_type="text/html"))
    with pytest.raises(AppError, match="Модуль 2"):
        Portal(page, config).navigate(lambda *_: pytest.fail("Недопустимый переход"))


def test_module_two_ignores_old_attestation_progress(tmp_path):
    from mipt_auto.storage import Store
    with Store(tmp_path, account_id="a") as store:
        store.db.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                         ("old", "python-8-9", "1", "accepted", "", "", "a"))
        assert not store.was_accepted("python-8-9", "1")
        run = store.begin_run("python-8-9", "1")
        store.transition(run, "accepted")
        assert store.was_accepted("python-8-9", "1")


@pytest.mark.browser
@pytest.mark.parametrize("opened", [True, False])
def test_module_two_title_ignores_progress_and_clicks_only_heading(page, config, opened):
    config.course_key = "python-10-11"
    config.navigation_timeout_ms = 1500
    config.collection = {"title_css": ":scope > span", "settle_seconds": 0.1}
    html = f"""<meta charset="utf-8">
        <details><summary>Пройдено Промежуточная аттестация по модулю 1</summary></details>
        <details id="target" {'open' if opened else ''}>
          <summary style="height:195px" onclick="if (event.target.id !== 'title') event.preventDefault()">
            <div>0%</div><h3 id="title">Модуль 2. Структуры данных, файлы и разбор ошибок</h3>
            <span>Занятий посещено 0 из 6</span>
          </summary>
          <details id="topic">
            <summary><span>0%</span><strong>Тема 2.1. Структуры данных</strong></summary>
            <a href="/course/task/1"><span>Задача 2.1.1. Список</span><span>обязательно</span></a>
          </details>
        </details>
        <details id="pa"><summary>Недоступно Промежуточная аттестация по модулю 2</summary>
          <a href="/course/pa">Задача 2.1.2. Не включать</a></details>
        <details><summary>Модуль 20. Лишний</summary></details>"""
    page.route(config.course_url, lambda route: route.fulfill(body=html, content_type="text/html"))
    page.goto(config.base_url)
    portal = Portal(page, config)
    portal.navigate(lambda *_: pytest.fail("Ручной вход не требуется"))
    assert [t.task_id for t in portal.collect_tasks()] == ["2.1.1"]
    assert page.locator("details[open]").count() == 2
    assert not page.locator("#pa").evaluate("el => el.open")


@pytest.mark.browser
def test_module_two_opens_button_and_limits_collection_to_its_panel(page, config):
    config.course_key = "python-8-9"
    config.navigation_timeout_ms = 1500
    config.collection = {"settle_seconds": 0.1}
    page.goto(config.base_url)
    html = """<meta charset="utf-8"><main>
        <button aria-expanded="false" aria-controls="second"
                onclick="second.hidden=false;this.setAttribute('aria-expanded','true')">
            <span>0%</span><span>Модуль&nbsp;2. Списки</span>
        </button>
        <div id="second" hidden><a href="/course/task/1">Задача 2.1.1. Сумма</a></div>
        <a href="/course/not-here">Задача 2.2.2. Чужая</a>
        </main>"""
    page.route(config.course_url, lambda route: route.fulfill(body=html, content_type="text/html"))
    portal = Portal(page, config)
    portal.navigate(lambda *_: None)
    assert [t.title for t in portal.collect_tasks()] == ["Сумма"]


@pytest.mark.browser
def test_module_two_retry_uses_open_course_without_login_or_reload(page, config, monkeypatch):
    from mipt_auto.worker import RunOptions, RunnerWorker
    config.course_key = "python-10-11"
    config.navigation_timeout_ms = 600
    config.collection = {"settle_seconds": 0.1}
    page.goto(config.base_url)
    requests = []

    def course(route):
        requests.append(route.request.url)
        route.fulfill(body='<meta charset="utf-8"><main>Загрузка</main>', content_type="text/html")

    page.route(config.course_url, course)
    worker = RunnerWorker(RunOptions(accounts=[], mode="module_collect"))
    prompts = []

    def manual(message, current):
        assert current is page and not prompts
        prompts.append(message)
        page.set_content("""<details open><summary>0% Модуль 2. Списки</summary>
            <a href="/course/task/1">Задача 2.1.1. Первая</a></details>""")

    monkeypatch.setattr(worker, "ask_user", manual)
    tasks = worker.read_module(Portal(page, config, worker.report_event), None, False)
    assert len(prompts) == 1 and "Повторить поиск" in prompts[0]
    assert [task.task_id for task in tasks] == ["2.1.1"]
    assert requests == [config.course_url]


@pytest.mark.browser
def test_module_two_manual_read_requires_visible_links_on_selected_course(page, config):
    config.course_key = "python-8-9"
    config.collection = {"settle_seconds": 0.1}
    portal = Portal(page, config)
    links = """<a href="/course/old">Задача 1.1.1. Первая</a>
        <a href="/course/exam">Задача промежуточной аттестации 2</a>
        <a href="/course/new" id="new" hidden>Задача 2.1.1. Вторая</a>"""
    page.goto(config.base_url)
    page.set_content(links)
    with pytest.raises(AppError, match="выбранного курса"):
        portal.collect_tasks(manual=True)
    page.goto(config.course_url)
    page.set_content(links)
    with pytest.raises(AppError, match="Раскройте тему"):
        portal.collect_tasks(manual=True)
    page.locator("#new").evaluate("a => a.hidden = false")
    assert [task.task_id for task in portal.collect_tasks(manual=True)] == ["2.1.1"]
