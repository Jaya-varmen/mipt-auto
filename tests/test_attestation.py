import json

import pytest

from mipt_auto.attestation import (AttestationCollector, ConditionBank, attestation_bank_path,
                                   condition_hash, normalize_condition)
from mipt_auto.errors import AppError
from mipt_auto.portal import Portal


def test_condition_bank_keeps_small_output_differences_and_resumes(tmp_path):
    path = tmp_path / "attestation-conditions.json"
    bank = ConditionBank(path)
    first = "Выведите сумму.\nФормат: a+b"
    second = "Выведите сумму.\nФормат: a + b"
    assert normalize_condition("\n  Выведите\u00a0сумму.  \n") == "  Выведите сумму.  "
    assert condition_hash(first) != condition_hash(second)
    assert condition_hash("Формат: a  b") != condition_hash("Формат: a b")

    bank.add("python-8-9", "account-a", 1, "Задача 1", first)
    _, repeated_is_new = bank.add("python-8-9", "account-b", 1, "Задача 1", first)
    assert repeated_is_new is False
    assert len(bank.records) == 1
    assert len(bank.seen) == 2
    bank.add("python-8-9", "account-b", 2, "Задача 2", second)
    assert bank.unique_count("python-8-9") == 2
    assert ConditionBank(path).has("python-8-9", "account-a", 1)
    assert not ConditionBank(path).has("python-10-11", "account-a", 1)
    with pytest.raises(AppError, match="уже сохранено"):
        bank.add("python-8-9", "account-a", 1, "Задача 1", first)


def test_legacy_attestation_duplicates_migrate_to_unique_variants(tmp_path):
    path = tmp_path / "attestation-conditions.json"
    condition = "Найдите сумму.\nВыведите результат."
    record = {"course_key": "python-8-9", "task_number": 1, "title": "Задача 1",
              "condition": condition, "fingerprint": condition_hash(condition),
              "collected_at": "2026-11-30T00:00:00+00:00"}
    path.write_text(json.dumps({"schema_version": 1, "records": [
        {**record, "account_id": "account-a"},
        {**record, "account_id": "account-b"},
    ]}), encoding="utf-8")
    original = path.read_bytes()

    bank = ConditionBank(path)
    bank.path = attestation_bank_path(tmp_path, "python-8-9")
    assert len(bank.records) == 1
    assert len(bank.seen) == 2
    assert bank.has("python-8-9", "account-a", 1)
    assert bank.has("python-8-9", "account-b", 1)
    assert path.read_bytes() == original
    _, is_new = bank.add("python-8-9", "account-c", 1, "Задача 1", condition)
    assert is_new is False
    saved = json.loads(bank.path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 2
    assert len(saved["records"]) == 1
    assert "account_id" not in saved["records"][0]
    assert len(saved["seen"]) == 3


def test_condition_bank_preserves_corrupt_file(tmp_path):
    path = tmp_path / "attestation-conditions.json"
    path.write_text("broken", encoding="utf-8")
    with pytest.raises(AppError, match="не изменён"):
        ConditionBank(path)
    assert path.read_text(encoding="utf-8") == "broken"


def test_attestation_module_two_ignores_legacy_and_keeps_courses_separate(tmp_path):
    legacy_path = tmp_path / "attestation-conditions.json"
    legacy = ConditionBank(legacy_path)
    legacy.add("python-8-9", "account-a", 1, "Задача 1", "Условие варианта A.")
    legacy.add("python-8-9", "account-b", 1, "Задача 1", "Условие варианта B.")
    legacy.add("python-10-11", "account-a", 1, "Задача 1", "Условие старшего курса.")
    original = legacy_path.read_bytes()

    younger = ConditionBank.for_course(tmp_path, "python-8-9")
    older = ConditionBank.for_course(tmp_path, "python-10-11")
    assert younger.path == attestation_bank_path(tmp_path, "python-8-9")
    assert older.path == attestation_bank_path(tmp_path, "python-10-11")
    assert len(younger.records) == 0
    assert younger.unique_count("python-8-9") == 0
    assert older.unique_count("python-10-11") == 0
    assert legacy_path.read_bytes() == original

    younger.add("python-8-9", "account-c", 1, "Задача 1", "Условие варианта C.")
    assert ConditionBank.for_course(tmp_path, "python-8-9").has("python-8-9", "account-c", 1)
    assert not ConditionBank.for_course(tmp_path, "python-10-11").has("python-10-11", "account-c", 1)


@pytest.mark.browser
def test_collector_skips_tests_and_reads_statement_without_submitting(page, config, tmp_path):
    config.course_url = config.base_url + "/assessment-course"
    config.course_key = "python-8-9"
    links = "".join(
        f'<a href="/assessment-course/task/{i}">Задача промежуточной аттестации {i} '
        '<span>обязательно</span></a>' for i in range(1, 9)
    )
    course = (
        '<meta charset="utf-8"><details><summary>Промежуточная аттестация по модулю 1</summary></details>'
        '<details><summary>Промежуточная аттестация по модулю 2</summary><div>'
        '<a href="/assessment-test/1">Тест промежуточной аттестации 1</a>'
        '<a href="/assessment-test/2">Тест промежуточной аттестации 2</a>'
        f'{links}</div></details>'
    )
    task_page = '''<meta charset="utf-8"><h2 class="title_course">Задача промежуточной аттестации 5</h2>
        <button id="start">Начать попытку</button><div id="work"></div>
        <script>
          window.submissions = 0;
          document.getElementById('start').onclick = () => {
            document.getElementById('start').remove();
            document.getElementById('work').attachShadow({mode:'open'}).innerHTML =
              '<button role="tab" id="assignment" aria-selected="true" aria-controls="task-panel">Задание</button>' +
              '<div role="tabpanel" id="task-panel" aria-labelledby="assignment">' +
              '<p>Замените отрицательные числа нулями.</p>' +
              '<h3>Выходные данные</h3><pre>Выведите числа  через пробел.</pre></div>' +
              '<button id="submit">Проверить код</button>';
            document.getElementById('work').shadowRoot.getElementById('submit').onclick = () => window.submissions++;
          };
        </script>'''
    page.route("**/assessment-course", lambda route: route.fulfill(body=course, content_type="text/html"))
    page.route("**/assessment-course/task/5", lambda route: route.fulfill(body=task_page, content_type="text/html"))

    collector = AttestationCollector(Portal(page, config))
    tasks = collector.collect_tasks()
    assert [task.task_id for task in tasks] == [str(i) for i in range(1, 9)]
    statement = collector.collect_one(tasks[4])
    assert "Выходные данные" in statement
    assert "числа  через пробел" in statement
    assert page.evaluate("window.submissions") == 0
    bank = ConditionBank(tmp_path / "attestation-conditions.json")
    bank.add(config.course_key, "account-a", 5, tasks[4].title, statement)
    assert bank.unique_count(config.course_key) == 1


@pytest.mark.browser
def test_reads_visible_statement_without_aria_controls(page, config):
    # Реальная страница показывает условие, но у вкладки нет aria-controls.
    page.set_content('''<web-component-trenajer></web-component-trenajer><script>
      document.querySelector('web-component-trenajer').attachShadow({mode:'open'}).innerHTML = `
        <style>:host {display:flex} .statement {width:50%} .monaco-editor {width:50%}</style>
        <div class="statement"><button role="tab" aria-selected="true">Задание</button>
          <div role="tabpanel" data-state="active">
            Найдите сумму двух целых чисел.
            <h3>Входные данные</h3><p>Даны a и b.</p>
            <h3>Выходные данные</h3><p>Сначала выведите CASE i, затем результат.</p>
          </div>
          <div role="tabpanel" data-state="inactive" hidden>История попыток</div>
        </div>
        <div class="monaco-editor">print('old code')</div>
        <div role="tabpanel" id="test-content-output">Выходные данные проверки</div>`;
    </script>''')
    collector = AttestationCollector(Portal(page, config))
    statement = collector.condition_panel_text()
    assert statement is not None
    assert "Найдите сумму двух целых чисел." in statement
    assert "CASE i" in statement
    assert "История попыток" not in statement
    assert "Выходные данные проверки" not in statement
    assert "old code" not in statement


@pytest.mark.browser
def test_reads_statement_outside_editor_component(page, config):
    # На портале условие может быть соседним блоком, а не потомком тренажёра.
    page.set_content('''<div role="tabpanel" data-state="active">
        Найдите сумму двух целых чисел.
        <h3>Входные данные</h3><p>Даны a и b.</p>
        <h3>Выходные данные</h3><p>Выведите результат в виде CASE i.</p>
        </div><web-component-trenajer></web-component-trenajer>
        <script>document.querySelector('web-component-trenajer')
          .attachShadow({mode:'open'}).innerHTML =
          '<div class="monaco-editor">print(42)</div>';</script>''')
    collector = AttestationCollector(Portal(page, config))
    statement = collector.condition_panel_text()
    assert statement is not None and "CASE i" in statement
    assert "print(42)" not in statement
    assert collector.last_condition_diagnostic["panel_count"] == 1
    assert "CASE i" not in str(collector.last_condition_diagnostic)


@pytest.mark.browser
def test_reads_statement_inside_nested_shadow_root(page, config):
    page.set_content('''<div id="assignment" role="tab">Задание</div>
        <div role="tabpanel" aria-labelledby="assignment">
          <task-statement></task-statement>
        </div><div class="monaco-editor">print(42)</div><script>
        document.querySelector('task-statement').attachShadow({mode:'open'}).innerHTML = `
          <article><p>Найдите сумму двух целых чисел.</p>
            <h3>Входные данные</h3><p>Даны a и b.</p>
            <h3>Выходные данные</h3><p>Выведите CASE i и результат.</p>
            <pre>CASE 1\\n42</pre></article>`;
        </script>''')
    assert page.locator('[role="tabpanel"]').evaluate("panel => panel.innerText") == ""
    collector = AttestationCollector(Portal(page, config))
    statement = collector.condition_panel_text()
    assert statement is not None
    assert "Выведите CASE i и результат." in statement
    assert "CASE 1\n42" in statement
    assert "print(42)" not in statement
    assert collector.last_condition_diagnostic["panels"][0]["native_length"] == 0
