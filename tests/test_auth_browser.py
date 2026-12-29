"""MSA_BROWSER: reuse a signed-in Chromium instead of storing a password."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from myschoolapp_mcp import server
from myschoolapp_mcp.client import _load_cookies_from_file

with patch("myschoolapp_mcp.client.load_env_file", return_value=None):
    from myschoolapp_mcp import auth

ORIGIN = "https://testschool.myschoolapp.com"


@pytest.fixture
def signed_in_browser(monkeypatch, tmp_path):
    """A fake browser whose tab is already signed in; tests flip that."""
    monkeypatch.setattr(auth, "load_env_file", lambda: None)
    for name in ("SCHOOL_EMAIL", "SCHOOL_PASS", "MSA_BROWSER_START"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MSA_SUBDOMAIN", "testschool")
    monkeypatch.setenv("MSA_COOKIES_FILE", str(tmp_path / "export" / "cookie.txt"))
    monkeypatch.setenv("MSA_BROWSER", "http://127.0.0.1:1")
    monkeypatch.setattr(auth, "_browser_endpoint", lambda browser: browser)

    page = MagicMock(url=f"{ORIGIN}/app/student")
    page.evaluate.return_value = True
    context = Mock()
    context.new_page.return_value = page
    context.cookies.return_value = [{"name": "t", "value": "school"}]
    playwright = MagicMock()
    chromium = playwright.__enter__.return_value.chromium
    chromium.connect_over_cdp.return_value.contexts = [context]
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(sync_playwright=lambda: playwright, Error=RuntimeError),
    )
    return SimpleNamespace(page=page, context=context, chromium=chromium)


def test_copies_school_cookies_without_a_password(signed_in_browser):
    path = auth.refresh_cookie()

    assert _load_cookies_from_file(path) == {"t": "school"}
    assert path.stat().st_mode & 0o777 == 0o600
    signed_in_browser.context.cookies.assert_called_once_with([ORIGIN])
    signed_in_browser.chromium.launch.assert_not_called()
    signed_in_browser.page.close.assert_called_once()


def test_password_prompt_raises_and_keeps_the_old_cookie(signed_in_browser):
    prior = auth._cookie_output_path()
    prior.parent.mkdir(parents=True)
    prior.write_text("t=prior")
    signed_in_browser.page.evaluate.return_value = False
    signed_in_browser.page.locator.return_value.count.return_value = 1

    with pytest.raises(RuntimeError, match="signed out"):
        auth.refresh_cookie()

    assert prior.read_text() == "t=prior"
    signed_in_browser.page.fill.assert_not_called()
    signed_in_browser.page.close.assert_called_once()


def test_stale_port_file_counts_as_not_running(tmp_path):
    assert auth._browser_endpoint(str(tmp_path)) is None  # no file at all
    (tmp_path / "DevToolsActivePort").write_text("1\n/devtools/browser/x")
    assert auth._browser_endpoint(str(tmp_path)) is None  # nothing answers


def test_start_command_runs_only_when_the_browser_is_down(monkeypatch):
    run = Mock()
    monkeypatch.setattr(auth.subprocess, "run", run)
    monkeypatch.setenv("MSA_BROWSER_START", "start-it --now")

    monkeypatch.setattr(auth, "_browser_endpoint", lambda _: "http://up")
    assert auth._ensure_browser("profile") == "http://up"
    run.assert_not_called()

    answers = iter([None, "http://started"])
    monkeypatch.setattr(auth, "_browser_endpoint", lambda _: next(answers))
    assert auth._ensure_browser("profile") == "http://started"
    assert run.call_args.args[0] == ["start-it", "--now"]

    monkeypatch.setattr(auth, "_browser_endpoint", lambda _: None)
    with pytest.raises(RuntimeError, match="not running"):
        auth._ensure_browser("profile")


def test_auto_refresh_needs_no_password_with_a_browser(monkeypatch):
    monkeypatch.setenv("MSA_AUTO_REFRESH", "true")
    monkeypatch.delenv("SCHOOL_EMAIL", raising=False)
    monkeypatch.delenv("SCHOOL_PASS", raising=False)
    monkeypatch.delenv("MSA_BROWSER", raising=False)
    client = SimpleNamespace(refresh_hook=None)

    server._install_refresh_hook(client)
    assert client.refresh_hook is None

    monkeypatch.setenv("MSA_BROWSER", "/profile")
    server._install_refresh_hook(client)
    assert client.refresh_hook is not None
