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
    bank.add("python-8-9", "a", "1.3.1", "Сумма", first)
    bank.add("python-8-9", "b", "1.3.2", "Сумма", second)
    assert bank.task_count("python-8-9") == 2
    assert ModuleConditionBank(path).has("python-8-9", "1.3.1")
    assert not ModuleConditionBank(path).has("python-10-11", "1.3.1")
    with pytest.raises(AppError, match="уже сохранено"):
        bank.add("python-8-9", "b", "1.3.1", "Сумма", first)


def test_module_bank_migrates_legacy_by_course_without_changing_original(tmp_path):
    legacy_path = tmp_path / "module-conditions.json"
    legacy = ModuleConditionBank(legacy_path)
    legacy.add("python-10-11", "a", "1.1.1", "Первая", "Условие первой задачи.")
    legacy.add("python-8-9", "a", "1.1.1", "Другая", "Другое условие задачи.")
    legacy.records.append(legacy.records[0].copy())
    legacy._save()
    original = legacy_path.read_bytes()

    older = ModuleConditionBank.for_course(tmp_path, "python-10-11")
    younger = ModuleConditionBank.for_course(tmp_path, "python-8-9")
    assert older.task_count("python-10-11") == 1
    assert len(older.records) == 2  # Старые повторы не теряются при переносе.
    assert younger.task_count("python-8-9") == 1
    assert len(younger.records) == 1
    assert legacy_path.read_bytes() == original
    older.add("python-10-11", "b", "1.1.2", "Вторая", "Условие второй задачи.")
    assert ModuleConditionBank.for_course(tmp_path, "python-10-11").task_count("python-10-11") == 2
    assert ModuleConditionBank.for_course(tmp_path, "python-8-9").task_count("python-8-9") == 1
    with pytest.raises(AppError, match="уже сохранено"):
        older.add("python-10-11", "b", "1.1.1", "Первая", "Условие первой задачи.")


def test_module_bank_does_not_overwrite_invalid_file(tmp_path):
    path = tmp_path / "module-conditions.json"
    path.write_text("broken", encoding="utf-8")
    with pytest.raises(AppError, match="не изменён"):
        ModuleConditionBank(path)
    assert path.read_text(encoding="utf-8") == "broken"


@pytest.mark.browser
def test_module_collector_reads_existing_attempt_without_submitting(page, config):
    page.goto(config.base_url)
    task = Task("1.3.1", "Сумма", config.base_url + "/task/1")
    page.route("**/task/1", lambda route: route.fulfill(body='''
        <meta charset="utf-8"><h2>Задача 1.3.1. Сумма</h2>
        <div role="tabpanel"><p>Найдите сумму двух целых чисел.</p>
          <h3>Входные данные</h3><p>Числа a и b.</p>
          <h3>Выходные данные</h3><p>Выведите CASE i, затем сумму.</p></div>
        <button id="submit" onclick="window.submissions++">Проверить код</button>
        <script>window.submissions = 0</script>''', content_type="text/html"))
    config.execution["task_heading"] = {"css": "h2"}
    page.goto(task.url)
    assert page.locator("h2").inner_text() == "Задача 1.3.1. Сумма"
    collector = ModuleConditionCollector(Portal(page, config))
    statement = collector.collect_one(task)
    assert "Выведите CASE i, затем сумму." in statement
    assert page.evaluate("window.submissions") == 0
