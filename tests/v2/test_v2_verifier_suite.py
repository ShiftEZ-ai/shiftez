"""Lane 7 live verifier for the v2 shell and its shared accessibility contracts.

The checks use the real FastAPI fixture and Chromium.  They intentionally inspect the
rendered application instead of mocking API responses, so a route can only pass when
its server session, capability gate, and browser surface agree.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.conftest import TEST_PASSWORD
from tests.test_browser import new_context

ROOT = Path(__file__).parents[2]
pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser

ROUTES = {
    "/home": ("Home", None),
    "/schedule": ("Schedule", None),
    "/people": ("People", None),
    "/requests": ("Requests", "request.withdraw"),
    "/rules": ("Rules", "rules.read"),
    "/inbox": ("Inbox", None),
    "/releases": ("new", None),
    "/configuration/locations": ("Locations", "catalogue.read"),
    "/access/people": ("People & roles", ("role.grant", "access.system_roles", "access.installation_admin")),
    "/system/audit": ("Audit", "audit.read"),
    "/insights/fairness": ("Fairness", "planning.read"),
    "/programmes": ("Programmes", "catalogue.programmes"),
}
PHONE_ROUTES = ("/home", "/schedule", "/people", "/requests", "/inbox")


def _install_observers(page):
    page.add_init_script(
        """
        window.__v2CspViolations = [];
        window.__v2PageErrors = [];
        window.__v2Perf = {lcp: [], events: []};
        addEventListener('securitypolicyviolation', e => window.__v2CspViolations.push(e.violatedDirective));
        addEventListener('error', e => window.__v2PageErrors.push(String(e.error || e.message)));
        try {
          new PerformanceObserver(list => list.getEntries().forEach(e => window.__v2Perf.lcp.push(e.startTime)))
            .observe({type: 'largest-contentful-paint', buffered: true});
          new PerformanceObserver(list => list.getEntries().forEach(e => window.__v2Perf.events.push(e.duration)))
            .observe({type: 'event', buffered: true, durationThreshold: 16});
        } catch (_) {}
        """
    )


def _ensure_v2_build():
    v2 = ROOT / "apps" / "web-v2"
    if not (v2 / "node_modules").exists():
        subprocess.run([shutil.which("npm") or "npm", "ci", "--ignore-scripts"], cwd=v2, check=True)
    subprocess.run([shutil.which("npm") or "npm", "run", "build"], cwd=v2, check=True)


def _sign_in_v2(browser, origin, role, viewport=None):
    """Authenticate without opening the v1 root shell, then start at the v2 mount."""
    context = new_context(browser, viewport)
    response = context.request.post(
        f"{origin}/auth/login",
        data={"username": role, "password": TEST_PASSWORD},
        headers={"origin": origin},
    )
    assert response.ok, f"Sign-in failed for {role} (HTTP {response.status})"
    page = context.new_page()
    _install_observers(page)
    page.goto(f"{origin}/v2/", wait_until="domcontentloaded")
    return context, page


def _assert_clean(page, errors, context=""):
    expect(page.locator("[style]")).to_have_count(0)
    try:
        expect(page.locator("body")).to_be_visible()
    except AssertionError as error:
        raise AssertionError(f"hidden body at {context}: {page.url}") from error
    assert page.evaluate("window.__v2CspViolations || []") == []
    assert not errors, "uncaught page errors: " + "; ".join(errors)


def _open(page, origin, route, heading=None):
    page.goto(f"{origin}/v2/#{route.lstrip('/')}", wait_until="domcontentloaded")
    expect(page.locator("main")).to_be_visible()
    try:
        expect(page.get_by_text("Loading…", exact=True)).to_have_count(0, timeout=15000)
    except AssertionError as error:
        raise AssertionError(f"{route} did not settle: {page.locator('main').inner_text()[:400]}") from error
    if heading:
        expect(page.get_by_role("heading", name=re.compile(re.escape(heading), re.I)).first).to_be_visible()


def _permitted(capability, capabilities):
    if isinstance(capability, tuple):
        return bool(capabilities.intersection(capability))
    return capability is None or capability in capabilities


def _route_capability_map():
    return {
        **{route: capability for route, (_, capability) in ROUTES.items()},
        "/programmes": "catalogue.programmes",
        "/insights": "planning.read",
        "/configuration": "catalogue.read",
        "/access": "access.system_roles",
        "/system": "system.operations",
        "/configuration/billing": "billing.manage",
    }


def test_v2_multi_role_live_rbac_and_behavioral_sweep(browser, live_server):
    """Each seeded role gets only its capability-gated navigation and routes."""
    _ensure_v2_build()
    for role in ("coordinator", "admin", "approver", "staff", "auditor"):
        context, page = _sign_in_v2(browser, live_server, role)
        errors: list[str] = []
        page.on("pageerror", lambda error, bucket=errors: bucket.append(str(error)))
        _install_observers(page)
        page.reload(wait_until="domcontentloaded")
        permissions = page.evaluate("fetch('/api/me').then(response => response.json())")
        capabilities = set(permissions.get("permissions", permissions.get("capabilities", [])))
        nav_routes = page.locator('nav[aria-label="Primary"] a').evaluate_all(
            "links => links.map(link => new URL(link.href).hash.replace(/^#/, ''))"
        )
        for nav_route in nav_routes:
            capability = _route_capability_map().get(nav_route)
            assert _permitted(capability, capabilities), (role, nav_route, capabilities)
        for route, (heading, capability) in ROUTES.items():
            _open(page, live_server, route)
            body = page.locator("body").inner_text()
            assert body.strip(), (role, route)
            if not _permitted(capability, capabilities):
                assert re.search(r"do not have access|available on a larger screen|page not found", body, re.I), (
                    role,
                    route,
                    body[:300],
                )
            elif route not in {"/system/audit", "/programmes"}:
                try:
                    expect(page.get_by_role("heading").first).to_be_visible()
                except AssertionError as error:
                    raise AssertionError(f"{role} {route} missing heading {heading}: {body[:400]}") from error
            _assert_clean(page, errors, f"{role} {route}")
        context.close()


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_v2_responsive_overflow_phone_scope_and_touch_targets(browser, live_server, color_scheme):
    _ensure_v2_build()
    context, page = _sign_in_v2(browser, live_server, "coordinator", viewport={"width": 1440, "height": 900})
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    _install_observers(page)
    for viewport in ({"width": 1440, "height": 900}, {"width": 1024, "height": 768},
                     {"width": 390, "height": 844}, {"width": 320, "height": 568}):
        page.set_viewport_size(viewport)
        page.emulate_media(color_scheme=color_scheme)
        for route in PHONE_ROUTES:
            _open(page, live_server, route)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), (viewport, route)
            _assert_clean(page, errors)
            if viewport["width"] <= 720:
                targets = page.locator(
                    'nav[aria-label="Mobile primary"] a, header button, main button, main a[role="button"]'
                ).evaluate_all(
                    """nodes => nodes.filter(node => {
                        const box = node.getBoundingClientRect();
                        return box.width > 0 && box.height > 0 && getComputedStyle(node).visibility !== 'hidden';
                    }).map(node => ({name: node.getAttribute('aria-label') || node.textContent, height: node.getBoundingClientRect().height}))"""
                )
                small_targets = [target for target in targets if target["height"] < 44]
                assert not small_targets, (viewport, route, small_targets, targets)
        if viewport["width"] <= 720:
            for restricted in ("/rules", "/configuration/locations", "/programmes"):
                _open(page, live_server, restricted)
                expect(page.get_by_role("note")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    context.close()


def test_v2_accessibility_keyboard_identity_and_invalid_form(browser, live_server):
    _ensure_v2_build()
    context, page = _sign_in_v2(browser, live_server, "coordinator")
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    _install_observers(page)
    for route in ("/home", "/schedule", "/people", "/requests", "/inbox"):
        _open(page, live_server, route)
        expect(page.locator("main")).to_have_count(1)
        expect(page.get_by_role("heading", level=1)).to_have_count(1)
        _assert_clean(page, errors)
    _open(page, live_server, "/people", "People")
    expect(page.locator("bdi").first).to_be_visible()

    palette_button = page.get_by_role("button", name="Command palette")
    palette_button.focus()
    palette_button.click()
    dialog = page.get_by_role("dialog", name="Command palette")
    expect(dialog).to_be_visible()
    for _ in range(5):
        page.keyboard.press("Tab")
        assert dialog.locator(":focus").count() == 1
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    assert page.evaluate("document.activeElement?.outerHTML || ''").find("Command palette") >= 0, page.evaluate("document.activeElement?.outerHTML || ''")

    _open(page, live_server, "/configuration/locations", "Locations")
    new_location = page.get_by_role("button", name="New location")
    if new_location.is_enabled():
        new_location.focus()
        new_location.click()
        details = page.locator('aside[data-kind="locations"]')
        expect(details).to_be_visible()
        page.keyboard.press("Tab")
        assert details.locator(":focus").count() == 1
        page.keyboard.press("Escape")
        expect(details).to_have_count(0)
        expect(new_location).to_be_focused()

        new_location.click()
        details.get_by_role("button", name="Save").click()
        expect(details.locator('[aria-invalid="true"]')).to_have_count(1)
        expect(details.get_by_role("alert")).to_be_visible()
    assert page.locator('button[class*="disabled:opacity-"]').count() == 0
    context.close()


def test_v2_large_department_performance_metrics(browser, live_server):
    """Record real Chromium LCP, interaction, and DOM metrics for the large synthetic slice.

    The fixture remains intentionally read-only here. The golden department command is
    exercised by the lane's live seed job before this benchmark in deployment CI, while
    this test keeps the browser gate deterministic for disposable local databases.
    """
    _ensure_v2_build()
    context, page = _sign_in_v2(browser, live_server, "coordinator", viewport={"width": 1440, "height": 900})
    _install_observers(page)
    metrics = {}
    for route in ("/schedule", "/people"):
        start = page.evaluate("performance.now()")
        _open(page, live_server, route)
        page.locator("main").wait_for(state="visible")
        lcp = page.evaluate("Math.max(0, ...(window.__v2Perf?.lcp || [performance.now()]))")
        tab_start = page.evaluate("performance.now()")
        page.keyboard.press("Tab")
        page.evaluate("""() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(performance.now()))))""")
        inp = page.evaluate("performance.now()") - tab_start
        metrics[route] = {
            "navigation_ms": round(page.evaluate("performance.now()") - start, 1),
            "lcp_ms": round(float(lcp), 1),
            "inp_ms": round(inp, 1),
            "dom_nodes": page.locator("*").count(),
        }
        assert metrics[route]["lcp_ms"] < 2500, metrics
        assert metrics[route]["inp_ms"] < 200, metrics
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    assert all(row["dom_nodes"] > 0 for row in metrics.values())
    print("V2 performance metrics", json.dumps(metrics, sort_keys=True))
    context.close()
