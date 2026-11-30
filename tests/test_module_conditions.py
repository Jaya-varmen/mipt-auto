import pytest

from mipt_auto.errors import AppError
from mipt_auto.models import Task
from mipt_auto.module_conditions import ModuleConditionBank, ModuleConditionCollector
from mipt_auto.portal import Portal


def test_module_bank_saves_each_account_and_preserves_format_differences(tmp_path):
    path = tmp_path / "module-conditions.json"
    bank = ModuleConditionBank(path)
    first = "Найдите сумму.\nВыведите CASE i."
    second = "Найдите сумму.\nВыведите Case i."
    bank.add("python-8-9", "a", "1.3.1", "Сумма", first)
    bank.add("python-8-9", "b", "1.3.1", "Сумма", first)
    bank.add("python-8-9", "b", "1.3.2", "Сумма", second)
    assert bank.unique_count("python-8-9") == 2
    assert ModuleConditionBank(path).has("python-8-9", "a", "1.3.1")
    assert not ModuleConditionBank(path).has("python-10-11", "a", "1.3.1")
    with pytest.raises(AppError, match="уже сохранено"):
        bank.add("python-8-9", "a", "1.3.1", "Сумма", first)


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
