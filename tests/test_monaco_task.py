"""Интеграция с версией Monaco, которую устанавливает проверка Windows."""
import json
import mimetypes
import os
from pathlib import Path

import pytest

from mipt_auto.models import Result, Solution, Task
from mipt_auto.portal import Portal
from mipt_auto.storage import Store


@pytest.mark.browser
@pytest.mark.parametrize("drop_count", [1, 3])
def test_windows_editor_recovers_empty_paste_for_119(page, config, tmp_path, drop_count):
    assets_path = os.environ.get("MIPT_MONACO_ASSETS")
    if not assets_path:
        pytest.skip("Для проверки нужен каталог Monaco min/vs")
    assets = Path(assets_path).resolve(strict=True)
    solution_file = Path(__file__).parents[1] / "src/mipt_auto/resources/solutions-10-11.json"
    solution = Solution(**next(row for row in json.loads(solution_file.read_text(encoding="utf-8"))
                               if row["task_id"] == "1.1.9"))
    task = Task(solution.task_id, solution.title, config.base_url + "/task/1.1.9")
    config.course_key = solution.course_key
    config.execution.update(editor_kind="monaco", editor={"css": ".monaco-editor"})
    html = """<h1></h1><div id="body" style="height:250px;width:650px"></div>
        <button id="check">Проверить код</button><div role="status"></div>
        <script src="/vs/loader.js"></script><script>
        require.config({paths:{vs:'/vs'}});
        require(['vs/editor/editor.main'], () => {
          const ed = monaco.editor.create(document.querySelector('#body'), {value:'', editContext:true});
          ed.getModel().setEOL(monaco.editor.EndOfLineSequence.CRLF);
          window.monaco = undefined;
          window.writes = 0;
          document.addEventListener('paste', e => {
            if (++window.writes <= window.dropCount) { e.preventDefault(); e.stopImmediatePropagation(); }
          }, true);
          window.sent = [];
          document.querySelector('#check').onclick = () => {
            window.sent.push(ed.getValue());
            document.querySelector('[role=status]').innerText = 'Решение принято! Все тесты пройдены.';
          };
        });</script>"""

    def serve_asset(route):
        path = (assets / route.request.url.split("/vs/", 1)[1].split("?")[0]).resolve()
        if path.is_relative_to(assets) and path.is_file():
            mime = "application/javascript" if path.suffix == ".js" else mimetypes.guess_type(path)[0]
            route.fulfill(path=path, content_type=mime or "application/octet-stream")
        else:
            route.abort()

    page.route("**/vs/**", serve_asset)
    page.route(task.url, lambda route: route.fulfill(body=html, content_type="text/html; charset=utf-8"))
    page.add_init_script(f"window.dropCount = {drop_count}")
    page.goto(task.url, wait_until="domcontentloaded", timeout=30000)
    page.locator("h1").evaluate("(el, title) => el.textContent = title", f"Задача {task.task_id}. {task.title}")
    page.wait_for_function("window.sent !== undefined", timeout=30000)
    with Store(tmp_path) as store:
        result = Portal(page, config).execute_one(task, solution, store, lambda *_: True)
        assert result == Result.ACCEPTED
        assert store.was_accepted(config.course_key, task.task_id)
    assert page.evaluate("window.writes") == 2
    assert page.evaluate("window.sent") == [solution.code.replace("\n", "\r\n")]
