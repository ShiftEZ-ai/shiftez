"""The operator follows a slow job from its organisation to its release and the change before it, in the real client."""
import os
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_operator_console import OTHER_RELEASE, PRIVATE, SLOW_RELEASE, world  # noqa: F401

pytestmark = pytest.mark.browser
SHOTS = os.getenv("CONSOLE_SHOTS")  # a local folder for pictures of each tab; unset in CI


def picture(page, name):
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/{name}.png", full_page=True)


def expect_redacted(page):
    text = page.locator("#main").inner_text() + " ".join(page.locator(".dock-panel").all_inner_texts())
    assert not [marker for marker in PRIVATE.values() if marker in text]
    assert "Second synthetic organisation" not in text and "Fictional" not in text
    # Only custom properties set by shared scripts (the list's --dt-top, the fade-in's --i): no style of the page's own.
    styles = page.locator("#main [style]").evaluate_all("nodes => nodes.flatMap(n => [...n.style])")
    assert all(name.startswith("--") for name in styles), styles


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_operator_traces_a_slow_job_across_organisations(browser, live_server, world, theme):
    context, page = sign_in(browser, live_server, "operator", {"width": 1440, "height": 900}, color_scheme=theme)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    second = world.second["organisation_id"]
    try:
        page.get_by_role("navigation", name="Department pages").get_by_role("button", name="Console", exact=True).click()
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "console")
        workers = page.locator("[data-table=console-workers]")
        expect(workers.get_by_text(SLOW_RELEASE, exact=True)).to_be_visible()
        toggle = page.get_by_role("button", name="Turn on maintenance notice", exact=True)
        expect(toggle).to_be_visible()
        toggle.click()
        expect(page.get_by_role("button", name="Turn off maintenance notice", exact=True)).to_be_visible()
        expect(workers.get_by_text("Live", exact=True)).to_have_count(1)
        expect(page.locator(".ops-tile", has_text="Organisations").locator("strong")).to_have_text("2")
        expect_redacted(page); picture(page, f"{theme}-overview")

        page.get_by_role("tab", name="Organisations", exact=True).click()
        jobs = page.get_by_role("button", name=f"Jobs of organisation {second[:8]}", exact=True)
        expect(jobs).to_be_visible()
        expect_redacted(page); picture(page, f"{theme}-organisations")
        jobs.click()

        expect(page.locator("#main")).to_have_attribute("data-loaded-tab", "jobs")
        rows = page.locator("[data-table=console-jobs] tbody tr[data-row]")
        expect(rows).to_have_count(4)
        assert page.evaluate("location.hash") == f"#console/jobs?organisation={second}"
        page.locator("[data-table=console-jobs]").get_by_role("button", name=re.compile(rf"{world.second['slow'][:8]}$")).click()
        panel = page.locator(".dock-panel")
        expect(panel.get_by_text("1 min 30 s", exact=True)).to_be_visible()
        expect(panel.get_by_text("10 min", exact=True)).to_be_visible()
        expect(panel.get_by_text(OTHER_RELEASE, exact=True).first).to_be_visible()
        expect(panel.get_by_text(re.compile("^Rule · activated"))).to_be_visible()
        expect_redacted(page); picture(page, f"{theme}-trace")
        page.keyboard.press("Escape")
        expect(panel).to_have_count(0)

        navigate(page, "console/incidents")
        expect(page.locator("[data-table=console-incidents] tbody tr[data-row]")).to_have_count(6)
        expect(page.get_by_role("heading", name="Sign-in outcomes", exact=True)).to_be_visible()
        expect_redacted(page); picture(page, f"{theme}-incidents")
        assert not errors
    finally:
        context.close()


def test_job_filters_live_in_the_address_and_survive_a_reload(browser, live_server, world):
    context, page = sign_in(browser, live_server, "operator", {"width": 1440, "height": 900})
    second = world.second["organisation_id"]
    try:
        navigate(page, f"console/jobs?organisation={second}&status=failed")
        rows = page.locator("[data-table=console-jobs] tbody tr[data-row]")
        expect(rows).to_have_count(2)
        page.locator("#main select[name=Kind]").evaluate(
            "s => {s.value='generation';s.dispatchEvent(new Event('change',{bubbles:true}));}")
        expect(rows).to_have_count(0)
        expect(page.get_by_text("No jobs match", exact=True)).to_be_visible()
        assert page.evaluate("location.hash").endswith("status=failed&kind=generation")
        page.locator("#main select[name=Kind]").evaluate("s => {s.value='';s.dispatchEvent(new Event('change',{bubbles:true}));}")
        expect(rows).to_have_count(2)
        page.reload()
        expect(rows).to_have_count(2)
    finally:
        context.close()


@pytest.mark.parametrize("role", ["admin", "auditor"])
def test_other_roles_see_no_entry_and_a_restricted_page(browser, live_server, world, role):
    context, page = sign_in(browser, live_server, role)
    asked = []
    page.on("request", lambda request: asked.append(request.url) if "/api/console/" in request.url else None)
    try:
        expect(page.get_by_role("navigation", name="Department pages").get_by_role("button", name="Console", exact=True)).to_have_count(0)
        for address in ("console", "console/jobs"):
            page.evaluate("key => { location.hash = key; }", address)
            expect(page.get_by_role("heading", name="Restricted page", exact=True)).to_be_visible()
        assert not asked
    finally:
        context.close()


def test_a_phone_shows_the_desktop_notice(browser, live_server, world):
    context, page = sign_in(browser, live_server, "operator", {"width": 390, "height": 844}, phone_notice=True)
    try:
        page.evaluate("location.hash = 'console/jobs'")
        expect(page.get_by_role("heading", name="Best on a desktop", exact=True)).to_be_visible()
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "desktop-only")
    finally:
        context.close()
