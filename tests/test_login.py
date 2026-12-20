import pytest

from mipt_auto.control import RunControl
from mipt_auto.login import prepare_login, provider_locator, wait_for_automatic_login
from mipt_auto.worker import RunOptions, RunnerWorker


@pytest.mark.browser
def test_member_provider_button_is_found(page, demo_url):
    page.goto(demo_url)
    page.set_content('<button>Войти с помощью Университета 20.35</button>')
    assert provider_locator(page).count() == 1
    assert provider_locator(page).inner_text() == 'Войти с помощью Университета 20.35'


@pytest.mark.browser
def test_login_opens_provider_waits_for_form_and_returns_to_member(page):
    member = '''<button id="open">Вход</button><div id="modal" hidden>
        <a href="https://sso.2035.university/oauth2/authorize">Университет 20.35</a>
        </div><script>document.getElementById('open').onclick = () =>
          document.getElementById('modal').hidden = false;</script>'''
    sso = '''<script>setTimeout(() => location.href =
        'https://leader-id.ru/oauth/authorize', 100);</script>'''
    leader = '''<div id="form"></div><script>
        setTimeout(() => {
          document.getElementById('form').innerHTML =
            '<form><input type="text" autocomplete="username">' +
            '<input type="password"><button type="submit">Войти</button></form>';
          document.querySelector('form').onsubmit = event => {
            event.preventDefault();
            location.href = 'https://edu.mipt.ru/member/home';
          };
        }, 150);
        </script>'''
    page.context.route('https://edu.mipt.ru/member',
                       lambda route: route.fulfill(body=member, content_type='text/html; charset=utf-8'))
    page.context.route('https://sso.2035.university/oauth2/authorize',
                       lambda route: route.fulfill(body=sso, content_type='text/html; charset=utf-8'))
    page.context.route('https://leader-id.ru/oauth/authorize',
                       lambda route: route.fulfill(body=leader, content_type='text/html; charset=utf-8'))
    page.context.route('https://edu.mipt.ru/member/home',
                       lambda route: route.fulfill(body='<h1>МОЁ ОБУЧЕНИЕ</h1>',
                                                  content_type='text/html; charset=utf-8'))
    page.goto('https://edu.mipt.ru/member')

    class Vault:
        def get(self, email):
            assert email == 'user@example.test'
            return 'test-secret'

    account = {'email': 'user@example.test', 'has_password': True}
    message = prepare_login(page.context, page, account, Vault(), RunControl())
    assert 'Leader ID' in message
    ready = wait_for_automatic_login(page.context, page, RunControl(), timeout_seconds=3)
    assert ready is page
    assert ready.url == 'https://edu.mipt.ru/member/home'


@pytest.mark.browser
def test_login_retry_continues_from_open_leader_page(page):
    page.route('https://leader-id.ru/oauth/authorize', lambda route: route.fulfill(
        body='<input autocomplete="username" type="text"><input type="password">'
             '<button onclick="window.submitted = true">Войти</button>',
             content_type='text/html; charset=utf-8'))
    page.goto('https://leader-id.ru/oauth/authorize')

    class Vault:
        def get(self, _email):
            return 'test-secret'

    account = {'email': 'user@example.test', 'has_password': True}
    prepare_login(page.context, page, account, Vault(), RunControl())
    assert page.locator('input[autocomplete="username"]').input_value() == account['email']
    assert page.locator('input[type="password"]').input_value() == 'test-secret'
    page.wait_for_function('window.submitted === true')


def test_worker_retries_automatic_login_after_continue(monkeypatch):
    import mipt_auto.worker as worker_module

    worker = RunnerWorker(RunOptions(accounts=[]))
    account = {'email': 'user@example.test', 'has_password': True}
    page, ready = object(), object()
    attempts, prompts = [], []
    monkeypatch.setattr(worker_module, 'authenticated_page', lambda _context: None)

    def prepare(_context, _page, _account, _vault, _control):
        attempts.append(1)
        return 'Форма ещё загружается'

    def wait(_context, _page, _control, timeout_seconds):
        assert timeout_seconds == 20
        return ready if len(attempts) == 2 else None

    monkeypatch.setattr(worker_module, 'prepare_login', prepare)
    monkeypatch.setattr(worker_module, 'wait_for_automatic_login', wait)
    monkeypatch.setattr(worker, 'ask_user', lambda message, _page, login_retry:
                        prompts.append((message, login_retry)))

    assert worker.login_account(object(), page, account, object()) is ready
    assert len(attempts) == 2
    assert len(prompts) == 1 and prompts[0][1] is True


@pytest.mark.browser
def test_login_uses_native_window_size_for_each_tab(browser, config):
    from mipt_auto.browser import account_session

    with account_session(browser, config) as (context, page):
        assert page.viewport_size is None
        assert context.new_page().viewport_size is None


@pytest.mark.browser
def test_login_pauses_for_manual_challenge_and_resumes_after_redirect(page):
    from mipt_auto.login import authenticated_page

    page.route("https://leader-id.ru/partner/login", lambda route: route.fulfill(
        body="""<input autocomplete="username" type="text"><input type="password">
              <button onclick="window.submits++">Войти</button>
              <script>
                window.submits = 0;
                document.querySelector('input[type=password]').oninput = () => {
                  const panel = document.createElement('div');
                  panel.className = 'smart-captcha';
                  panel.textContent = 'Ручная проверка';
                  document.body.append(panel);
                };
              </script>""", content_type="text/html; charset=utf-8"))
    page.route("https://edu.mipt.ru/member/home", lambda route: route.fulfill(
        body="<h1>МОЁ ОБУЧЕНИЕ</h1>", content_type="text/html; charset=utf-8"))
    page.goto("https://leader-id.ru/partner/login")

    class Vault:
        def get(self, _email):
            return "test-secret"

    control = RunControl()
    account = {"email": "user@example.test", "has_password": True}
    assert "CAPTCHA" in prepare_login(page.context, page, account, Vault(), control)
    assert page.evaluate("window.submits") == 0
    page.locator("input[type=text]").fill("manual@example.test")
    assert "CAPTCHA" in prepare_login(page.context, page, account, Vault(), control)
    assert page.locator("input[type=text]").input_value() == "manual@example.test"
    assert page.evaluate("window.submits") == 0
    page.goto("https://edu.mipt.ru/member/home")
    assert authenticated_page(page.context) is page


@pytest.mark.browser
def test_login_shows_prompt_as_soon_as_challenge_is_visible(page, monkeypatch):
    page.route("https://leader-id.ru/partner/login", lambda route: route.fulfill(
        body='<iframe title="Проверка" src="about:blank#SmartCaptcha"></iframe>',
        content_type="text/html; charset=utf-8"))
    page.goto("https://leader-id.ru/partner/login")
    monkeypatch.setattr(page, "wait_for_timeout", lambda _: pytest.fail("Запрос ручного входа задержан"))
    assert wait_for_automatic_login(page.context, page, RunControl()) is None
