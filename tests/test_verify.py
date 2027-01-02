"""Fast checks for verification output and the committed journey map."""
from argparse import ArgumentParser
from contextlib import ExitStack
from http.cookies import SimpleCookie
import json
from unittest.mock import Mock

import httpx
import pytest

from scripts import verify
from .conftest import BROWSER_ENGINES, BrowserSession, CHROMIUM_ARGS, SHELL_ARGS, launch_browser, launch_test_browser, pytest_addoption
from .verify_journeys import MAP_PATH, VerificationError, render_map


def test_committed_json_feature_map_matches_journeys():
    assert MAP_PATH.read_text(encoding="utf-8") == render_map(), "Run python scripts/verify.py --write-map"


def test_only_chromium_receives_the_chromium_launch_options(monkeypatch):
    monkeypatch.setenv("CHROMIUM_EXECUTABLE", "/synthetic/chromium")
    playwright = Mock()
    for engine in BROWSER_ENGINES:
        assert launch_browser(playwright, engine) is getattr(playwright, engine).launch.return_value
    playwright.chromium.launch.assert_called_once_with(
        executable_path="/synthetic/chromium", channel=None, headless=True, args=CHROMIUM_ARGS)
    playwright.webkit.launch.assert_called_once_with(headless=True)
    playwright.firefox.launch.assert_called_once_with(headless=True)

    monkeypatch.delenv("CHROMIUM_EXECUTABLE")
    launch_browser(playwright, "chromium")
    playwright.chromium.launch.assert_called_with(
        executable_path=None, channel="chromium", headless=True, args=CHROMIUM_ARGS)


def test_browser_tests_use_the_headless_shell_unless_the_whole_browser_is_asked_for(monkeypatch):
    for name in ("CHROMIUM_EXECUTABLE", "ROTA_FULL_CHROMIUM"):
        monkeypatch.delenv(name, raising=False)
    playwright = Mock()
    launch_test_browser(playwright, "chromium")
    playwright.chromium.launch.assert_called_once_with(headless=True, args=SHELL_ARGS)
    monkeypatch.setenv("ROTA_FULL_CHROMIUM", "yes")
    launch_test_browser(playwright, "chromium")
    playwright.chromium.launch.assert_called_with(executable_path=None, channel="chromium", headless=True, args=CHROMIUM_ARGS)
    monkeypatch.delenv("ROTA_FULL_CHROMIUM")
    launch_test_browser(playwright, "chromium", whole=True)
    assert playwright.chromium.launch.call_args.kwargs["channel"] == "chromium"
    launch_test_browser(playwright, "webkit")
    playwright.webkit.launch.assert_called_once_with(headless=True)


def test_a_worker_has_one_browser_open_and_changes_its_kind_for_the_test_that_needs_it(monkeypatch):
    opened, closed = [], []

    class Browser:
        def is_connected(self):
            return self not in closed
    session = BrowserSession(lambda: "driver", lambda _: opened.append(Browser()) or opened[-1])

    def close():
        closed.append(session.browser)
        session.browser = None
    monkeypatch.setattr(session, "close", close)
    shell = session.ensure()
    assert session.ensure() is shell and not session.whole
    whole = session.ensure(whole=True)
    assert session.ensure(whole=True) is whole and session.whole and closed == [shell]
    assert session.ensure() not in (shell, whole) and not session.whole and closed == [shell, whole]


def test_browser_fixtures_use_chromium_unless_told_otherwise():
    parser = ArgumentParser()
    pytest_addoption(Mock(addoption=parser.add_argument))
    assert parser.parse_args([]).browser_engine == "chromium"
    assert parser.parse_args(["--browser-engine", "webkit"]).browser_engine == "webkit"


def test_cli_reports_setup_failure_as_json(monkeypatch, tmp_path, capsys):
    def unavailable(*_):
        raise VerificationError("The verification target is unavailable")

    monkeypatch.setattr(verify, "pin_clock", lambda _: None)
    monkeypatch.setattr(verify, "synthetic_target", unavailable)
    assert verify.main(["--journey", "staff-phone", "--out", str(tmp_path), "--base-url", "unused"]) == 1
    output = capsys.readouterr()
    assert not output.err
    report = json.loads(output.out)
    assert report["journey"] == "staff-phone"
    assert report["journeys"][0]["steps"] == [{
        "name": "Set up verification", "status": "fail", "ms": 0,
        "screenshot": None, "error": "The verification target is unavailable",
    }]


@pytest.fixture
def verification_transport(monkeypatch):
    client = httpx.Client

    def install(respond):
        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(verify.httpx, "Client", lambda **options: client(transport=transport, **options))

    return install


@pytest.mark.parametrize("layout", ["local", "production", "both"])
def test_http_harness_proves_csrf_on_a_command(verification_transport, layout):
    secure = layout != "local"
    origin = "https://rota.test" if secure else "http://127.0.0.1"
    session_cookie = "__Host-rota" if secure else "rota_session"
    attributes = "; Path=/; SameSite=lax" + ("; Secure" if secure else "")
    cookies = [("set-cookie", f"{session_cookie}=synthetic-session{attributes}; HttpOnly")]
    csrf_cookie = "__Host-rota_csrf" if secure else "rota_csrf"
    proof = "synthetic=proof" if layout == "both" else "synthetic-proof"
    wire_proof = proof.replace("=", "%3D")
    cookies.append(("set-cookie", f"{csrf_cookie}={wire_proof}{attributes}"))
    if layout == "both":
        cookies.append(("set-cookie", f"rota_csrf=stale{attributes}"))

    def respond(request):
        assert request.method == "POST" and request.headers["origin"] == origin
        if request.url.path == "/auth/login":
            return httpx.Response(200, headers=cookies, json={})
        assert request.url.path == "/api/commands"
        assert request.headers["x-csrf-token"] == proof
        assert SimpleCookie(request.headers["cookie"])[session_cookie].value == "synthetic-session"
        assert json.loads(request.content)["kind"] == "account.end_other_sessions"
        return httpx.Response(200, json={"ended": 1})

    verification_transport(respond)
    with ExitStack() as stack:
        harness = verify.HttpHarness(origin, {"admin": ("admin", "fixture-only")}, stack)
        assert harness.command("admin", "account.end_other_sessions", {"reason": "Verification test"}) == {"ended": 1}


@pytest.mark.parametrize("host_value", [None, "", "%ZZ", "%FF", "value%0A"], ids=[
    "missing", "empty-host-cookie", "bad-percent-escape", "bad-utf8", "newline",
])
def test_http_harness_refuses_missing_or_invalid_csrf(verification_transport, host_value):
    def respond(request):
        assert request.url.path == "/auth/login"
        cookies = [] if host_value is None else [
            ("set-cookie", f"__Host-rota_csrf={host_value}; Path=/; Secure; SameSite=lax"),
            ("set-cookie", "rota_csrf=legacy; Path=/; Secure; SameSite=lax"),
        ]
        return httpx.Response(200, headers=cookies, json={})

    verification_transport(respond)
    with ExitStack() as stack:
        harness = verify.HttpHarness("https://rota.test", {"admin": ("admin", "fixture-only")}, stack)
        with pytest.raises(VerificationError, match="CSRF cookie"):
            harness.client("admin")
        assert not harness.clients
