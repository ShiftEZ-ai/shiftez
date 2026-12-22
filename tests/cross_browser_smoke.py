"""The core journeys in WebKit (phone and tablet) and Firefox (desktop), on the engine --browser-engine names.

The default run never collects this file (its name has no test_ prefix), because it needs browsers that run does not
install. Name it to run it, once per engine:

    python -m pytest tests/cross_browser_smoke.py --browser-engine webkit
    python -m pytest tests/cross_browser_smoke.py --browser-engine firefox

PW_TRACE_DIR and PW_SCREENSHOT_DIR (test_browser.browser) keep a trace and screenshots of a failed journey only."""
from dataclasses import replace
from datetime import timedelta
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout, expect

from .governance_support import identity
from .test_browser import browser, live_server, navigate, pending_request_url  # noqa: F401
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_verify_journeys import verification_server  # noqa: F401
from .verify_journeys import JOURNEYS, Step, VerificationError, WIDTHS, require, run_journey

pytestmark = pytest.mark.browser
DESKTOP, PHONE = WIDTHS
TABLET = 820
# Playwright device and the viewport it takes here; every other trait (touch, mobile viewport, scale, agent) is the device's.
DEVICES = {PHONE: ("iPhone 14", {"width": PHONE, "height": 664}), TABLET: ("iPad (gen 7)", {"width": TABLET, "height": 1180})}
STAFF = ("staff-phone", "requests")
SMOKE = {
    "webkit": [(PHONE, "light", STAFF), (TABLET, "dark", (*STAFF, "request-approval", "announcements"))],
    "firefox": [(DESKTOP, "light", tuple(journey.id for journey in JOURNEYS if journey.id not in STAFF))],
}
# A page that reloads, moves on or aborts its own read cancels the request. Nothing failed.
CANCELLED = re.compile(r"cancell?ed|NS_BINDING_ABORTED|NS_ERROR_ABORT|ERR_ABORTED", re.IGNORECASE)
# WebKit's own noise, in words no other engine uses. It says the first for any plain <select> under a policy without
# 'unsafe-inline', and the second for a same-origin read cancelled by a reload (the app's policy allows no other origin).
WEBKIT_NOISE = re.compile(r"^Refused to apply a stylesheet because its hash, its nonce, or 'unsafe-inline' does not appear"
                          r"|/127\.0\.0\.1:\d+/\S* due to access control checks\.$")


def pytest_generate_tests(metafunc):
    engine = metafunc.config.getoption("browser_engine")
    if engine not in SMOKE:
        raise pytest.UsageError(f"Choose --browser-engine {' or '.join(SMOKE)} for the cross-browser smoke set")
    if "journey" not in metafunc.fixturenames:
        return
    journeys = {journey.id: journey for journey in JOURNEYS}
    metafunc.parametrize(("width", "theme", "journey"), [
        pytest.param(width, theme, journeys[name], id=f"{engine}-{width}-{theme}-{name}")
        for width, theme, names in SMOKE[engine] for name in names])


def open_colleague_duty(run):
    day = run.duty_day + timedelta(days=1)
    navigate(run.page, f"schedule/day/{day}")
    # Staff start on their own duties, and have none this day.
    run.page.get_by_role("main").get_by_role("button", name="Show everyone", exact=True).click()
    duty = run.page.get_by_role("main").get_by_role("button", name=re.compile(re.escape(run.duty_type["name"])))
    duty.and_(run.page.locator(f'[data-person~="{run.peer}"]')).click()
    name = next(row["display_name"] for row in run.catalogues["people"] if row["id"] == run.peer)
    panel = run.page.get_by_role("region").filter(has_text=run.duty_type["name"]).filter(has_text=name)
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("08:00")


# Steps only this set runs, after the journey's own (#2390: a colleague on a duty).
EXTRA = {"staff-phone": (Step("Open a colleague's duty", "The duty panel names the colleague and the session time.",
                              open_colleague_duty),)}


class Observed:
    """The test's Browser with a device's traits, recording what its pages log or fail to load."""

    def __init__(self, browser, options):
        self._browser, self.options = browser, options
        self.problems, self.closers = [], []

    def __getattr__(self, name):
        return getattr(self._browser, name)

    def new_context(self, **options):
        context = self._browser.new_context(**{**options, **self.options})
        context.on("console", lambda message: message.type == "error" and self.logged("Console", message.text))
        context.on("weberror", lambda error: self.logged("Page error", str(error.error)))
        context.on("requestfailed", lambda request: CANCELLED.search(request.failure or "") or self.problems.append(
            f"Request failed: {request.method} {pending_request_url(request.url)} ({request.failure})"))
        context.on("response", self.answered)
        # The browser fixture closes contexts once the test has a result, which is when it knows to keep the trace.
        self.closers.append((context, context.close))
        context.close = lambda **_: None
        return context

    def release(self):
        for context, close in self.closers:
            context.close = close

    def answered(self, response):
        # The service check is 503 until the worker is up, which the schedule journey polls for.
        starting = response.status == 503 and urlsplit(response.url).path == "/health/service"
        if response.status >= 400 and not starting:
            self.problems.append(f"HTTP {response.status}: {response.request.method} {pending_request_url(response.url)}")

    def logged(self, source, text):
        if not WEBKIT_NOISE.search(text):
            self.problems.append(f"{source}: {text}")

    def checked(self, step):
        def action(run):
            step.action(run)
            width = run.page.viewport_size["width"]
            try:
                # Not innerWidth: a mobile viewport widens with the content that overflows it.
                run.page.wait_for_function("width => document.documentElement.scrollWidth <= width + 1", arg=width)
            except PlaywrightTimeout:
                self.problems.append(f"The page is wider than its {width} px viewport at {urlsplit(run.page.url).fragment}")
            require(not self.problems, "; ".join(self.problems))
        return replace(step, action=action)


BROKEN_PAGE = """<!doctype html><div style="width:3000px">Wide</div><script>
  console.error('synthetic console error');
  fetch('/missing'); fetch('/lost').catch(() => {});
  throw new Error('synthetic page error');
</script>"""


def test_a_broken_page_fails_its_step(browser):
    observed = Observed(browser, {})
    page = observed.new_context().new_page()
    page.route("**/*", lambda route: route.fulfill(body=BROKEN_PAGE, content_type="text/html"))
    page.route("**/missing", lambda route: route.fulfill(status=404))
    page.route("**/lost", lambda route: route.abort())

    def visit(run):
        with page.expect_event("pageerror"), page.expect_event("requestfailed"), page.expect_response("**/missing"):
            page.goto("http://smoke.test/")
        page.set_default_timeout(1000)  # The page stays too wide, so do not wait long for it to fit.
    with pytest.raises(VerificationError) as failed:
        observed.checked(Step("Broken", "", visit)).action(SimpleNamespace(page=page))
    for problem in ("synthetic console error", "synthetic page error", "HTTP 404: GET http://smoke.test/missing",
                    "Request failed: GET http://smoke.test/lost", "wider than its 1280 px viewport"):
        assert problem in str(failed.value)
    observed.release()


@pytest.mark.parametrize("h", [pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_cross_browser_journey(browser, chromium, verification_server, h, journey, width, theme):
    identity(h, "staff_peer", ["staff"], h.seed["people"][1])
    name, viewport = DEVICES.get(width, (None, None))
    device = {**chromium.playwright.devices[name], "viewport": viewport} if name else {}
    device.pop("default_browser_type", None)
    observed = Observed(browser, device)
    journey = replace(journey, steps=tuple(map(observed.checked, (*journey.steps, *EXTRA.get(journey.id, ())))))
    try:
        steps = run_journey(journey, observed, verification_server, h, width, theme, None)
    finally:
        observed.release()
    for step in steps:
        print(f"{step['status']} {step['ms']} ms {step['name']}")
    assert [step["error"] for step in steps if step["status"] != "pass"] == [], "\n".join(step["error"] for step in steps if step["error"])
