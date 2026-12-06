"""Полная отправка через настоящий Monaco с недоступной извне моделью."""
import json
import mimetypes
import os
from pathlib import Path

import pytest

from mipt_auto.browser import account_session
from mipt_auto.models import Result, Solution, Task
from mipt_auto.portal import Portal
from mipt_auto.storage import Store


@pytest.fixture
def editor_session(browser, config):
    assets_path = os.environ.get("MIPT_MONACO_ASSETS")
    if not assets_path:
        pytest.skip("Для проверки нужен каталог Monaco min/vs")
    assets = Path(assets_path).resolve(strict=True)
    config.execution.update(editor_kind="monaco", editor={"css": ".monaco-editor"})
    with account_session(browser, config) as (_, page):
        def serve_asset(route):
            path = (assets / route.request.url.split("/vs/", 1)[1].split("?")[0]).resolve()
            if path.is_relative_to(assets) and path.is_file():
                mime = "application/javascript" if path.suffix == ".js" else mimetypes.guess_type(path)[0]
                route.fulfill(path=path, content_type=mime or "application/octet-stream")
            else:
                route.abort()

        page.route("**/vs/**", serve_asset)
        page.route("**/task/*", lambda route: route.fulfill(body=EDITOR_HTML, content_type="text/html; charset=utf-8"))
        yield page


EDITOR_HTML = r"""<h1></h1><div id="host" style="position:relative;width:650px;height:250px;overflow:hidden"></div>
    <button id="check">Проверить код</button><div role="status"></div>
    <script src="/vs/loader.js"></script><script>
    require.config({paths:{vs:'/vs'}});
    require(['vs/editor/editor.main'], () => {
      const shadow = document.querySelector('#host').attachShadow({mode:'open'});
      const body = document.createElement('div');
      body.style.cssText = 'height:250px;width:650px';
      shadow.append(body);
      const ed = monaco.editor.create(body, {value:'old code', editContext:true});
      ed.getModel().setEOL(monaco.editor.EndOfLineSequence.CRLF);
      window.monaco = undefined;
      window.pastes = 0;
      body.addEventListener('paste', () => window.pastes++, true);
      window.dropped = 0;
      window.bulkChanges = [];
      window.firstLines = [];
      ed.onDidChangeModelContent(event => {
        for (const change of event.changes) {
          if (change.text.trim() && /[\r\n]/.test(change.text.trim())) window.bulkChanges.push(change.text);
        }
        window.firstLines.push(ed.getModel().getLineContent(1));
        if (window.dropped < window.dropCount && ed.getValue() === window.expected) {
          window.dropped++;
          queueMicrotask(() => ed.executeEdits('test-drop', [{range:ed.getModel().getFullModelRange(), text:''}]));
        }
      });
      window.sent = [];
      document.querySelector('#check').onclick = () => {
        window.selectedOnSubmit = !ed.getSelection().isEmpty();
        window.sent.push(ed.getValue());
        document.querySelector('[role=status]').innerText = 'Решение принято! Все тесты пройдены.';
      };
    });</script>"""


def run_editor_task(page, config, store, solution, drop_count=0):
    config.course_key = solution.course_key
    task = Task(solution.task_id, solution.title, config.base_url + "/task/" + solution.task_id)
    expected = solution.code.replace("\n", "\r\n")
    page.goto(task.url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_function("window.sent !== undefined", timeout=30000)
    page.evaluate("""([title, code, dropCount]) => {
        document.querySelector('h1').textContent = title;
        window.expected = code;
        window.dropCount = dropCount;
    }""", [f"Задача {task.task_id}. {task.title}", expected, drop_count])
    assert page.evaluate("async () => (await navigator.permissions.query({name:'clipboard-read'})).state") == "denied"
    assert page.evaluate("async () => { try { await navigator.clipboard.readText(); } catch(e) { return e.name; } }") == "NotAllowedError"
    portal = Portal(page, config)
    result = portal.execute_one(task, solution, store, lambda *_: True)
    assert result == Result.ACCEPTED, (portal.last_submission_trace, page.evaluate("window.sent"))
    assert store.was_accepted(config.course_key, task.task_id)
    assert page.evaluate("window.dropped") == drop_count
    assert page.evaluate("window.sent") == [expected]
    assert page.evaluate("window.pastes") == 0
    assert page.evaluate("window.bulkChanges") == []
    assert page.evaluate("window.selectedOnSubmit") is False
    assert solution.code.splitlines()[0] in page.evaluate("window.firstLines")


def solutions(course):
    path = Path(__file__).parents[1] / f"src/mipt_auto/resources/solutions-{course}.json"
    return {row["task_id"]: Solution(**row) for row in json.loads(path.read_text(encoding="utf-8"))}


@pytest.mark.browser
@pytest.mark.parametrize("drop_count", [1, 2])
def test_windows_editor_recovers_lost_input_for_119(editor_session, config, tmp_path, drop_count):
    with Store(tmp_path) as store:
        run_editor_task(editor_session, config, store, solutions("10-11")["1.1.9"], drop_count)


@pytest.mark.browser
def test_windows_editor_first_four_without_shared_clipboard(editor_session, config, tmp_path):
    library = solutions("8-9")
    with Store(tmp_path) as store:
        for task_id in ("1.1.1", "1.1.2", "1.1.3", "1.1.4"):
            run_editor_task(editor_session, config, store, library[task_id])


@pytest.mark.browser
@pytest.mark.parametrize("course", ["8-9", "10-11"])
def test_windows_editor_last_task_submits_line_by_line(editor_session, config, tmp_path, course):
    with Store(tmp_path) as store:
        run_editor_task(editor_session, config, store, solutions(course)["1.6.15"])


@pytest.mark.browser
def test_windows_editor_preserves_tabs_blank_lines_and_long_strings(editor_session, config, tmp_path):
    code = "for i in range(2):\n\tprint('" + "x" * 170 + "')\n\nprint('готово')\n"
    with Store(tmp_path) as store:
        run_editor_task(editor_session, config, store, Solution("demo", "1.1.1", "Отступы", code))
