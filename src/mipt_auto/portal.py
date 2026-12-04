import time
import logging
import re
import random
import sys
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

from .config import Config, LocatorSpec, origin
from .errors import AppError, EditorMismatch
from .control import Cancelled, RunControl, TimingPolicy
from .models import Result, Solution, Task, normalize_title, parse_task_title


def one_visible(locator, description: str, timeout_ms=None):
    locator = locator.filter(visible=True)
    try:
        locator.first.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightTimeout:
        raise AppError(f"Не найден элемент «{description}». Проверьте открытый экран задачи.") from None
    if locator.count() != 1 or not locator.is_visible():
        raise AppError(f"Элемент «{description}» не единственный. Уточните профиль сайта.")
    return locator


def is_visible(locator) -> bool:
    locator = locator.filter(visible=True)
    count = locator.count()
    if count > 1:
        raise AppError("Маркер состояния неоднозначен. Уточните профиль сайта.")
    return count == 1 and locator.is_visible()


# Разрешаем подробности на новой строке и после знака препинания в карточке результата.
ACCEPTED_TEXT = re.compile(
    r"^\s*(?:[✓✔✅]\s*)?(?:решение\s+(?:принято|прошло\s+проверку)|задача\s+решена)"
    r"(?:\s*$|[.!](?:\s|$)|\s*\n)", re.I,
)


class Portal:
    def __init__(self, page, config: Config, notify=lambda *_: None, control: RunControl | None = None,
                 transition_pause_range: tuple[float, float] | None = None):
        self.page = page
        self.config = config
        self.notify = notify
        self.control = control
        self.transition_pause_range = transition_pause_range
        self.last_submission_trace = None

    def pause_before_transition(self):
        minimum, maximum = (self.transition_pause_range if self.transition_pause_range is not None
                            else (self.config.navigation_pause_min_seconds,
                                  self.config.navigation_pause_max_seconds))
        seconds = random.SystemRandom().uniform(minimum, maximum)
        if seconds <= 0:
            return
        self.notify("transition_delay", round(seconds, 1))
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.control:
                self.control.check()
            self.page.wait_for_timeout(min(200, max(1, (deadline - time.monotonic()) * 1000)))
        if self.control:
            self.control.check()

    def go(self, url: str):
        if self.page.url.rstrip("/") != url.rstrip("/"):
            self.pause_before_transition()
        started = time.monotonic()
        self.page.goto(url, wait_until="commit")
        self.ensure_origin()
        elapsed = time.monotonic() - started
        logging.getLogger("mipt_auto").info("navigation_seconds=%.3f", elapsed)
        self.notify("navigation", round(elapsed, 2))

    def ensure_origin(self):
        if origin(self.page.url) != self.config.portal_origin:
            raise AppError("Действие остановлено: открыта страница другого сайта.")

    def click_known_text(self, text: str) -> bool:
        """Названия взяты из PDF, но существование каждого элемента проверяется."""
        self.ensure_origin()
        expression = re.compile(r"^" + r"\s+".join(re.escape(word) for word in text.split()) + r"$", re.I)
        locator = self.page.get_by_text(expression).filter(visible=True)
        try:
            self.pause_before_transition()
            one_visible(locator, text).click()
        except (AppError, PlaywrightError):
            return False
        return True

    def navigate(self, manual_step):
        self.ensure_origin()
        if self.config.course_url:
            self.go(self.config.course_url)
        else:
            for label in ("МОЁ ОБУЧЕНИЕ", self.config.course_title, "ПЕРЕЙТИ К КУРСУ"):
                if not self.click_known_text(label):
                    manual_step(f"Откройте шаг «{label}» вручную в браузере, затем нажмите Enter: ")
                    self.ensure_origin()
        module = self.page.get_by_text(self.config.module_title, exact=True)
        try:
            one_visible(module, "модуль")
            # Повторное нажатие не должно закрывать уже раскрытый модуль.
            expanded = module.get_attribute("aria-expanded")
            scope_css = self.config.collection.get("scope_css")
            scope_open = bool(scope_css and self.page.locator(scope_css).count() == 1
                              and self.page.locator(scope_css).is_visible())
            if expanded != "true" and not scope_open:
                module.click()
        except (AppError, PlaywrightError):
            manual_step("Раскройте нужный модуль вручную, затем нажмите Enter: ")
        if not self.config.collection.get("scope_css"):
            manual_step("Проверьте, что открыт нужный курс и модуль. Enter — прочитать список задач: ")
        self.ensure_origin()

    def collect_tasks(self, expected_ids: set[str] | None = None, *, progress_ids=frozenset()) -> list[Task]:
        started = time.monotonic()
        self.ensure_origin()
        settings = self.config.collection
        scope_css = settings.get("scope_css")
        scope = one_visible(self.page.locator(scope_css), "контейнер модуля") if scope_css else self.page.locator("body")
        rows = scope.locator(settings.get("row_css") or "a")
        rows.first.wait_for(state="attached", timeout=30000)
        settle_seconds = settings.get("settle_seconds", 2.0)
        deadline = time.monotonic() + 25
        previous_signature = None
        last_change = time.monotonic()
        while True:
            if self.control:
                self.control.check()
            # Внутри раскрытого модуля ссылки темы могут быть скрыты её собственным
            # свёрнутым списком. Они остаются валидными задачами того же курса.
            records = rows.evaluate_all("""(rows, cfg) => {
          const visible = e => !!(e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
          return rows.map(row => {
            const titles = cfg.title_css ? [...row.querySelectorAll(cfg.title_css)] : [row];
            const links = cfg.link_css ? [...row.querySelectorAll(cfg.link_css)] : [row];
            if (titles.length !== 1 || links.length !== 1) return {invalid:true};
            const markers = Object.entries(cfg.statuses || {}).map(([name, css]) => ({
              name, elements:[...row.querySelectorAll(css)]
            }));
            const active = markers.filter(item => item.elements.some(visible));
            const present = markers.filter(item => item.elements.length);
            const status = active.length === 1 ? active[0].name :
              present.length === 1 ? present[0].name : 'unknown';
            return {text:titles[0].textContent, href:links[0].getAttribute('href'), status};
          });
            }""", settings)
            tasks = {}
            for record in records:
                if record.get("invalid"):
                    raise AppError("У строки задачи должно быть одно название и одна ссылка.")
                parsed = parse_task_title(record["text"])
                if not parsed:
                    continue
                href = record["href"]
                if not href or href.startswith("#"):
                    continue
                url = urljoin(self.page.url, href)
                try:
                    if origin(url) != self.config.portal_origin:
                        continue
                except AppError:
                    continue
                task_id, title = parsed
                task = Task(task_id, title, url, record["status"])
                if task_id in tasks and tasks[task_id] != task:
                    raise AppError("Один ID найден у разных задач. Уточните контейнер модуля.")
                tasks[task_id] = task
            signature = tuple((t.task_id, t.title, t.url, t.status) for t in tasks.values())
            now = time.monotonic()
            if signature != previous_signature:
                previous_signature = signature
                last_change = now
                rows.evaluate_all("""items => {
                  const last = [...items].reverse().find(e => e.getClientRects().length);
                  last?.scrollIntoView({block:'end'});
                }""")
            missing = (expected_ids or set()) - tasks.keys()
            known = {t.task_id for t in tasks.values() if t.status != "unknown"}
            if tasks and not missing and progress_ids <= known and now - last_change >= settle_seconds:
                break
            if now >= deadline:
                if missing:
                    sample = ", ".join(sorted(missing)[:5])
                    raise AppError(f"Список задач загрузился не полностью: нет {len(missing)} ID из базы решений "
                                   f"(например, {sample}). Проверьте открытый модуль курса.")
                break
            self.page.wait_for_timeout(250)
        if not tasks:
            raise AppError("Задачи не найдены. Раскройте модуль или настройте collection по диагностике.")
        elapsed = time.monotonic() - started
        logging.getLogger("mipt_auto").info("tasks_read=%d collection_seconds=%.3f", len(tasks), elapsed)
        self.notify("collected", {"count": len(tasks), "seconds": round(elapsed, 3)})
        return list(tasks.values())

    def open_task(self, task: Task):
        self.ensure_origin()
        if origin(task.url) != self.config.portal_origin:
            raise AppError("Задача относится к другому сайту.")
        self.go(task.url)
        self.ensure_origin()

    def next_task(self, task: Task):
        """Кнопка следующей задачи используется только с проверенным адресом."""
        spec = self.config.execution.get("next_task")
        if spec:
            link = LocatorSpec.parse(spec).locate(self.page).filter(visible=True)
            if link.count() == 1:
                href = link.get_attribute("href")
                if href and urljoin(self.page.url, href).rstrip("/") == task.url.rstrip("/"):
                    self.pause_before_transition()
                    link.click()
                    self.verify_task(task)
                    return
        self.open_task(task)

    def monaco_text(self, editor) -> str | None:
        """EditContext.text содержит лишь фрагмент и не является моделью Monaco."""
        value = editor.evaluate("""root => {
            const editors = globalThis.monaco?.editor?.getEditors?.() || [];
            const bound = editors.filter(e => e.getDomNode() === root || root.contains(e.getDomNode()));
            return bound.length === 1 ? bound[0].getModel()?.getValue() ?? null : null;
        }""")
        return value.replace("\r\n", "\n") if value is not None else None

    def focus_monaco(self, editor):
        lines = editor.locator(".view-lines").filter(visible=True)
        surface = lines if lines.count() == 1 else editor
        surface.click(position={"x": 40 if surface is lines else 120, "y": 12}, timeout=1500)
        # Фокус внутри Shadow DOM проверяем относительно корня самого редактора.
        focus_field = """root => {
            const doc = root.getRootNode();
            let field = doc.activeElement;
            if (!field || field === doc.body || field === doc.host || !root.contains(field)) {
                const input = root.querySelector('.native-edit-context, textarea.inputarea');
                if (input) { input.focus(); field = doc.activeElement; }
            }
            return !!field && (root.contains(field) || (
                field.matches('textarea.inputarea') && doc.querySelectorAll('.monaco-editor').length === 1));
        }"""
        deadline = time.monotonic() + 2
        while not editor.evaluate(focus_field):
            if self.control:
                self.control.check()
            if time.monotonic() >= deadline:
                raise EditorMismatch("Фокус ввода не перешёл в Monaco.")
            surface.click(position={"x": 40 if surface is lines else 120, "y": 12}, timeout=1500)
            self.page.wait_for_timeout(100)

    def monaco_selection(self, editor, action, code=None):
        """Обмен через обработчик Monaco, без системного буфера обмена."""
        self.focus_monaco(editor)
        self.page.keyboard.press("ControlOrMeta+A")
        return editor.evaluate("""(root, {action, code}) => {
            const field = root.getRootNode().activeElement;
            if (!field || !root.contains(field)) return null;
            const data = new DataTransfer();
            if (action === 'paste') data.setData('text/plain', code);
            const event = new ClipboardEvent(action, {clipboardData:data, bubbles:false, cancelable:true});
            field.dispatchEvent(event);
            if (action === 'paste') return event.defaultPrevented;
            return data.types.includes('text/plain') ? data.getData('text/plain') : null;
        }""", {"action": action, "code": code})

    def monaco_rendered_lines(self, editor) -> dict[int, str]:
        """Monaco отдаёт номер видимой строки через top/height, пробелы — как NBSP."""
        records = editor.evaluate("""root => [...root.querySelectorAll('.view-lines .view-line')]
            .map(line => {
                const top = parseFloat(line.style.top);
                const height = parseFloat(line.style.height);
                if (!Number.isFinite(top) || !height) return null;
                const index = Math.round(top / height);
                if (Math.abs(top / height - index) > 0.1) return null;
                return {index, text: line.textContent.replace(/\\u00a0/g, ' ')};
            }).filter(Boolean)""")
        return {item["index"]: item["text"] for item in records}

    def monaco_line(self, editor, index: int, expected: str | None = None) -> str | None:
        for _ in range(20):
            value = self.monaco_rendered_lines(editor).get(index)
            if value is not None and (expected is None or value == expected):
                return value
            self.page.wait_for_timeout(50)
        return self.monaco_rendered_lines(editor).get(index)

    def monaco_line_shorter(self, editor, index: int, previous_length: int) -> str | None:
        for _ in range(20):
            value = self.monaco_rendered_lines(editor).get(index)
            if value is not None and len(value) < previous_length:
                return value
            self.page.wait_for_timeout(50)
        return self.monaco_rendered_lines(editor).get(index)

    def verify_monaco_rendered(self, editor, expected_lines: list[str]):
        # После паузы фокус может оказаться вне редактора. Без фокуса PageDown
        # прокрутит страницу, и часть виртуализированных строк останется непроверенной.
        lines = editor.locator(".view-lines").filter(visible=True)
        if lines.count() == 1:
            lines.click(position={"x": 40, "y": 18}, timeout=1500)
        else:
            editor.click(position={"x": 120, "y": 24}, timeout=1500)
        self.page.keyboard.press("Meta+ArrowUp" if sys.platform == "darwin" else "Control+Home")
        self.page.wait_for_timeout(50)
        checked = set()
        for _ in range(max(5, len(expected_lines))):
            if self.control:
                self.control.check()
            for index, text in self.monaco_rendered_lines(editor).items():
                if index >= len(expected_lines) and text:
                    raise EditorMismatch("В Monaco обнаружен лишний текст после решения. Код не отправлен.")
                if 0 <= index < len(expected_lines):
                    if text != expected_lines[index]:
                        raise EditorMismatch(f"Текст Monaco отличается от решения в строке {index + 1}. Код не отправлен.")
                    checked.add(index)
            if len(checked) == len(expected_lines):
                self.page.keyboard.press("Meta+ArrowDown" if sys.platform == "darwin" else "Control+End")
                self.page.wait_for_timeout(80)
                tail = self.monaco_rendered_lines(editor)
                if tail and max(tail) == len(expected_lines) - 1:
                    return
                raise EditorMismatch("Конец кода в Monaco не совпал с решением.")
            self.page.keyboard.press("PageDown")
            self.page.wait_for_timeout(50)
        raise EditorMismatch(f"Не удалось проверить все строки Monaco ({len(checked)} из {len(expected_lines)}). Код не отправлен.")

    def fill_monaco_lines(self, editor, code: str):
        """Enter добавляет отступ автоматически; перед каждой строкой удаляем его."""
        expected = code.replace("\r\n", "\n")
        lines = expected.split("\n")
        self.clear_monaco(editor)
        model = self.monaco_text(editor)
        model_available = model is not None
        prefix = ""
        for index, line in enumerate(lines):
            if self.control:
                self.control.check()
            if index:
                self.page.keyboard.insert_text("\n")
                prefix += "\n"
                current = (self.monaco_text(editor) if model_available
                           else self.monaco_line(editor, index))
                if current is None or (model_available and not current.startswith(prefix)):
                    raise EditorMismatch(f"Редактор Monaco изменил строки перед строкой {index + 1}. Код не отправлен.")
                for _ in range(50):
                    indentation = current[len(prefix):] if model_available else current
                    if not indentation:
                        break
                    if not indentation.isspace() or "\n" in indentation:
                        raise EditorMismatch("Редактор Monaco добавил неожиданный текст. Код не отправлен.")
                    self.page.keyboard.press("Backspace")
                    updated = (self.monaco_text(editor) if model_available
                               else self.monaco_line_shorter(editor, index, len(current)))
                    if updated is None or len(updated) >= len(current):
                        raise EditorMismatch(f"Не удалось убрать автоматический отступ Monaco в строке {index + 1}. Код не отправлен.")
                    current = updated
                else:
                    raise EditorMismatch("Слишком большой автоматический отступ Monaco. Код не отправлен.")
                if model_available and current != prefix:
                    raise EditorMismatch("Не удалось очистить автоматический отступ Monaco. Код не отправлен.")
                if not model_available and self.monaco_line(editor, index, "") != "":
                    raise EditorMismatch("Не удалось очистить автоматический отступ Monaco. Код не отправлен.")
            if line:
                self.page.keyboard.insert_text(line)
                prefix += line
            model = self.monaco_text(editor)
            if (model is not None and model != prefix) or (model is None and self.monaco_line(editor, index, line) != line):
                raise EditorMismatch(f"Текст в Monaco отличается от решения после строки {index + 1}. Код не отправлен.")
        if self.monaco_text(editor) is None:
            self.verify_monaco_rendered(editor, lines)

    def clear_monaco(self, editor):
        """Полностью удаляет прежний код и дожидается пустой модели/видимой строки."""
        for _ in range(3):
            if self.control:
                self.control.check()
            self.focus_monaco(editor)
            self.page.keyboard.press("ControlOrMeta+A")
            self.page.keyboard.press("Backspace")
            for _ in range(20):
                if self.control:
                    self.control.check()
                model = self.monaco_text(editor)
                if model == "":
                    return
                if model is None:
                    rendered = self.monaco_rendered_lines(editor)
                    if rendered and set(rendered) == {0} and rendered[0] == "":
                        return
                self.page.wait_for_timeout(100)
        raise EditorMismatch("Не удалось полностью удалить прежний код из Monaco. Новый код не вводился и не отправлен.")

    def fill_editor(self, code: str):
        kind = self.config.execution["editor_kind"]
        if kind == "monaco":
            editor = one_visible(self.execution_locator("editor"), "редактор Monaco", timeout_ms=10000)
            self.notify("phase", "Вставляю решение целиком в Monaco")
            self.clear_monaco(editor)
            self.page.keyboard.insert_text(code.replace("\r\n", "\n"))
        else:
            editor = one_visible(self.execution_locator("editor"), "редактор")
            actual = editor.evaluate("e => ({tag:e.tagName.toLowerCase(), editable:e.isContentEditable})")
            if (kind == "textarea" and actual["tag"] != "textarea") or (kind == "contenteditable" and not actual["editable"]):
                raise AppError("Редактор не соответствует профилю. Отправка остановлена.")
            editor.fill(code)
            inserted = editor.input_value() if kind == "textarea" else editor.inner_text()
            matches = inserted.replace("\r\n", "\n").rstrip("\n") == code.replace("\r\n", "\n").rstrip("\n")
        if kind != "monaco" and not matches:
            raise EditorMismatch("Не удалось подтвердить полный текст в редакторе. Код не отправлен.")

    def _compare_editor(self, actual, expected):
        actual = actual.replace("\r\n", "\n")
        mismatch = actual != expected
        detail = {"source": "полный текст", "matches": not mismatch,
                  "expected_characters": len(expected), "actual_characters": len(actual),
                  "expected_lines": len(expected.splitlines()), "actual_lines": len(actual.splitlines())}
        if mismatch:
            offset = next((i for i, (a, b) in enumerate(zip(actual, expected)) if a != b),
                          min(len(actual), len(expected)))
            detail["first_difference_line"] = expected.count("\n", 0, offset) + 1
            detail["first_difference_column"] = offset - expected.rfind("\n", 0, offset)
        self.notify("editor", detail)
        if mismatch:
            raise EditorMismatch("Код в редакторе изменился после ввода. Отправка отменена.")

    def verify_editor_content(self, code: str):
        """Повторная сверка непосредственно перед отправкой, после всех задержек."""
        expected = code.replace("\r\n", "\n")
        kind = self.config.execution["editor_kind"]
        editor = one_visible(self.execution_locator("editor"), "редактор перед отправкой", timeout_ms=30000)
        if kind == "monaco":
            actual = self.monaco_text(editor)
            if actual is None:
                actual = self.monaco_selection(editor, "copy")
            if actual is not None:
                self._compare_editor(actual, expected)
            else:
                try:
                    self.verify_monaco_rendered(editor, expected.split("\n"))
                except EditorMismatch as exc:
                    self.notify("editor", {"source": "видимые строки Monaco", "matches": False, "reason": str(exc)})
                    raise
                self.notify("editor", {"source": "видимые строки Monaco", "matches": True})
            return
        actual = editor.input_value() if kind == "textarea" else editor.inner_text()
        self._compare_editor(actual, expected)

    def execution_scope(self):
        frame_css = self.config.execution.get("frame_css")
        if frame_css:
            one_visible(self.page.locator(frame_css), "iframe редактора")
            return self.page.frame_locator(frame_css)
        return self.page

    def execution_locator(self, key: str):
        if key == "start" and self.config.portal_origin == "https://edu.mipt.ru":
            return self.execution_scope().get_by_role(
                "button", name=re.compile(r"начать\s+(?:новую\s+)?попытку", re.I)
            )
        if key == "rejected" and not self.config.execution.get(key):
            # Неизвестный маркер отказа не угадываем: итог останется неподтверждённым.
            return self.execution_scope().locator(":not(*)")
        return LocatorSpec.parse(self.config.execution[key]).locate(self.execution_scope())

    def submit_button(self):
        """На платформе видимый текст кнопки может отличаться от её aria-name."""
        scope = self.execution_scope()
        host = scope.locator("web-component-trenajer")
        targets = []
        if host.count() == 1:
            targets.extend((
                host.locator('button:has-text("Проверить код"), [role="button"]:has-text("Проверить код")'),
                host.get_by_role("button", name=re.compile(r"проверить\s+код", re.I)),
                host.get_by_text("Проверить код", exact=True),
            ))
        targets.append(self.execution_locator("submit"))
        targets.append(scope.locator('button:has-text("Проверить код"), [role="button"]:has-text("Проверить код")'))
        deadline = time.monotonic() + 10
        while True:
            if self.control:
                self.control.check()
            for target in targets:
                visible = target.filter(visible=True)
                count = visible.count()
                if count == 1:
                    return visible
                if count > 1:
                    raise AppError("Найдено несколько кнопок «Проверить код». Отправка остановлена.")
            if time.monotonic() >= deadline:
                raise AppError("Не найдена видимая кнопка «Проверить код». Код не отправлен.")
            self.page.wait_for_timeout(200)

    def accepted_marker(self):
        configured = self.execution_locator("accepted").filter(visible=True)
        output_text = "el => !el.closest('pre, code, .monaco-editor, [role=log]') && !el.querySelector('pre, code, [role=log]')"
        for marker in configured.all():
            if marker.evaluate(output_text):
                return marker
        scope = self.execution_scope()
        outputs = scope.locator("[role=status], [role=alert], [id$='-content-output']")
        candidates = outputs.get_by_text(ACCEPTED_TEXT).or_(scope.locator("[role=status], [role=alert]").filter(
            has_text=ACCEPTED_TEXT)).or_(scope.locator("web-component-trenajer").get_by_text(
                "Решение принято", exact=True)).filter(visible=True)
        for marker in candidates.all():
            if marker.evaluate(output_text) and ACCEPTED_TEXT.match(marker.inner_text()):
                return marker
        return None

    def rejected_marker(self):
        if self.config.execution.get("rejected"):
            configured = self.execution_locator("rejected").filter(visible=True)
            if is_visible(configured):
                return configured
        if self.config.portal_origin == "https://edu.mipt.ru":
            output = self.execution_scope().locator("[role=tabpanel][id$='-content-output']").filter(visible=True)
            fallback = output.get_by_text("Решение не прошло проверку", exact=True).filter(visible=True)
            if is_visible(fallback):
                return fallback
        return None

    def verify_task(self, task: Task):
        self.ensure_origin()
        heading = one_visible(self.execution_locator("task_heading"), "название открытой задачи", timeout_ms=30000)
        actual = heading.inner_text()
        parsed = parse_task_title(actual)
        ordinary = parsed and parsed[0] == task.task_id and normalize_title(parsed[1]) == normalize_title(task.title)
        attestation = (task.task_id in {str(i) for i in range(1, 9)}
                       and task.title == f"Задача промежуточной аттестации {task.task_id}"
                       and normalize_title(actual) == normalize_title(task.title))
        if not (ordinary or attestation):
            raise AppError("Открытая задача не совпадает с выбранным решением.")

    def attempt_state(self, timeout_seconds=15):
        """Ждём устойчивого состояния после гидратации страницы задачи."""
        deadline = time.monotonic() + timeout_seconds
        candidate = None
        candidate_since = None
        while True:
            if self.control:
                self.control.check()
            start = self.execution_locator("start")
            editor = self.execution_locator("editor")
            start_visible = is_visible(start)
            editor_visible = is_visible(editor)
            current = "ready" if start_visible else "active" if editor_visible else None
            now = time.monotonic()
            if current != candidate:
                candidate = current
                candidate_since = now
            stable_for = 0.5 if candidate == "ready" else 2.0
            if candidate and now - candidate_since >= stable_for:
                return candidate
            if time.monotonic() >= deadline:
                raise AppError("Не удалось определить устойчивое состояние попытки. Проверьте экран задачи.")
            self.page.wait_for_timeout(150)

    def execute_one(self, task: Task, solution: Solution, store, confirm,
                    *, timing: TimingPolicy | None = None, control: RunControl | None = None) -> Result:
        control = control or RunControl()
        control.check()
        self.last_submission_trace = None
        self.config.validate()
        if not self.config.execution:
            raise AppError("Сначала настройте execution по реальной тестовой странице. Селекторы ещё неизвестны.")
        if (solution.course_key != self.config.course_key or solution.task_id != task.task_id
                or normalize_title(solution.title) != normalize_title(task.title) or not solution.code.strip()):
            raise AppError("Решение не соответствует курсу и задаче.")
        try:
            compile(solution.code, "<решение>", "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as exc:
            raise AppError(f"Ошибка синтаксиса Python в базе решений, строка {getattr(exc, 'lineno', None) or '?'}.") from None
        self.notify("phase", "Проверяю заголовок задачи")
        self.verify_task(task)
        if self.accepted_marker() or self.rejected_marker():
            raise AppError("На странице уже есть результат. Автоматическая повторная попытка не начнётся.")
        self.notify("phase", "Определяю состояние попытки")
        initial_state = self.attempt_state()
        attempt_limit = self.config.execution.get("attempt_limit_seconds", 540)
        run_id = store.begin_run(self.config.course_key, task.task_id)
        submitted = False
        try:
            if not confirm(task, solution):
                store.transition(run_id, Result.CANCELLED.value)
                return Result.CANCELLED
            # Проверяем страницу ещё раз после ожидания решения человека.
            self.verify_task(task)
            control.check()
            state = self.attempt_state(timeout_seconds=3)
            if initial_state == "active" and state != "active":
                raise AppError("Активная попытка завершилась до ввода кода. Новая попытка не начата.")
            started = time.monotonic()
            started_wall = time.time()
            def remaining():
                elapsed = max(time.monotonic() - started, time.time() - started_wall)
                fallback = attempt_limit - elapsed
                if not self.config.execution.get("timer"):
                    return fallback
                timer = one_visible(self.execution_locator("timer"), "таймер попытки").inner_text().strip()
                match = re.fullmatch(r"(\d{1,2}):(\d{2})", timer)
                if not match or int(match[2]) > 59:
                    raise AppError("Не удалось прочитать оставшееся время попытки. Код не отправлен.")
                return min(fallback, int(match[1]) * 60 + int(match[2]))

            if state == "ready":
                delay = timing.choose(attempt_limit) if timing else 0
                store.transition(run_id, "starting")
                self.notify("phase", "Нажимаю начало попытки")
                one_visible(self.execution_locator("start"), "Начать попытку").click()
                if timing:
                    self.notify("delay", round(delay, 1))
                    store.transition(run_id, "delay")
                    delay_deadline = time.monotonic() + delay
                    delay_wall_deadline = time.time() + delay
                    control.wait_until(delay_deadline, self.page, remaining=remaining,
                                       reserve_seconds=timing.reserve_seconds + timing.post_input_max_seconds + 45,
                                       wall_deadline=delay_wall_deadline)
            else:
                store.transition(run_id, "resuming")
                self.notify("phase", "Продолжаю уже открытую попытку")
            control.check()
            self.notify("phase", "Ввожу решение в редактор")
            for attempt in range(1, 4):
                self.notify("attempt", attempt)
                control.check()
                self.verify_task(task)
                if self.accepted_marker() or self.rejected_marker():
                    raise AppError("На странице уже есть результат. Отправка остановлена.")
                if attempt > 1 and self.attempt_state(timeout_seconds=8) != "active":
                    raise EditorMismatch("Попытка завершилась до повторного ввода. Код не отправлен.")
                try:
                    if attempt > 1 and self.config.execution["editor_kind"] == "monaco":
                        editor = one_visible(self.execution_locator("editor"), "редактор Monaco", timeout_ms=10000)
                        if attempt == 3 or not self.monaco_selection(editor, "paste", solution.code):
                            self.notify("phase", "Восстанавливаю решение построчно")
                            self.fill_monaco_lines(editor, solution.code)
                    else:
                        self.fill_editor(solution.code)
                    self.verify_editor_content(solution.code)
                    post_delay = timing.choose_post_input() if timing else 0
                    if post_delay > 0:
                        self.notify("post_delay", round(post_delay, 1))
                        store.transition(run_id, "post_delay")
                        control.wait_until(time.monotonic() + post_delay, self.page,
                                           remaining=remaining if state == "ready" or self.config.execution.get("timer") else None,
                                           reserve_seconds=timing.reserve_seconds,
                                           wall_deadline=time.time() + post_delay)
                    submit_button = self.submit_button()
                    self.verify_task(task)
                    if self.accepted_marker() or self.rejected_marker():
                        raise AppError("На странице уже есть результат. Отправка остановлена.")
                    self.notify("phase", "Сверяю весь код перед отправкой")
                    self.verify_editor_content(solution.code)
                    if not submit_button.is_enabled():
                        raise EditorMismatch("Кнопка проверки недоступна.")
                    break
                except Cancelled:
                    raise
                except (AppError, PlaywrightError) as exc:
                    control.check()
                    reason = str(exc) if isinstance(exc, AppError) else "Редактор браузера недоступен."
                    if self.page.is_closed() or attempt == 3:
                        raise EditorMismatch(f"Ввод не подтверждён ({attempt}/3). {reason} Код не отправлен.") from exc
                    self.notify("phase", f"{reason} Повторяю ввод ({attempt + 1}/3).")
            trace = {"click_event_seen": None, "same_origin_requests": {}, "same_origin_responses": {}}
            self.last_submission_trace = trace

            def record_request(request):
                try:
                    if origin(request.url) == self.config.portal_origin:
                        trace["same_origin_requests"][request.method] = trace["same_origin_requests"].get(request.method, 0) + 1
                except AppError:
                    pass

            def record_response(response):
                try:
                    if origin(response.url) == self.config.portal_origin:
                        key = str(response.status)
                        trace["same_origin_responses"][key] = trace["same_origin_responses"].get(key, 0) + 1
                except AppError:
                    pass

            submit_button.evaluate("""el => {
                window.__miptSubmitClickSeen = false;
                el.addEventListener('click', () => {window.__miptSubmitClickSeen = true;}, {once: true});
            }""")
            self.page.on("request", record_request)
            self.page.on("response", record_response)
            store.transition(run_id, "submitting")
            control.check()
            self.notify("submission", {"click_attempted": True, "click_event_seen": None})
            submitted = True  # Даже ошибка click не доказывает, что отправки не было.
            try:
                try:
                    submit_button.click()
                    store.transition(run_id, "waiting")
                    result = self.wait_result(task, control)
                except Cancelled:
                    raise
                except (AppError, PlaywrightError) as exc:
                    trace["error_type"] = type(exc).__name__
                    from .run_diagnostics import clean
                    trace["error"] = clean(str(exc).split("Call log:")[0], 500)
                    result = Result.UNKNOWN
                if result in {Result.UNKNOWN, Result.TIMEOUT} and self.course_confirms_completion(task, control):
                    result = Result.ACCEPTED
            finally:
                if trace["click_event_seen"] is None:
                    try:
                        trace["click_event_seen"] = self.page.evaluate("window.__miptSubmitClickSeen === true")
                    except PlaywrightError:
                        pass
                self.notify("submission", {"click_attempted": True, **trace})
                self.page.remove_listener("request", record_request)
                self.page.remove_listener("response", record_response)
            store.transition(run_id, result.value)
            return result
        except Cancelled:
            store.transition(run_id, Result.UNKNOWN.value if submitted else Result.CANCELLED.value)
            raise
        except BaseException:
            store.transition(run_id, Result.UNKNOWN.value if submitted else Result.INTERRUPTED.value)
            raise

    def course_confirms_completion(self, task, control):
        """Сверяем отметку выполнения по ссылке именно этой задачи в программе курса."""
        marker = self.config.collection.get("statuses", {}).get("completed")
        if not marker or not self.config.course_url or self.page.is_closed():
            return False
        self.notify("phase", "Сверяю выполнение задачи в программе курса")
        course = None
        try:
            control.check()
            course = self.page.context.new_page()
            course.goto(self.config.course_url, wait_until="domcontentloaded", timeout=15000)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                control.check()
                if course.url.rstrip("/") != self.config.course_url.rstrip("/"):
                    return False
                scope = course.locator(self.config.collection.get("scope_css") or "body")
                # ПА находится в отдельном разделе за пределами обычного модуля.
                if task.task_id.isdigit():
                    scope = course.locator("body")
                rows = scope.locator("a[href]" if task.task_id.isdigit() else self.config.collection.get("row_css") or "a")
                complete = rows.evaluate_all(r"""(rows, cfg) => {
                    const path = url => url.replace(/\/$/, '');
                    const matches = rows.filter(row => {
                        const link = row.matches('a[href]') ? row : row.querySelector('a[href]');
                        return link && path(link.href) === path(cfg.url);
                    });
                    return matches.length === 1 && !!matches[0].querySelector(cfg.marker)
                        && !(cfg.pending && matches[0].querySelector(cfg.pending));
                }""", {"url": task.url, "marker": marker,
                       "pending": self.config.collection.get("statuses", {}).get("incomplete")})
                if complete:
                    self.notify("log", f"{task.task_id}: выполнение подтверждено отметкой в программе курса.")
                    return True
                course.wait_for_timeout(300)
        except PlaywrightError:
            pass
        finally:
            if course and not course.is_closed():
                course.close()
        return False

    def wait_result(self, task: Task, control: RunControl | None = None) -> Result:
        deadline = time.monotonic() + self.config.result_timeout_ms / 1000
        while time.monotonic() < deadline:
            if control:
                control.check()
            self.verify_task(task)
            accepted = self.accepted_marker()
            rejected = self.rejected_marker()
            good, bad = accepted is not None, rejected is not None
            if good and bad:
                return Result.UNKNOWN
            if good:
                # Цвет сам по себе не является доказательством принятия.
                return Result.ACCEPTED if ACCEPTED_TEXT.match(accepted.inner_text()) else Result.UNKNOWN
            if bad:
                return Result.REJECTED
            self.page.wait_for_timeout(100)
        return Result.TIMEOUT

