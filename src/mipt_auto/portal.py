import time
import logging
import re
import random
import sys
from urllib.parse import urljoin, urlsplit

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

# В карточке перед заголовком могут идти статус, процент или скрытый текст для диктора.
MODULE_HEADING = re.compile(r"модуль[\s\u200b]*№?[\s\u200b]*(?:2|II)(?=$|[\s.:\u200b,–—-])", re.I)
TOPIC_HEADING = re.compile(r"тема\s+(2\.\d+)(?!\d)", re.I)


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

        if self.config.is_python_course:
            self.open_module()
            return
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

    @staticmethod
    def module_section(page):
        """Ограничиваем ссылки карточкой заголовка или её раскрываемой панелью."""
        summary = page.locator("details > summary").filter(has_text=MODULE_HEADING, visible=True)
        if summary.count():
            return summary.locator("..")
        title = page.get_by_text(MODULE_HEADING).filter(visible=True)
        toggle = title.locator("xpath=ancestor-or-self::*[@aria-controls][1]")
        if toggle.count() == 1:
            panel = toggle.get_attribute("aria-controls")
            if panel and re.fullmatch(r"[\w.:-]+", panel):
                return page.locator(f'[id="{panel}"]')
        # У карточек без details ищем ближайший общий блок заголовка и ссылок.
        return title.locator(
            "xpath=ancestor::*[self::div or self::section or self::article]"
            "[.//a[@href][contains(., '2.')]][1]"
        )

    def open_module(self):
        self.ensure_origin()
        self.notify("phase", "Ищу заголовок модуля 2")
        titles = self.page.get_by_text(MODULE_HEADING).filter(visible=True)
        try:
            titles.first.wait_for(state="visible", timeout=min(self.config.navigation_timeout_ms, 12000))
        except PlaywrightTimeout:
            raise AppError("На странице курса не найден заголовок «Модуль 2».") from None
        if titles.count() != 1:
            # В боковом меню может повторяться название основной карточки.
            titles = self.page.locator("details > summary").filter(has_text=MODULE_HEADING, visible=True)
            if titles.count() != 1:
                raise AppError("На странице несколько заголовков «Модуль 2».")
        title = titles
        summary = title.locator("xpath=ancestor-or-self::summary[parent::details][1]")
        if summary.count() == 1:
            section = summary.locator("..")
            if section.get_attribute("open") is None:
                self.notify("phase", "Раскрываю модуль 2")
                opened = section.and_(self.page.locator("details[open]"))
                try:
                    title.click(timeout=4000)
                    opened.wait_for(state="attached", timeout=1000)
                except PlaywrightTimeout:
                    if section.get_attribute("open") is None:
                        summary.press("Enter", timeout=2000)
                    try:
                        opened.wait_for(state="attached", timeout=1500)
                    except PlaywrightTimeout:
                        raise AppError("Заголовок модуля 2 найден, но карточка осталась закрытой.") from None
        else:
            toggle = title.locator("xpath=ancestor-or-self::*[@aria-expanded][1]")
            expanded = toggle.get_attribute("aria-expanded") if toggle.count() == 1 else None
            section = self.module_section(self.page)
            if expanded == "false" or (expanded is None and not section.locator("a[href]:visible").count()):
                self.notify("phase", "Раскрываю модуль 2")
                title.click(timeout=4000)
        self.ensure_origin()
        self.notify("phase", "Читаю темы и задачи модуля 2")

    def collect_tasks(self, expected_ids: set[str] | None = None, *, progress_ids=frozenset(),
                      manual=False) -> list[Task]:
        started = time.monotonic()
        self.ensure_origin()
        settings = self.config.collection
        if self.config.is_python_course:
            if manual:
                course_path = urlsplit(self.config.course_url).path.rstrip("/")
                if not course_path or urlsplit(self.page.url).path.rstrip("/") != course_path:
                    raise AppError("Откройте программу выбранного курса в этом же окне.")
            section = self.module_section(self.page)
            if manual and section.count() != 1:
                # После ручного раскрытия допускаем другой вид карточки. Проверяем
                # адрес курса, номер каждой задачи и принадлежность ссылки курсу.
                scope = self.page.locator("body")
                if not scope.locator("a[href]:visible").filter(has_text=re.compile(r"задача\s+2\.\d+\.", re.I)).count():
                    raise AppError("Раскройте тему второго модуля, чтобы были видны ссылки на задачи.")
            else:
                scope = one_visible(section, "список тем модуля 2")
            rows = scope.locator("a[href]")
        else:
            scope_css = settings.get("scope_css")
            scope = one_visible(self.page.locator(scope_css), "контейнер модуля") if scope_css else self.page.locator("body")
            rows = scope.locator(settings.get("row_css") or "a")
            rows.first.wait_for(state="attached", timeout=30000)
        settle_seconds = settings.get("settle_seconds", 2.0)
        deadline = time.monotonic() + 25
        previous_signature = None
        last_change = time.monotonic()
        visited_topics = set()
        listed_topics = set()
        while True:
            if self.control:
                self.control.check()
            if self.config.is_python_course:
                # У части тем ссылки загружаются только после раскрытия.
                topics = scope.locator("details > summary").filter(has_text=TOPIC_HEADING)
                for index, name in enumerate(topics.all_text_contents()):
                    if name in visited_topics:
                        continue
                    topic = topics.nth(index)
                    if not topic.is_visible():
                        continue
                    if topic.locator("..").get_attribute("open") is None:
                        heading = topic.get_by_text(TOPIC_HEADING).filter(visible=True)
                        (heading if heading.count() == 1 else topic).click(timeout=4000)
                    topic_id = TOPIC_HEADING.search(name)
                    if topic_id:
                        listed_topics.add(topic_id[1])
                    visited_topics.add(name)
                    last_change = time.monotonic()
            # Внутри раскрытого модуля ссылки темы могут быть скрыты её собственным
            # свёрнутым списком. Они остаются валидными задачами того же курса.
            records = rows.evaluate_all(r"""(rows, {cfg, course}) => {
          const visible = e => !!(e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
          return rows.map(row => {
            let titles = cfg.title_css ? [...row.querySelectorAll(cfg.title_css)] : [row];
            if (course) {
                const title = titles.find(el => /^\s*Задача\s+\d+\./i.test(el.textContent));
                titles = [title || row];
            }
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
            }""", {"cfg": settings, "course": self.config.is_python_course})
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
                if self.config.is_python_course:
                    if not task_id.startswith("2."):
                        continue
                    if self.config.course_url and not url.startswith(self.config.course_url.rstrip("/") + "/"):
                        raise AppError(f"Ссылка задачи {task_id} ведёт за пределы выбранного курса.")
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
            empty_topics = listed_topics - {key.rsplit(".", 1)[0] for key in tasks}
            known = {t.task_id for t in tasks.values() if t.status != "unknown"}
            if tasks and not missing and not empty_topics and progress_ids <= known and now - last_change >= settle_seconds:
                break
            if now >= deadline:
                if missing:
                    sample = ", ".join(sorted(missing)[:5])
                    raise AppError(f"Список задач загрузился не полностью: нет {len(missing)} ожидаемых ID "
                                   f"(например, {sample}). Проверьте открытый модуль курса.")
                if empty_topics:
                    self.notify("log", "Темы без доступных ссылок на задачи: " + ", ".join(sorted(empty_topics)))
                break
            self.page.wait_for_timeout(250)
        if not tasks:
            if self.config.is_python_course:
                raise AppError("В модуле 2 не найдены задачи вида 2.1.1. Проверьте доступ к темам и нумерацию на сайте.")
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
        # Фокус внутри Shadow DOM проверяем относительно корня самого редактора.
        focus_field = """root => {
            const doc = root.getRootNode();
            let field = doc.activeElement;
            if (!field || field === doc.body || field === doc.host || !root.contains(field)) {
                const input = root.querySelector('.native-edit-context, textarea.inputarea, [role="textbox"]');
                if (input) { input.focus({preventScroll:true}); field = doc.activeElement; }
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

    def monaco_caret_line(self, editor):
        """При пустом выделении Monaco может вернуть строку с исходными табами и пробелами."""
        return editor.evaluate(r"""root => {
            const field = root.getRootNode().activeElement;
            const number = Number(root.querySelector('.active-line-number')?.textContent);
            if (!root.contains(field) || !Number.isInteger(number) || number < 1) return null;
            const data = new DataTransfer();
            field.dispatchEvent(new ClipboardEvent('copy', {clipboardData:data, cancelable:true}));
            const meta = data.getData('vscode-editor-data');
            const line = data.getData('text/plain').replace(/\r\n/g, '\n');
            if (!meta || !JSON.parse(meta).isFromEmptySelection || !/^[^\n]*\n$/.test(line)) return null;
            return [number - 1, line.slice(0, -1)];
        }""")

    def monaco_line(self, editor, index, expected=None, *, shorter_than=None):
        for _ in range(20):
            if self.control:
                self.control.check()
            caret = self.monaco_caret_line(editor)
            if caret is None:
                value = self.monaco_rendered_lines(editor).get(index)
            else:
                value = caret[1] if caret[0] == index else None
            if (value is not None and (expected is None or value == expected)
                    and (shorter_than is None or len(value) < shorter_than)):
                return value
            self.page.wait_for_timeout(50)
        return value

    def verify_monaco_rendered(self, editor, expected_lines: list[str]):
        self.focus_monaco(editor)
        end = "Meta+ArrowDown" if sys.platform == "darwin" else "Control+End"
        self.page.keyboard.press(end)
        self.page.wait_for_timeout(50)
        caret = self.monaco_caret_line(editor)
        if caret is not None:
            try:
                if caret[0] != len(expected_lines) - 1:
                    raise EditorMismatch("Число строк в Monaco отличается от решения. Код не отправлен.")
                for index in reversed(range(len(expected_lines))):
                    deadline = time.monotonic() + 3
                    while caret and caret[0] > index and time.monotonic() < deadline:
                        if self.control:
                            self.control.check()
                        self.page.keyboard.press("ArrowUp")
                        self.page.wait_for_timeout(35)
                        caret = self.monaco_caret_line(editor)
                    if caret != [index, expected_lines[index]]:
                        raise EditorMismatch(f"Текст Monaco отличается в строке {index + 1}. Код не отправлен.")
            finally:
                self.page.keyboard.press(end)
            return
        # Редакторы без команды чтения строки проверяем по видимой разметке.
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
        """Сохраняем совпавшую часть автоотступа и вводим остаток строки из базы."""
        expected = code.replace("\r\n", "\n")
        lines = expected.split("\n")
        self.clear_monaco(editor)
        model_available = self.monaco_text(editor) is not None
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
                    if indentation and (not indentation.isspace() or "\n" in indentation):
                        raise EditorMismatch("Редактор Monaco добавил неожиданный текст. Код не отправлен.")
                    if line.startswith(indentation):
                        break
                    self.page.keyboard.press("Backspace")
                    updated = (self.monaco_text(editor) if model_available
                               else self.monaco_line(editor, index, shorter_than=len(current)))
                    if updated is None or len(updated) >= len(current):
                        raise EditorMismatch(f"Не удалось убрать автоматический отступ Monaco в строке {index + 1}. Код не отправлен.")
                    current = updated
                else:
                    raise EditorMismatch("Слишком большой автоматический отступ Monaco. Код не отправлен.")
            else:
                indentation = ""
            remainder = line[len(indentation):]
            if remainder:
                self.page.keyboard.insert_text(remainder)
            prefix += line
            if model_available:
                matches = self.monaco_text(editor) == prefix
            else:
                matches = self.monaco_line(editor, index, line) == line
            if not matches:
                raise EditorMismatch(f"Текст в Monaco отличается от решения после строки {index + 1}. Код не отправлен.")

    def clear_monaco(self, editor):
        """Полностью удаляет прежний код и дожидается пустой модели/видимой строки."""
        for _ in range(3):
            if self.control:
                self.control.check()
            self.focus_monaco(editor)
            if self.monaco_text(editor) == "":
                return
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
        self.notify("phase", "Ввожу решение построчно")
        if kind == "monaco":
            editor = one_visible(self.execution_locator("editor"), "редактор Monaco", timeout_ms=10000)
            self.fill_monaco_lines(editor, code)
            return
        editor = one_visible(self.execution_locator("editor"), "редактор")
        actual = editor.evaluate("e => ({tag:e.tagName.toLowerCase(), editable:e.isContentEditable})")
        if (kind == "textarea" and actual["tag"] != "textarea") or (kind == "contenteditable" and not actual["editable"]):
            raise AppError("Редактор не соответствует профилю. Отправка остановлена.")
        editor.fill("")
        editor.focus()
        for index, line in enumerate(code.replace("\r\n", "\n").split("\n")):
            if self.control:
                self.control.check()
            if kind == "contenteditable":
                # Нативный Enter в rich-text поле создаёт div/br и пробелы NBSP.
                # В режиме кода каждая строка должна содержать точные символы решения.
                editor.evaluate("""(el, row) => {
                    if (row.first) {
                        el.replaceChildren();
                        el.style.whiteSpace = 'pre-wrap';
                    }
                    el.append(document.createTextNode(row.text));
                    el.ownerDocument.getSelection().collapse(el, el.childNodes.length);
                    el.dispatchEvent(new InputEvent('input', {bubbles:true, composed:true,
                        inputType:'insertText', data:row.text}));
                }""", {"first": index == 0, "text": ("\n" if index else "") + line})
                continue
            if index:
                self.page.keyboard.insert_text("\n")
            if line:
                self.page.keyboard.insert_text(line)

    def verify_editor_content(self, code: str):
        """Повторная сверка непосредственно перед отправкой, после всех задержек."""
        expected = code.replace("\r\n", "\n")
        kind = self.config.execution["editor_kind"]
        editor = one_visible(self.execution_locator("editor"), "редактор перед отправкой", timeout_ms=30000)
        if kind == "monaco":
            actual = self.monaco_text(editor)
            if actual is not None:
                if actual.replace("\r\n", "\n") != expected:
                    raise EditorMismatch("Код в Monaco изменился после ввода. Отправка отменена.")
            else:
                self.verify_monaco_rendered(editor, expected.split("\n"))
            return
        actual = editor.input_value() if kind == "textarea" else editor.inner_text()
        if actual.replace("\r\n", "\n") != expected:
            raise EditorMismatch("Код в редакторе изменился после ввода. Отправка отменена.")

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
            def editor_step(action, attempt):
                try:
                    action(solution.code)
                    return True
                except Cancelled:
                    raise
                except (AppError, PlaywrightError) as exc:
                    control.check()
                    reason = str(exc) if isinstance(exc, AppError) else "Редактор браузера недоступен."
                    if self.page.is_closed() or attempt == 3:
                        raise EditorMismatch(f"Ввод не подтверждён ({attempt}/3). {reason} Код не отправлен.") from exc
                    self.notify("phase", f"{reason} Повторяю ввод ({attempt + 1}/3).")
                    return False

            for attempt in range(1, 4):
                control.check()
                self.verify_task(task)
                if self.accepted_marker() or self.rejected_marker():
                    raise AppError("На странице уже есть результат. Отправка остановлена.")
                if attempt > 1 and self.attempt_state(timeout_seconds=8) != "active":
                    raise EditorMismatch("Попытка завершилась до повторного ввода. Код не отправлен.")
                if not editor_step(self.fill_editor, attempt):
                    continue
                post_delay = timing.choose_post_input() if timing else 0
                if post_delay > 0:
                    self.notify("post_delay", round(post_delay, 1))
                    store.transition(run_id, "post_delay")
                    control.wait_until(time.monotonic() + post_delay, self.page,
                                       remaining=remaining if state == "ready" or self.config.execution.get("timer") else None,
                                       reserve_seconds=timing.reserve_seconds,
                                       wall_deadline=time.time() + post_delay)
                submit_button = self.submit_button()
                if not submit_button.is_enabled():
                    if not editor_step(self.verify_editor_content, attempt):
                        continue
                    self.notify("phase", "Ожидаю готовности кнопки «Проверить код»")
                    deadline = time.monotonic() + 10
                    while not submit_button.is_enabled():
                        control.check()
                        if time.monotonic() >= deadline:
                            raise AppError("Кнопка «Проверить код» осталась недоступной. Код оставлен в редакторе.")
                        self.page.wait_for_timeout(150)
                self.verify_task(task)
                if self.accepted_marker() or self.rejected_marker():
                    raise AppError("На странице уже есть результат. Отправка остановлена.")
                self.notify("phase", "Сверяю весь код перед отправкой")
                if editor_step(self.verify_editor_content, attempt):
                    break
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
            submitted = True  # Даже ошибка click не доказывает, что отправки не было.
            try:
                try:
                    submit_button.click()
                    store.transition(run_id, "waiting")
                    result = self.wait_result(task, control)
                except Cancelled:
                    raise
                except (AppError, PlaywrightError):
                    result = Result.UNKNOWN
                if result in {Result.UNKNOWN, Result.TIMEOUT} and self.course_confirms_completion(task, control):
                    result = Result.ACCEPTED
            finally:
                if trace["click_event_seen"] is None:
                    try:
                        trace["click_event_seen"] = self.page.evaluate("window.__miptSubmitClickSeen === true")
                    except PlaywrightError:
                        pass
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
                scope = (self.module_section(course) if self.config.is_python_course
                         else course.locator(self.config.collection.get("scope_css") or "body"))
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

