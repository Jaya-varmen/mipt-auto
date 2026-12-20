"""Вход в edu.mipt.ru через Университет 20.35 и Leader ID."""
import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from .control import Cancelled
from .errors import AppError


LEADER_HOSTS = {"leader-id.ru", "www.leader-id.ru"}
SSO_HOSTS = {"sso.2035.university"}
CAPTCHA_PROMPT = "Пройдите CAPTCHA в Chrome. При необходимости нажмите «Войти» на странице Leader ID."


def _pages_on(context, hosts):
    return [page for page in context.pages if not page.is_closed()
            and urlsplit(page.url).scheme == "https"
            and urlsplit(page.url).hostname in hosts]


def authenticated_page(context):
    ready = []
    for candidate in _pages_on(context, {"edu.mipt.ru"}):
        try:
            # Ссылка и пункт меню наблюдались только в авторизованном кабинете.
            profile = candidate.locator("a[href*='/member/profile/']").count() > 0
            learning = candidate.get_by_text("МОЁ ОБУЧЕНИЕ", exact=True).filter(visible=True).count() > 0
            if profile or learning:
                ready.append(candidate)
        except PlaywrightError:
            continue  # Страница ещё перенаправляется или загружается.
    return ready[0] if len(ready) == 1 else None


def wait_for_automatic_login(context, page, control, timeout_seconds=20):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        control.check()
        ready = authenticated_page(context)
        if ready is not None:
            return ready
        open_page = next((p for p in context.pages if not p.is_closed()), None)
        if open_page is None:
            return None
        try:
            if any(_captcha_visible(tab) for tab in _pages_on(context, LEADER_HOSTS)):
                return None
            open_page.wait_for_timeout(200)
        except PlaywrightError:
            time.sleep(0.2)
    return authenticated_page(context)


def provider_locator(page):
    name = re.compile(r"(?:войти\s+с\s+помощью\s+)?университет(?:а)?\s*20[.]35", re.I)
    for candidate in (page.get_by_role("button", name=name),
                      page.get_by_role("link", name=name), page.get_by_text(name)):
        visible = candidate.filter(visible=True)
        if visible.count() == 1:
            return visible
    return page.get_by_role("button", name=name).filter(visible=True)


def _wait_unique(locator_factory, page, control, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        control.check()
        locator = locator_factory()
        count = locator.count()
        if count == 1:
            return locator
        if count > 1:
            return None
        page.wait_for_timeout(200)
    return None


def _leader_page(context, control, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        control.check()
        if authenticated_page(context) is not None:
            return None
        candidates = _pages_on(context, LEADER_HOSTS)
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            return None
        open_page = next((p for p in context.pages if not p.is_closed()), None)
        if open_page is None:
            return None
        try:
            open_page.wait_for_timeout(200)
        except PlaywrightError:
            time.sleep(0.2)
    return None


def _login_field(page):
    for css in ('input[autocomplete="username"]:visible', 'input[type="email"]:visible',
                'input[name="login"]:visible', 'input[type="text"]:visible'):
        candidate = page.locator(css)
        if candidate.count() == 1:
            return candidate
    return None


def _captcha_visible(page):
    return page.locator(
        'iframe[src*="captcha" i]:visible, .smart-captcha:visible, '
        '.h-captcha:visible, .g-recaptcha:visible, [data-testid*="captcha" i]:visible'
    ).count() > 0


def prepare_login(context, page, account, vault, control):
    """Продвигает вход от текущего экрана; повторный вызов продолжает, а не начинает заново."""
    stage = "определение страницы входа"
    try:
        control.check()
        if authenticated_page(context) is not None:
            return "Вход уже выполнен."

        leader = _pages_on(context, LEADER_HOSTS)
        if len(leader) > 1:
            return "Открыто несколько вкладок Leader ID. Оставьте одну и нажмите «Продолжить вход»."
        login_page = leader[0] if leader else None

        if login_page is None and _pages_on(context, SSO_HOSTS):
            stage = "переход от Университета 20.35 к Leader ID"
            login_page = _leader_page(context, control, 45)
            if login_page is None:
                return "Ожидаю перехода от Университета 20.35 к Leader ID. Нажмите «Продолжить вход» для повторной проверки."

        if login_page is None:
            stage = "кнопка Университета 20.35"
            member = _pages_on(context, {"edu.mipt.ru"})
            if len(member) != 1:
                return "Не найдена одна открытая страница edu.mipt.ru. Нажмите «Продолжить вход» после загрузки страницы."
            member = member[0]
            provider = provider_locator(member)
            if provider.count() != 1:
                entrance = member.get_by_role("button", name=re.compile(r"^Вход$", re.I)).filter(visible=True)
                if entrance.count() == 1:
                    entrance.click(timeout=10000)
                provider = _wait_unique(lambda: provider_locator(member), member, control, 20)
            if provider is None or provider.count() != 1:
                return "Кнопка Университета 20.35 пока не появилась. Нажмите «Продолжить вход» для повторной попытки."
            provider.click(timeout=15000, no_wait_after=True)
            stage = "переход к Leader ID"
            login_page = _leader_page(context, control, 60)
            if login_page is None:
                return "Переход к Leader ID ещё не завершён. Нажмите «Продолжить вход» для повторной проверки."

        if not account.get("has_password"):
            return "Для аккаунта нет пароля в accounts.csv. Введите его на Leader ID и нажмите «Продолжить вход»."
        stage = "форма Leader ID"
        deadline = time.monotonic() + 30
        login = password = None
        while time.monotonic() < deadline:
            control.check()
            if authenticated_page(context) is not None:
                return "Вход уже выполнен."
            if _captcha_visible(login_page):
                return CAPTCHA_PROMPT
            login = _login_field(login_page)
            password = login_page.locator('input[type="password"]:visible')
            if login is not None and password.count() == 1:
                break
            login_page.wait_for_timeout(200)
        else:
            return "Форма Leader ID ещё загружается. Нажмите «Продолжить вход» для повторной проверки."

        secret = vault.get(account["email"])
        if not secret:
            return "В accounts.csv нет пароля для этого email. Введите его на Leader ID и нажмите «Продолжить вход»."
        try:
            control.check()
            stage = "логин и пароль Leader ID"
            login.fill(account["email"], timeout=10000)
            password.fill(secret, timeout=10000)
        finally:
            secret = None
        if _captcha_visible(login_page):
            return CAPTCHA_PROMPT
        stage = "кнопка входа Leader ID"
        submit = login_page.get_by_role(
            "button", name=re.compile(r"^(?:Войти|Sign in|Log in)$", re.I)
        ).filter(visible=True)
        if submit.count() != 1:
            return "Данные заполнены, но кнопка входа пока не распознана. Нажмите «Продолжить вход» для повторной проверки."
        submit.click(timeout=10000, no_wait_after=True)
        return "Данные отправлены в Leader ID. Если появилась CAPTCHA, пройдите её в браузере."
    except Cancelled:
        raise
    except (PlaywrightError, AppError):
        return f"Автоматический вход остановился на этапе «{stage}». Нажмите «Продолжить вход» для повторной попытки."
