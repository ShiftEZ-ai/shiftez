"""Sign-in across the v2 mount and the server-selected callback shell."""
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api import oidc
from apps.api.db import transaction
from packages.contracts.schemas import AuthSettings

from .browser_seed import authenticated
from .conftest import TEST_PASSWORD
from .test_browser import browser, expect_loaded, live_server, new_context  # noqa: F401
from .test_browser_signin import CHOICE, choice_routes, routed
from .v2.test_v2_verifier_suite import _ensure_v2_build, _install_observers

pytestmark = pytest.mark.browser
PHONE = {"width": 390, "height": 844}


@pytest.fixture(scope="module", autouse=True)
def signin_bundle():
    # FastAPI mounts the built assets when live_server creates the app.
    _ensure_v2_build()


@pytest.fixture
def second_department(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = m.Department(organisation_id=h.seed["organisation_id"], name="South (test)")
        db.add(department)
        db.flush()
        db.add(m.RoleBinding(
            identity_id=h.seed["identities"]["staff"], department_id=department.id,
            role="staff", starts_on=m.now().date() - timedelta(days=1),
        ))
        return department.id


def check_form(page):
    expect(page.locator("[style]")).to_have_count(0)
    assert page.evaluate("window.__v2CspViolations") == []
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("remember", [False, True], ids=["desktop", "phone-remember"])
def test_v2_password_department(browser, live_server, second_department, remember):  # noqa: F811
    context = new_context(browser, PHONE if remember else None)
    try:
        page = context.new_page()
        _install_observers(page)
        page.goto(live_server + "/v2/")
        page.get_by_label("Email").fill("staff")
        password = page.get_by_label("Password")
        password.fill(TEST_PASSWORD)
        checkbox = page.get_by_label("Remember me")
        expect(checkbox).not_to_be_checked()
        if remember:
            checkbox.check()
        submit = page.get_by_role("button", name="Sign in", exact=True)
        with page.expect_response("**/auth/login") as first:
            submit.click()
        assert first.value.status == 409
        assert first.value.request.post_data_json["remember_me"] is remember
        assert "department_id" not in first.value.request.post_data_json
        department = page.get_by_label("Department", exact=True)
        expect(department).to_be_focused()
        expect(department).to_have_value("")
        expect(submit).to_be_disabled()
        assert context.request.get(live_server + "/api/me").status == 401
        check_form(page)
        department.select_option(second_department)
        password.fill("synthetic-edit")
        expect(department).to_have_count(0)
        password.fill(TEST_PASSWORD)
        with page.expect_request("**/auth/login") as changed:
            submit.click()
        assert "department_id" not in changed.value.post_data_json
        expect(department).to_have_value("")
        department.select_option(second_department)
        with page.expect_response("**/auth/login") as chosen:
            submit.click()
        assert chosen.value.status == 200
        assert chosen.value.request.post_data_json["department_id"] == second_department
        assert chosen.value.request.post_data_json["remember_me"] is remember
        expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
        assert context.request.get(live_server + "/api/me").json()["department"]["id"] == second_department
    finally:
        context.close()


@pytest.mark.parametrize("remember", [False, True])
def test_v2_institutional_remember(browser, live_server, remember):  # noqa: F811
    context = new_context(browser, PHONE)
    routed(context)
    calls = choice_routes(context, live_server)
    try:
        page = context.new_page()
        page.goto(live_server + "/v2/")
        checkbox = page.get_by_label("Remember me")
        expect(checkbox).not_to_be_checked()
        if remember:
            checkbox.check()
        page.get_by_role("button", name="Continue with organisation sign-in").click()
        expect(page).to_have_title("IdP")
        assert len(calls["start"]) == 1
        assert parse_qs(urlsplit(calls["start"][0]).query) == (
            {"next": ["#home"], "remember_me": ["true"]} if remember else {"next": ["#home"]}
        )
    finally:
        context.close()


@pytest.fixture
def provider(h, monkeypatch, public_oidc_dns):
    # Only provider discovery and exchange are synthetic. The server owns the flow and cookies.
    config = AuthSettings(
        mode="both", institutional_enabled=True, issuer="https://idp.test",
        client_id="rota", allowed_hosts=["idp.test"], institutional_bindings=[{
            "issuer": "https://idp.test", "subject": "synthetic", "identity_id": h.seed["identities"]["staff"],
        }],
    )
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuthConfiguration(id="environment", data=config.model_dump(mode="json")))
    monkeypatch.setattr(oidc, "document", lambda settings: {"authorization_endpoint": "https://idp.test/authorize"})
    monkeypatch.setattr(oidc, "exchange", lambda settings, flow, code: ({"sub": "synthetic"}, None))


@pytest.mark.parametrize("eligible", [True, False], ids=["existing-v2-session", "classic-without-session"])
def test_v2_callback_shell(browser, live_server, h, provider, second_department, eligible):  # noqa: F811
    context = new_context(browser, PHONE if eligible else None)
    try:
        context.add_cookies([{"name": "rota_ui", "value": "v2", "url": live_server}])
        if eligible:
            assert authenticated(context, live_server, h.client("coordinator").cookies)
        start = context.request.get(live_server + "/auth/start", params={"next": "#inbox"}, max_redirects=0)
        assert start.status == 303
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        page = context.new_page()
        _install_observers(page)
        paths = []
        page.on("request", lambda request: paths.append(urlsplit(request.url).path))
        with page.expect_request("**/auth/oidc/departments?*") as listing:
            page.goto(live_server + "/auth/callback?" + urlencode({"state": state, "code": "synthetic"}))
        department = page.get_by_label("Department", exact=True)
        expect(department).to_be_focused()
        expect(department).to_have_value("")
        expect(page.locator('script[src*="/assets-v2/"]')).to_have_count(int(eligible))
        assert "signin_choice" not in page.url
        assert state not in page.evaluate("JSON.stringify({...localStorage, ...sessionStorage})")
        assert parse_qs(urlsplit(listing.value.url).query) == {"continuation": [state]}
        assert paths.count("/auth/oidc/departments") == 1
        assert "/auth/oidc/department" not in paths
        if eligible:
            check_form(page)
            assert "/api/me" not in paths
            expect(page.get_by_role("button", name="Continue")).to_be_disabled()
        department.select_option(second_department)
        with page.expect_response("**/auth/oidc/department") as choice:
            page.get_by_role("button", name="Continue", exact=True).click()
        assert choice.value.status == 200
        assert choice.value.request.post_data_json == {"continuation": state, "department_id": second_department}
        assert choice.value.request.headers["origin"] == live_server
        expect(page).to_have_url(live_server + "/#inbox")
        if eligible:
            expect(page.get_by_role("heading", name="Inbox", exact=True)).to_be_visible()
        else:
            expect_loaded(page, "inbox")
        me = context.request.get(live_server + "/api/me").json()
        assert me["identity_id"] == h.seed["identities"]["staff"]
        assert me["department"]["id"] == second_department
    finally:
        context.close()


@pytest.mark.parametrize("step", ["list", "redeem"])
def test_v2_callback_refusal_and_cancel(browser, live_server, h, step):  # noqa: F811
    context = new_context(browser)
    try:
        assert authenticated(context, live_server, h.client("coordinator").cookies)
        context.add_cookies([{"name": "rota_ui", "value": "v2", "url": live_server}])
        failure = (403, "UNKNOWN_REFUSAL")
        calls = choice_routes(context, live_server, listed=failure if step == "list" else None,
                              redeemed=failure if step == "redeem" else None)
        page = context.new_page()
        page.goto(live_server + "/?signin_choice=" + CHOICE)
        if step == "redeem":
            page.get_by_label("Department", exact=True).select_option(index=1)
            page.get_by_role("button", name="Continue").click()
        expect(page.get_by_role("alert")).to_have_text("Synthetic UNKNOWN_REFUSAL refusal")
        expect(page.get_by_role("button", name="Sign in again")).to_be_focused()
        assert len(calls["choose"]) == int(step == "redeem")
        assert calls["cancel"] == calls["start"] == []
        page.get_by_role("button", name="Cancel").click()
        expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
        assert calls["cancel"] == [{"continuation": CHOICE}]
        assert calls["list"] == [{"continuation": [CHOICE]}]
        assert calls["start"] == []
        assert context.request.get(live_server + "/api/me").json()["identity_id"] == h.seed["identities"]["coordinator"]
    finally:
        context.close()
