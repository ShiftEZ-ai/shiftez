"""Every screen of the web app, opened by its address and checked by the same rules.

The list of screens comes from the app: the page table in app.ts, and the tabs, sections and views its own modules
export. A page added there is captured without a change here. Which role opens a screen, and whether a phone offers it,
is what the app itself answers (`data-loaded-view`), so neither is repeated here.

Each capture has its own browser context, so no screen depends on the one opened before it.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
import json
import os
from pathlib import Path
import re
from time import perf_counter

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, expect

from packages.contracts.schemas import APP_ROUTE_PARTS, ROLE_NAMES

from .conftest import TEST_PASSWORD
from .route_seed import NOW
from .test_browser import IMPORT_BUNDLE, PAGE_LOAD_MS, fonts_ready, new_context, reads_settled
from .test_browser_a11y import unnamed_controls
from .test_browser_overflow import ALLOW, CHECKING, GUARD_SETTLED
from .test_browser_sticky import GUARD as STICKY_GUARD
from .test_route_names import SRC, _table

VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "phone": {"width": 390, "height": 844}}
THEMES = ("light", "dark")
STATES = ("populated", "empty", "loading", "error")
WHOLE = ("populated", "empty")  # every read has answered
GUEST = "guest"
# The first role the app lets in opens the screen. A phone is for employees (DESIGN.md, Phone scope).
FIRST_ROLES = {"desktop": ("coordinator", "admin", "operator"), "phone": ("staff", "coordinator", "approver")}
PHONE_TARGETS = Path(__file__).with_name("phone_targets.js").read_text(encoding="utf-8")
# axe-core reads the page through the browser's debugging channel, so the app's content security policy stays as it is.
AXE = Path(os.environ.get("ROUTE_SCREENS_AXE") or Path(__file__).resolve().parents[1] / "node_modules/axe-core/axe.min.js")
AXE_RUN = """async rules => (await axe.run(document, {resultTypes: ['violations'], ...rules})).violations
    .flatMap(rule => rule.nodes.map(node => ({kind: 'axe ' + rule.id, where: node.target.join(' '), detail: node.html.slice(0, 160)})))"""
# WCAG 2.2 A and AA, contrast and the 24 px target included. Only contrast can differ between the themes.
AXE_RULES = {"runOnly": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"], "rules": {"target-size": {"enabled": True}}}
AXE_CONTRAST = {"runOnly": {"type": "rule", "values": ["color-contrast"]}}
# axe measures a control where it stands: a row that lies half behind the fixed footer at this scroll position counts as a
# small target, and one hidden completely is not named at all. So each is brought to the middle of its scrollers and
# measured there. What no scrolling brings out from under a fixed or sticky bar is a fault of its own: "covered".
IN_THE_FREE = """async found => {
    const frame = () => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
    const modal = [...document.querySelectorAll('dialog')].filter(d => d.matches(':modal')).at(-1);
    // The bar that lies over the middle of a control, if one does.
    const bar = node => {
        const box = node.getBoundingClientRect(), x = box.x + box.width / 2, y = box.y + box.height / 2;
        const top = x >= 0 && y >= 0 && x < innerWidth && y < innerHeight ? document.elementFromPoint(x, y) : null;
        if (!top || node.contains(top) || top.contains(node) || top.closest('label')?.control === node) return null;
        for (let over = top; over; over = over.parentElement)
            if (/fixed|sticky/.test(getComputedStyle(over).position)) return over.contains(node) ? null : over;
        return null; };
    const middle = async (node, measure) => {
        const scrolled = [];
        for (let at = node.parentElement; at; at = at.parentElement) scrolled.push([at, at.scrollLeft, at.scrollTop]);
        node.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
        await frame();
        const said = await measure();
        for (const [at, left, down] of scrolled) at.scrollTo({left, top: down, behavior: 'instant'});
        await frame();
        return said; };
    const name = node => {
        const parts = [];
        for (let at = node; at && at !== document.body && parts.length < 4; at = at.parentElement)
            parts.unshift(at.tagName.toLowerCase() + (at.id && !/\\d/.test(at.id) ? '#' + at.id : '') + [...at.classList].slice(0, 2).map(c => '.' + c).join(''));
        return parts.join(' > '); };
    const kept = [];
    for (const fault of found) {
        const node = fault.kind === 'axe target-size' && document.querySelector(fault.where);
        if (!node || await middle(node, async () => (await axe.run(node, {runOnly: {type: 'rule', values: ['target-size']}})).violations.length > 0)) kept.push(fault); }
    for (const node of document.querySelectorAll('button, a[href], input, select, textarea, [tabindex="0"]')) {
        if (node.disabled || node.closest('[inert]') || modal && !modal.contains(node)
            || !node.checkVisibility({visibilityProperty: true, opacityProperty: true}) || !bar(node)) continue;
        const over = await middle(node, () => bar(node));
        if (over) kept.push({kind: 'covered', where: name(node), detail: node.outerHTML.slice(0, 160) + ' behind ' + name(over)}); }
    return kept; }"""
# What each block of the page, or of the dialog over it, says to the eye (DESIGN.md, Quiet screens).
TEXTS = """() => {
    const root = [...document.querySelectorAll('dialog[open]')].at(-1) || document.body, said = new Map();
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let text; text = walker.nextNode();) {
        let block = text.parentElement;
        if (!text.data.trim() || block.closest('.sr-only, script, style, select, textarea')
            || !block.checkVisibility({visibilityProperty: true, opacityProperty: true})) continue;
        while (block !== root && getComputedStyle(block).display === 'inline') block = block.parentElement;
        said.set(block, (said.get(block) || '') + ' ' + text.data);
    }
    return [...said.values()].map(words => words.replace(/\\s+/g, ' ').trim()); }"""
# A cold open of one screen. Times are only reported: they depend on the runner.
MAX_REQUESTS = 200
MAX_BYTES = 3_000_000
# Words of the route vocabulary that are not a screen of their own.
NOT_SCREENS = {"related": "a list opened from records ticked in another list; its address alone shows an empty page"}

# The app puts a list's row count in the footer when the list is there before its page is shown, and leaves it in the
# toolbar when it comes after. On these pages the list races the page, so one of the two orders is always taken: the
# list last, as on a slow connection. Delete a line once the count no longer depends on it.
LATE = {"configuration/auto_schedule": "**/score-review"}


@dataclass(frozen=True)
class Screen:
    name: str
    address: str
    ready: str = "#main"
    role: str | None = None  # None: the first role the app lets in
    states: tuple[str, ...] = STATES
    shows: str = ""  # the failed request this screen exists to explain
    late: str = ""  # a read answered only once the page is on screen (see LATE)

    @property
    def hashed(self):
        return self.address.startswith("/#")


def _found(pattern, text, what):
    found = re.findall(pattern, text, re.M)
    assert found, f"Could not read {what} from app.ts: update tests/route_screens.py"
    return found


@cache
def app_pages():
    """The registries app.ts keeps to itself: its pages, the Programmes lists and the Schedule's own subpages."""
    app = (SRC / "app.ts").read_text(encoding="utf-8")
    pages = _found(r"(?:^|,)\s*(\w+):\s*\{title:", _table(app, "paths"), "the page table")
    programmes, = _found(r"^const PROGRAMME_KINDS\s*=\s*\[([^]]+)\]", app, "the Programmes lists")
    subpages, = _found(r"^const schedSubPage\s*=.*?=>\s*([^;]+);", app, "the Schedule's subpages")
    return (pages, _found(r"'([^']+)'", programmes, "the Programmes lists"),
            _found(r"parts\[0\]\s*===\s*'([^']+)'", subpages, "the Schedule's subpages"))


def registered(page):
    """Every address the app's registries hold, as {name: 'page/tab'}, read in a page of the running app."""
    tables = page.evaluate(f"""(async load => {{
        const [routes, config, schedule] = await Promise.all(['routes.js', 'config_kinds.js', 'schedule.js'].map(load));
        return {{
            tabs: Object.fromEntries(Object.entries(routes.PAGE_TABS).map(([key, tabs]) => [key, tabs.map(tab => tab.key)])),
            aliases: Object.keys(routes.ROUTE_ALIASES),
            sections: config.CONFIG_GROUPS.flatMap(([, kinds]) => kinds).map(config.addressOf),
            addresses: Object.fromEntries(Object.keys(config.CONFIG_KINDS).map(kind => [kind, config.addressOf(kind)])),
            views: schedule.SCHED_VIEWS.map(view => view.key),
        }};
    }})({IMPORT_BUNDLE})""")
    pages, programmes, subpages = app_pages()
    tabs = {**tables["tabs"], "configuration": tables["sections"], "schedule": [*tables["views"], *subpages],
            "programmes": [tables["addresses"].get(kind, kind) for kind in programmes]}
    assert all(tabs.values()), "A page of tabs has none"
    unknown = sorted(set(tabs) - set(pages))
    assert not unknown, f"Tabs of pages missing from the page table: {unknown}"
    routes = [route for page in pages for route in (page, *(f"{page}/{tab}" for tab in tabs.get(page, ())))]
    return {route.replace("/", "-").replace("_", "-"): route for route in routes}, tables["aliases"]


def person_tabs(page):
    """Every tab of a person's page, as {tab: the first role that has it}, asked of the page's own list of tabs."""
    found = page.evaluate(f"""(async load => {{
        const [profile, dom] = await Promise.all(['person_profile.js', 'dom.js'].map(load));
        const tabs = role => profile.personSections({{me: {{roles: [role]}}, catalogues: {{_versions: {{}}}},
            permits: (...keys) => keys.some(key => dom.hasAccess([role], key))}}, {{id: 'one'}}, true).map(([key]) => key);
        return {list(ROLE_NAMES)}.map(role => [role, tabs(role)]);
    }})({IMPORT_BUNDLE})""")
    tabs = dict(found)
    first = {}
    for role in dict.fromkeys(["coordinator", "admin", "auditor", *ROLE_NAMES]):  # an operator does not open People
        for tab in tabs[role]:
            first.setdefault(tab, role)
    assert first, "A person's page has no tabs"
    return first


def uncovered(routes, aliases):
    """Words of the app's route vocabulary that no captured address holds: a page kind this module does not know yet."""
    words = {word for route in routes for word in route.split("/")}
    return sorted(set(APP_ROUTE_PARTS) - words - set(aliases) - set(NOT_SCREENS))


def screens(page, records):
    """Every registered address, then the screens that need a record or stand outside the app's shell."""
    routes, aliases = registered(page)
    missing = uncovered(routes.values(), aliases)
    assert not missing, f"Pages with no capture: {missing}. Add them to tests/route_screens.py"
    found = []
    for name, route in routes.items():
        late = LATE.get(route, "")
        if route == "schedule/issues":
            route += f"?draft={records['draft']}"
        found.append(Screen(name, "/#" + route, late=late))
    only = {"states": ("populated",)}
    return found + [
        Screen("people-person", f"/#people?open={records['person']}", ".person-panel", **only),
        *(Screen(f"people-person-{tab}", f"/#people?open={records['person']}&tab={tab}",
                 f".person-panel [role=tab][aria-selected=true][id$='-{tab}-tab']", role, **only)
          for tab, role in person_tabs(page).items()),
        Screen("programmes-programme", f"/#programmes/programmes?open={records['programme']}", "dialog[open]", "admin", **only),
        Screen("requests-decide", f"/#requests?open={records['request']}", ".request-panel button:text-is('Approve')",
               "approver", **only),
        Screen("schedule-draft", f"/#schedule/week?edit={records['draft']}", "#schedule-view [data-session]",
               "coordinator", **only),
        Screen("schedule-print", f"/api/reports/{records['publication']}?format=print", ".print-table tbody tr",
               "coordinator", **only),
        Screen("sign-in", "/", ".login-form form", GUEST, **only),
        Screen("invite", records["invite"], ".login-form form", GUEST, **only),
        Screen("password-reset", records["reset"], ".login-form form", GUEST, **only),
        Screen("link-expired", "/invite/not-a-link", ".login-form", GUEST, shows="HTTP 404: /api/account-links/…", **only),
        Screen("agent-consent", "/#agent-consent?error=expired", ".login-form", GUEST, **only),
    ]


def _record(screen, viewport, state, role):
    address = re.sub(r"[0-9a-f-]{36}", "…", _public(screen.address))
    return {"screen": screen.name, "address": address, "viewport": viewport, "state": state, "role": role, "images": {},
            "findings": [], "reason": None}


def _lost(record, error):
    record["findings"].append({"kind": "not-captured", "detail": _public(str(error))[:600]})
    return record


def _go(page, address):
    """Change the address as a link does. The page last drawn no longer counts as drawn."""
    page.evaluate("""address => { if (location.hash === address) return;
        document.querySelector('#main').removeAttribute('data-loaded-view'); location.hash = address; }""", address)


class Traffic:
    """What one page asked for, and what went wrong in it."""

    def __init__(self, page, guest=False):
        self.guest = guest
        self.requests, self.bytes, self.errors = 0, 0, []
        self.expected = False  # True while this module itself refuses the page's reads
        self.disturbed = False
        network = page.context.new_cdp_session(page)
        network.on("Network.requestWillBeSent", self._asked)
        network.on("Network.loadingFinished", self._received)
        network.send("Network.enable")
        page.on("pageerror", lambda error: self.errors.append(f"script error: {error}"))
        page.on("console", self._console)
        page.on("response", self._response)
        page.on("requestfailed", self._failed)

    def _asked(self, _event):
        self.requests += 1

    def _received(self, event):
        self.bytes += int(event["encodedDataLength"])

    def _console(self, message):
        # A failed request is recorded by _response or _failed, which also say which one it was.
        if message.type == "error" and not self.expected and not message.text.startswith("Failed to load resource"):
            self.errors.append(f"console: {message.text}")

    def _response(self, response):
        # Asking who is signed in is how the app finds out that nobody is.
        signed_out = response.status == 401 and _path(response.url) == "/api/me" and self.guest
        if response.status >= 400 and not self.expected and not signed_out:
            self.errors.append(f"HTTP {response.status}: {_path(response.url)}")

    def _failed(self, request):
        self.disturbed |= request.failure == "net::ERR_NETWORK_CHANGED"
        # A read the page itself dropped (a newer one replaced it) is not a failure.
        if not self.expected and request.failure != "net::ERR_ABORTED":
            self.errors.append(f"request failed: {_path(request.url)} {request.failure}")

    def findings(self):
        return [{"kind": "error", "detail": error} for error in dict.fromkeys(self.errors)]


def _path(url):
    """A request's path, without its origin and query."""
    return _public(re.sub(r"^\w+://[^/]+", "", url).split("?", 1)[0])


def _public(text):
    """A one-time link ends in its own credential: never write that down, synthetic or not."""
    return re.sub(r"(/(?:invite|reset|account-links)/)[^\s\"'?]+", r"\1…", text)


def sign_in_all(browser, origin):
    """One sign-in per role, all before the first picture. The Operations page counts sign-ins, so one made later, for
    the first screen that needs its role, would change that page with the screens captured before it."""
    sessions = {GUEST: None}
    for role in ROLE_NAMES:
        visitor = new_context(browser)
        try:
            reply = visitor.request.post(origin + "/auth/login", data={"username": role, "password": TEST_PASSWORD},
                                         headers={"origin": origin})
            assert reply.ok, f"Sign-in for {role} failed (HTTP {reply.status})"
            sessions[role] = visitor.storage_state()
        finally:
            visitor.close()
    return sessions


class Studio:
    """Opens screens for each role on one running app and writes what it saw to `out`."""

    def __init__(self, browser, origin, out, sessions):
        self.browser, self.origin, self.out = browser, origin, Path(out)
        self.axe = AXE.read_text(encoding="utf-8")
        self.sessions = sessions  # from sign_in_all
        self.askers = {}  # one open page per role and viewport, which only asks who may open an address
        self.out.mkdir(parents=True, exist_ok=True)

    def context(self, role, viewport):
        context = new_context(self.browser, VIEWPORTS[viewport], phone_notice=True, color_scheme=THEMES[0],
                              reduced_motion="reduce", has_touch=viewport == "phone", storage_state=self.sessions[role])
        context.clock.set_fixed_time(NOW)  # timers still run; "now" on the page never moves
        return context

    def role_for(self, screen, viewport):
        """(the first role that sees the screen, None), or (None, why nobody does at this width)."""
        if screen.role and viewport == "desktop" or screen.role == GUEST or not screen.hashed:
            return screen.role, None
        first = [screen.role] if screen.role else FIRST_ROLES[viewport]
        desktop_only = False
        for role in dict.fromkeys([*first, *([] if screen.role else ROLE_NAMES)]):
            if desktop_only and role not in first:
                break
            view = self._ask(role, viewport, screen.address[1:])
            assert view != "unavailable", f"{screen.name} is turned off: turn it on in tests/route_seed.py"
            if view == "desktop-only":
                desktop_only = True
            elif view != "restricted":
                return role, None
        assert desktop_only, f"No role may open {screen.name}"
        return None, "desktop only: a phone shows the app's own notice"

    def _ask(self, role, viewport, address):
        if (role, viewport) not in self.askers:
            page = self.context(role, viewport).new_page()
            page.goto(self.origin + "/#inbox", wait_until="domcontentloaded")
            shown_view(page)
            self.askers[role, viewport] = page
        page = self.askers[role, viewport]
        _go(page, address)
        return page.wait_for_function("""own => {
            const view = document.querySelector('#main')?.getAttribute('data-loaded-view');
            return [own, 'restricted', 'desktop-only', 'unavailable'].includes(view) && view; }""",
            arg=re.split("[/?]", address[1:])[0], timeout=PAGE_LOAD_MS).json_value()

    def close(self):
        for page in self.askers.values():
            page.context.close()
        self.askers.clear()

    def capture(self, screen, viewport, states=("populated",)):
        """Open one screen in each state and return a record of each: its pictures and faults, or why it has none."""
        states = [state for state in states if state in screen.states]
        try:
            role, reason = self.role_for(screen, viewport)
        except (AssertionError, PlaywrightError) as error:
            return [_lost(_record(screen, viewport, state, None), error) for state in states]
        if reason:
            return [{**_record(screen, viewport, state, None), "reason": reason} for state in states if state in WHOLE]
        records = [self._undisturbed(self._whole, screen, viewport, role, (state,)) for state in states if state in WHOLE]
        if interrupted := tuple(state for state in states if state not in WHOLE):
            records.append(self._undisturbed(self._interrupted, screen, viewport, role, interrupted))
        return [record for group in records for record in group]

    def _undisturbed(self, visit, screen, viewport, role, states, tries=3):
        """Take the pictures; again if this machine's own network changed meanwhile, which drops the page's requests."""
        for _ in range(tries):
            records = {state: _record(screen, viewport, state, role) for state in states}
            context = self.context(role, viewport)
            try:
                page = context.new_page()
                traffic = Traffic(page, guest=role == GUEST)
                try:
                    visit(page, traffic, screen, records)
                except (AssertionError, PlaywrightError) as error:
                    unfinished = [record for record in records.values() if len(record["images"]) < len(THEMES) and not record["reason"]]
                    for record in unfinished or [*records.values()][-1:]:
                        _lost(record, error)
            finally:
                context.close()
            if not traffic.disturbed:
                break
        return list(records.values())

    def _whole(self, page, traffic, screen, records):
        """The page once every read has answered."""
        (state, record), = records.items()
        waiting, on_screen = [], False
        if screen.late:
            page.route(screen.late, lambda route: route.continue_() if on_screen else waiting.append(route))
        started = perf_counter()
        response = page.goto(self.origin + screen.address, wait_until="domcontentloaded")
        assert response is None or response.ok, f"The document answered HTTP {response.status}"
        if screen.hashed and screen.role != GUEST:
            shown_view(page)
        on_screen = True
        for route in waiting:
            route.continue_()
        expect(page.locator(screen.ready).first).to_be_visible(timeout=PAGE_LOAD_MS)
        page.wait_for_function("() => !document.querySelector('#main .loading')", timeout=PAGE_LOAD_MS)
        record["usable_ms"] = round((perf_counter() - started) * 1000)
        settled(page)
        record["requests"], record["bytes"] = traffic.requests, traffic.bytes
        for kind, count, most in (("requests", traffic.requests, MAX_REQUESTS), ("bytes", traffic.bytes, MAX_BYTES)):
            if count > most:
                record["findings"].append({"kind": kind, "detail": f"{count:,} {kind}, over {most:,}"})
        self._picture(page, screen, state, record)
        record["texts"] = [_public(text) for text in page.evaluate(TEXTS)]
        record["findings"] += [finding for finding in traffic.findings() if finding["detail"] != screen.shows]

    def _interrupted(self, page, traffic, screen, records):
        """The page while its reads wait, then once each is refused. The app itself has started normally."""
        page.goto(self.origin + ("/#inbox" if screen.name == "feedback" else "/#feedback"), wait_until="domcontentloaded")
        shown_view(page)
        settled(page)
        waiting, refusing = [], False
        outage = {"status": 503, "json": {"error": {"code": "UNAVAILABLE", "message": "Synthetic outage"}}}

        def answer(route):
            if refusing:
                route.fulfill(**outage)
            else:
                waiting.append(route)

        page.route("**/api/**", answer)
        traffic.expected = True
        _go(page, screen.address[1:])
        for state, wanted in (("loading", "#main .loading:not(.sk-wait)"), ("error", "#main :is(.read-failed, [role=alert])")):
            if state == "error":
                refusing = True
                for route in waiting:
                    route.fulfill(**outage)
            if state not in records:
                continue
            shown = page.wait_for_function("""selector => {
                if ([...document.querySelectorAll(selector)].some(node => node.checkVisibility())) return 'shown';
                // A part that still waits shows its loading state 300 ms later (loading.ts).
                const main = document.querySelector('#main[data-loaded-view]');
                return main && !main.querySelector('.loading, [aria-busy=true]') && 'drawn'; }""",
                arg=wanted, timeout=PAGE_LOAD_MS).json_value()
            if shown == "shown":
                fonts_ready(page)
                self._picture(page, screen, state, records[state])
            else:
                records[state]["reason"] = f"no {state} state: the page draws from what the app already holds"
        list(records.values())[-1]["findings"].extend(traffic.findings())

    def _picture(self, page, screen, state, record):
        viewport = record["viewport"]
        page.mouse.move(160, 1)  # clear of the sidebar and of anything that shows a tip
        for theme in THEMES:
            page.emulate_media(color_scheme=theme, reduced_motion="reduce")
            name = f"{screen.name}__{viewport}__{theme}__{state}.png"
            with whole_page(page):
                image, steady = still(page)
            (self.out / name).write_bytes(image)
            record["images"][theme] = name
            if not steady:
                record["findings"].append({"kind": "unsteady", "detail": f"{theme}: the page never stops changing"})
            for finding in self.faults(page, viewport, theme, state):
                if finding not in record["findings"]:
                    record["findings"].append(finding)

    def faults(self, page, viewport, theme, state):
        found = []
        if theme == THEMES[0]:  # geometry and names are the same in both themes
            page.keyboard.press("Shift")  # keyboard modality: a focused control draws its ring
            found += page.evaluate(GUARD_SETTLED, {"allow": list(ALLOW), "focus": state != "loading"})
            found += page.evaluate(STICKY_GUARD, {"allow": []})
            found += [{"kind": "no-name", "detail": html} for html in unnamed_controls(page)]
            if viewport == "phone":
                found += page.evaluate(PHONE_TARGETS)
        return found + axe_faults(page, self.axe, theme)


def axe_faults(page, axe, theme=THEMES[0]):
    """What axe-core finds, controls measured where nothing lies over them, and the controls no scrolling brings there."""
    page.evaluate(axe)
    if theme != THEMES[0]:
        return page.evaluate(AXE_RUN, AXE_CONTRAST)
    return page.evaluate(IN_THE_FREE, page.evaluate(AXE_RUN, AXE_RULES))


def shown_view(page):
    """What the app answered for this address: the page's own name, or restricted, desktop-only or unavailable."""
    main = page.locator("#main[data-loaded-view]")
    expect(main).to_have_count(1, timeout=PAGE_LOAD_MS)
    return main.get_attribute("data-loaded-view")


# What still waits or moves on the page, in words. A loading state is there, unseen, for its first 300 ms (loading.ts), so
# it counts wherever it would be seen. The app keeps its top line on for a moment after a page is ready.
BUSY = """checking => {
    const seen = selector => [...document.querySelectorAll(selector)].filter(node => node.checkVisibility({visibilityProperty: true}));
    return [...[...document.querySelectorAll('.loading')].filter(node => node.parentElement.checkVisibility({visibilityProperty: true})),
            ...seen(checking), ...seen('[aria-busy=true]'), ...seen('.top-progress.on')].map(node => node.className || node.tagName)
        .concat(document.getAnimations().filter(one => one.playState === 'running' && one.effect?.getTiming().iterations !== Infinity)
            .map(one => 'animation ' + (one.animationName || one.transitionProperty || ''))); }"""


def settled(page, tries=20):
    """Nothing waits, and nothing starts to once the last read has answered: one read may lead to the next."""
    for _ in range(tries):
        try:
            page.wait_for_function(f"checking => !({BUSY})(checking).length", arg=CHECKING, timeout=PAGE_LOAD_MS)
        except PlaywrightTimeoutError:
            raise AssertionError(f"The page never settles: {page.evaluate(BUSY, CHECKING)}") from None
        reads_settled(page)
        if not page.evaluate(BUSY, CHECKING):
            fonts_ready(page)
            return
    raise AssertionError(f"The page keeps starting new work: {page.evaluate(BUSY, CHECKING)}")


@contextmanager
def whole_page(page):
    """The window as tall as the page, so a footer fixed to its lower edge ends the picture instead of crossing it."""
    window = page.viewport_size
    height = page.evaluate("() => document.documentElement.scrollHeight")
    if height > window["height"]:
        page.set_viewport_size({"width": window["width"], "height": height})
    try:
        yield
    finally:
        page.set_viewport_size(window)


def still(page, tries=6):
    """The page once two pictures in a row are the same, and whether that ever happened."""
    def take():
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        return page.screenshot(full_page=True, animations="disabled", caret="hide")
    last = take()
    for _ in range(tries):
        image = take()
        if image == last:
            return image, True
        last = image
    return last, False


def write_records(out, name, records):
    (Path(out) / f"{name}.json").write_text(json.dumps(records, indent=1), encoding="utf-8")
