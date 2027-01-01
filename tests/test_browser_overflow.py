"""Layout guard: nothing overflows its box, covers its neighbour, scrolls the page sideways or cuts a focus ring — on
every page and key state (tabs, Configuration sections, Schedule views, the item panels), for every role, at 1440,
1024, 390 and 320 pixels wide, light and dark, with adversarial data (very long and Arabic names, clinics, tags, notes,
attachments, 3-digit counts). The checks are tests/overflow_guard.js; deliberate cases are in ALLOW with a reason.

OVERFLOW_REPORT=<file>: write every finding there and do not fail (to survey a change).
OVERFLOW_SHOTS=<folder>: a screenshot of each state at each width (to look at a fix)."""
from .browser_seed import seeded
from .conftest import sqlite_harness
import itertools
import json
import os
import re
from pathlib import Path
from typing import NamedTuple

import pytest
from playwright.sync_api import expect, TimeoutError as PlaywrightTimeout
from sqlalchemy import insert, update

from apps.api import models as m
from apps.api.db import transaction
from .conftest import grant_branding_editor
from .governance_support import identity
from .legend_guard import KEY_FITTED
from .test_browser import browser, expect_loaded, live_server, sign_in, navigate, new_context, open_app, fonts_ready, route_fetch  # noqa: F401

from .test_browser import DRAFT_CHIP, draft_chip  # noqa: F401
pytestmark = pytest.mark.browser
GUARD = Path(__file__).with_name('overflow_guard.js').read_text(encoding='utf-8')
# What fits itself to its room does so in the frame after a size report, all through the client's one observer (loading.ts
# observeSize). A report needs a drawn frame, while the tests' clock runs requestAnimationFrame as a 16 ms timer (two can
# pass before one is drawn): so the guard asks for a report of its own, which comes after the client's, then gives a frame;
# twice, as one fit can resize another part. A live refresh can still put in a new bar or key after that: these carry a
# mark once fitted (data-fitted, the key's width), waited for right before measuring. What never gets it is measured too.
GUARD_SETTLED = (
    "async (args) => {\n"
    "  const frame = () => new Promise(r => requestAnimationFrame(r));\n"
    "  const reported = () => new Promise(r => { const own = new ResizeObserver(() => { own.disconnect(); r(); });\n"
    "    own.observe(document.documentElement); });\n"
    "  for (let n = 0; n < 2; n++) { await reported(); await frame(); }\n"
    # The schedule's side panel slides in, and again when a width changes its place: measured where it comes to stand.
    "  await Promise.allSettled([...document.querySelectorAll('.rk-panel')].flatMap(p => p.getAnimations()).map(a => a.finished));\n"
    "  const fitted = " + KEY_FITTED + ";\n"
    "  const refitDue = () => [...document.querySelectorAll('.view-legend')].some(k => k.clientWidth && !fitted(k)) ||\n"
    "    [...document.querySelectorAll('.planner-bar,.page-actions')].some(b => b.clientWidth && !b.dataset.fitted);\n"
    "  const run = (\n" + GUARD + "\n  );\n"
    "  const found = await run({...args, due: refitDue});\n"
    "  if (args.focus) document.querySelector('.sidebar')?.dispatchEvent(new MouseEvent('mouseleave'));\n"
    "  return found;\n"
    "}"
)
WIDTHS = (1440, 1024, 390, 320)
CHECK_WIDTHS = (320, 390, 1024, 1440)
# The planners here; the other roles in test_browser_overflow_roles.py (two files: CI shards split by file).
ROLES = ('admin', 'coordinator', 'approver')
# selector -> why it may overflow / overlap. Keep this short: fix the cause instead.
ALLOW = {
    '.chip-x': 'its hit area is widened by an invisible ::before (WCAG 2.5.8 target size), not drawn',
    '.rl-tick': 'a 2px tick on the rule range bar with its number centred over it',
    **dict.fromkeys(('button.health-pill', 'button.rp', '.dt-chip', '.iss-chip', 'button.iss-mark',
                     '.dt-card button.pill-more'),
                    'on a phone its 44 px target is a centred invisible ::after (app.css › Touch targets), not drawn'),
    '.app-footer :is(button,a[href])': 'on a phone its 44 px target is a centred invisible ::after (the footer stays one line)',
    '.sd-bar.runs-on': 'a short Day bar: its words run on into the free time after it, never over the next bar '
                       '(bounded in test_browser_schedule_clarity.py)',
    'input.switch': 'its 24 px target (44 px on a phone) is a centred invisible ::before; ::after is the knob',
}
LONG = "Dr Luca Irwin synthetic overflow fixture synthetic overflow fixture synthetic overflow fixture"
ARABIC = 'د. عبدالودود بن النخلي بن عبدالقهار الرملي'
WORD = 'Supercalifragilisticexpialidociousclinicname'  # one unbreakable word


@seeded
def adversarial(h):
    """The seed department renamed to the longest names people type, plus Arabic, an unbreakable word, a person with
    many tags, long notes, an attachment between the two longest names and 100+ audit events."""
    s = h.seed
    a, b, c = s['people']
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Person).where(m.Person.id == a).values(display_name=LONG, title='Consultant in Department A, Clinical Lead',
                                                                   directory_section='Urgent care and walk-in services, ground floor east wing'))
        db.execute(update(m.Person).where(m.Person.id == b).values(display_name=ARABIC))
        db.execute(update(m.Person).where(m.Person.id == c).values(display_name=WORD))
        db.execute(update(m.Service).where(m.Service.id == s['services'][0]).values(name='Continuity of care and chronic disease management clinic (adult, extended hours)'))
        db.execute(update(m.Service).where(m.Service.id == s['services'][1]).values(name='عيادة المراجعة والمتابعة للأمراض المزمنة'))
        db.execute(update(m.Location).where(m.Location.id == s['locations'][0]).values(name='North consulting room ' + WORD))
        db.execute(update(m.AssignmentType).where(m.AssignmentType.id == s['type']).values(name='Extended clinical review session with supervision and teaching'))
        db.execute(update(m.Category).where(m.Category.id == s['category']).values(name='Senior registrar practitioners (family medicine track, year 4+)'))
        for role, ident in s['identities'].items():
            db.execute(update(m.Identity).where(m.Identity.id == ident).values(display_name=f'rota-{role} (test) with a much longer display name than usual'))
        # 120 audit events: 3-digit counts in Recent changes and the audit log.
        actions = ('department.settings', 'catalogue.update', 'tag.members', 'department.display')
        db.execute(insert(m.AuditEvent), [{'department_id': s['department_id'], 'actor_id': s['identities'][('admin', 'coordinator')[k % 2]],
                                           'action': actions[k % 4], 'target_id': s['department_id'], 'detail': {}, 'correlation_id': f'overflow-{k}',
                                           'reason': 'Synthetic long reason ' + WORD} for k in range(120)])
    tags = [h.configure('tags', {'name': f'Very_long_tag_name_{k:03}xy', 'labels': ['people', 'services']})['record'] for k in range(4)]
    for tag in tags:
        h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': a}, {'kind': 'services', 'id': s['services'][0]}], 'reason': 'Synthetic'}, tag['id'], tag['revision'])
    h.configure('mentorships', {'person_id': a, 'mentor_id': b, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'strength': 'required',
                                'assignment_type_ids': [s['type']]}, role='coordinator')
    grant_branding_editor(h)
    me = h.get('admin', '/api/me')
    h.command('admin', 'department.settings', {'department_name': 'Department A — Extended Hours Department (North)',
              'department_revision': me['department']['revision'], 'organisation_name': 'Example Organisation',
              'timezone': 'Etc/GMT-2', 'week_start': 6, 'reason': 'Synthetic long department name'}, me['department']['id'], me['organisation']['revision'])
    note = 'A long private reason that keeps going: ' + 'conference travel and family commitments, ' * 6 + WORD
    for k in range(3):
        h.request = h.command('staff', 'request.create', {'person_id': a, 'start': f'2026-10-{12 + k}T08:00:00+02:00', 'end': f'2026-10-{12 + k}T17:00:00+02:00',
                                              'private_reason': note})['record']
    w = h.workspace('Draft rota with a very long name for the overflow checks ' + WORD, '2026-10-04', '2026-11-01')
    for day in range(4, 11):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=[a, b] if day % 2 else [c])['workspace']
        w = h.shift(w, f'2026-10-{day:02}T13:00:00+02:00', f'2026-10-{day:02}T17:00:00+02:00', people=[], service=1, location=1)['workspace']
    h.policy({'kind': 'maximum_participants', 'maximum': 3}, scope={'service_ids': [s['services'][0]]})
    identity(h, 'programme', ['programme_lead'])
    return w


def settle(page):
    fonts_ready(page)
    page.wait_for_function('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))')


def test_settle_times_out_when_animation_frames_stop(chromium, monkeypatch):
    context = chromium.ensure().new_context()
    try:
        page = context.new_page()
        page.set_default_timeout(100)
        monkeypatch.setattr(__name__ + '.fonts_ready', lambda _: None)
        page.evaluate('window.requestAnimationFrame = () => 0')
        with pytest.raises(PlaywrightTimeout):
            settle(page)
    finally:
        context.close()


class Guard:
    def __init__(self, page, role):
        self.page, self.role, self.found, self._fonts_checked = page, role, {}, False

    def check(self, state):
        """Every width, light and dark, of what is on screen now."""
        page = self.page
        if not self._fonts_checked:
            fonts_ready(page)
            self._fonts_checked = True
        page.mouse.move(160, 1)  # inside every width (320..1440), clear of the collapsed sidebar and hover tooltips
        page.keyboard.press('Shift')  # keyboard modality: a focused control draws its :focus-visible ring
        for width in CHECK_WIDTHS:
            page.set_viewport_size({'width': width, 'height': 900})
            if page.locator('#main.page').count():
                page.evaluate('() => new Promise(r => requestAnimationFrame(r))')
                expect(page.locator('#main.page[data-loaded-view]')).to_have_count(1, timeout=20000)
                wait_for_checks(page)
            for scheme in ('dark', 'light'):
                page.emulate_media(color_scheme=scheme)
                focus = scheme == 'light'  # ring geometry does not change with the theme
                for f in page.evaluate(GUARD_SETTLED, {'allow': list(ALLOW), 'focus': focus}):
                    self.found.setdefault((state, f['kind'], f['where'], f['detail']), []).append(f'{width}{scheme[0]}')
                if os.getenv('OVERFLOW_SHOTS') and scheme == 'light':
                    folder = Path(os.environ['OVERFLOW_SHOTS']); folder.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(folder / f'{self.role}-{re.sub(r"[^\w]+", "_", state)}-{width}.png'))

    def lines(self):
        return [f'{self.role} | {state} | {kind} | {where} | {detail} | at {",".join(at)}' for (state, kind, where, detail), at in self.found.items()]


OPENED = '.dock-panel, [role=dialog]:visible'


def open_first_row(page, guard, state):
    """The first item of the list on screen opens (a person, request, tag or rule in its side panel; a record in its
    form): checked with each of its tabs, then closed."""
    row = page.locator('#main .rule-item .rl-text, #main .dt-body tbody tr.dt-open strong, #main .dt-body .dt-card.dt-open strong').first
    if not row.count() or not row.is_visible():
        return
    row.click()
    opened = page.locator(OPENED).last
    expect(opened).to_be_visible(timeout=3000)
    guard.check(state + ' › opened')
    tabs = opened.get_by_role('tab')
    for k in range(1, tabs.count()):
        tabs.nth(k).click()
        guard.check(f'{state} › opened › {tabs.nth(k).inner_text().splitlines()[0]}')
    page.keyboard.press('Escape')
    if page.locator(OPENED).count():  # a dialog whose Escape asks first: its own Close / Cancel
        page.locator(OPENED).last.get_by_role('button', name=re.compile(r'^(Close|Cancel)')).first.click()
    expect(page.locator(OPENED)).to_have_count(0)


@pytest.mark.parametrize('layout', ['table', 'cards'])
def test_open_first_row_skips_group_headings_and_noninteractive_rows(browser, monkeypatch, layout):
    context = new_context(browser)
    page = context.new_page()
    if layout == 'table':
        rows = '<table><tbody><tr class="dt-group" data-click="group"><td><strong>Group heading</strong></td></tr>' \
               '<tr data-click="read-only"><td><strong>Read-only record</strong></td></tr>' \
               '<tr class="dt-open" data-click="opener"><td><strong>Openable record</strong></td></tr></tbody></table>'
    else:
        rows = '<div class="dt-group" data-click="group"><strong>Group heading</strong></div>' \
               '<div class="dt-card" data-click="read-only"><strong>Read-only record</strong></div>' \
               '<div class="dt-card dt-open" data-click="opener"><strong>Openable record</strong></div>'
    try:
        page.set_content('<main id="main"><div class="dt-body">' + rows + '</div></main>'
                         '<template id="panel"><div class="dock-panel" role="dialog" aria-label="Opened record" data-tab="Summary">'
                         '<div role="tablist"><button role="tab">Summary</button><button role="tab">Details</button></div>'
                         '<button>Close</button></div></template>')
        page.evaluate("""() => {
            window.clicked = [];
            document.querySelectorAll('[data-click]').forEach(row => row.addEventListener('click', () => {
                window.clicked.push(row.dataset.click);
                if (row.dataset.click !== 'opener') return;
                document.body.append(document.querySelector('#panel').content.cloneNode(true));
                const panel = document.querySelector('.dock-panel');
                panel.querySelectorAll('[role=tab]').forEach(tab => tab.addEventListener('click', () => {
                    panel.dataset.tab = tab.textContent;
                }));
                panel.querySelector(':scope > button').addEventListener('click', () => panel.remove());
            }));
            document.addEventListener('keydown', e => { if (e.key === 'Escape') document.querySelector('.dock-panel')?.remove(); });
        }""")
        checks = []
        guard = Guard(page, 'synthetic')
        def checked(state):
            panel = page.get_by_role('dialog', name='Opened record')
            expect(panel).to_be_visible()
            expect(panel).to_have_attribute('data-tab', 'Details' if checks else 'Summary')
            checks.append(state)
        monkeypatch.setattr(guard, 'check', checked)
        open_first_row(page, guard, 'collection')
        assert page.evaluate('window.clicked') == ['opener']
        assert checks == ['collection › opened', 'collection › opened › Details']
        expect(page.get_by_role('dialog', name='Opened record')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('layout', ['table', 'cards'])
def test_open_first_row_fails_when_an_interactive_record_does_not_open(browser, monkeypatch, layout):
    context = new_context(browser)
    page = context.new_page()
    row = ('<table><tbody><tr class="dt-open"><td><strong>Broken record</strong></td></tr></tbody></table>'
           if layout == 'table' else '<div class="dt-card dt-open"><strong>Broken record</strong></div>')
    try:
        page.set_content('<main id="main"><div class="dt-body">' + row + '</div></main>')
        page.evaluate("""() => {
            window.clicked = false;
            document.querySelector('.dt-open').addEventListener('click', () => { window.clicked = true; });
        }""")
        checks = []
        guard = Guard(page, 'synthetic')
        monkeypatch.setattr(guard, 'check', checks.append)
        with pytest.raises(AssertionError, match='visible'):
            open_first_row(page, guard, 'broken collection')
        assert page.evaluate('window.clicked')
        assert checks == []
    finally:
        context.close()


CHECKING = (
    '.health-pill.checking, '
    '.app-footer [data-check-line], '
    '.app-footer .long-work, '
    '.app-footer .fix-checking, '
    '.wk-status .spinner, '
    '.wk-pending, '
    '#schedule-view[data-reading]'
)


def wait_for_checks(page):
    """Wait until any active rota read or background check finishes and findings are drawn."""
    expect(page.locator(CHECKING)).to_have_count(0, timeout=20000)
    # Insights draws its answers after the page counts as loaded: at the first width there were only placeholders to measure.
    expect(page.locator('#main .fx-section[aria-busy=true]')).to_have_count(0, timeout=20000)


def crawl(page, guard, address, turn=(0, 1)):
    """A page, each of its tabs (or Configuration sections), and the first item of each list. With `turn` (k, n) every one
    of them is opened in the same order, and those whose number is k, counted in turns of n, are checked."""
    stops = itertools.count()

    def check(state):
        if next(stops) % turn[1] == turn[0]:
            guard.check(state)
            open_first_row(page, guard, state)
    navigate(page, address)
    wait_for_checks(page)
    check(address)
    tabs = page.locator('#main [role=tablist]').first.get_by_role('tab')
    sections = page.locator('#main nav.config-nav button')  # Configuration areas and sections, Programmes' lists
    for items in (tabs, sections):
        for k in range(1 if items is tabs else 0, items.count()):
            if k >= items.count():  # a tab drew a page with fewer of them
                break
            state = f'{address} › {items.nth(k).inner_text().splitlines()[0]}'
            items.nth(k).click()
            wait_for_checks(page)
            check(state)


SCHEDULE = ('schedule/month', 'schedule/week', 'schedule/day', 'schedule/people', 'schedule/coverage', 'schedule/list', 'schedule/year')


def surfaces(page):
    """The pages this role's sidebar offers, with the tabs of merged pages as their own addresses."""
    routes = page.locator('.sidebar [data-route]').evaluate_all('bs => bs.map(b => b.dataset.route)')
    out = []
    for r in routes:
        if r == 'schedule':
            out += SCHEDULE
        elif r in ('insights', 'access', 'system'):
            out.append(r)  # its tabs are crawled
        else:
            out.append(r)
    return out + ['inbox']


class Part(NamedTuple):
    """One of the cases that share a role's pages between them: a part of the pages, or of Configuration's many sections."""
    number: int
    pages: int
    configuration: int = 0  # how many parts Configuration has for itself; 0: it is a page like the others

    def __str__(self):
        k = self.number - self.pages
        return f'pages {self.number + 1} of {self.pages}' if k < 0 else f'configuration {k + 1} of {self.configuration}'

    def crawl(self, page, guard):
        addresses, k = surfaces(page), self.number - self.pages
        if k >= 0:
            assert 'configuration' in addresses
            crawl(page, guard, 'configuration', (k, self.configuration))
            return
        for address in [a for a in addresses if not (self.configuration and a == 'configuration')][self.number::self.pages]:
            crawl(page, guard, address)


def parts(pages, configuration=0):
    return [Part(number, pages, configuration) for number in range(pages + configuration)]


WHOLE = Part(0, 1)


@pytest.fixture(scope='module')
def _adversarial_server(tmp_path_factory, database_template, scenario_cache, request):
    """One adversarial database and real API shared across the read-only planner overflow sweeps."""
    harnesses = sqlite_harness(tmp_path_factory.mktemp('overflow-adversarial'), database_template)
    harness = next(harnesses)
    harness.cached_scenario = lambda build, *args, **kw: scenario_cache(harness, build, args, kw)
    w = adversarial(harness)
    environment = pytest.MonkeyPatch()
    server = live_server.__wrapped__(harness, environment, tmp_path_factory.mktemp('overflow-adversarial-server'), request)
    try:
        origin = next(server)
        environment.undo()
        yield harness, origin, w, harness.request['id']
    finally:
        environment.undo()
        next(server, None)
        next(harnesses, None)


@pytest.fixture
def adversarial_server(browser, _adversarial_server):
    harness, origin, w, request_id = _adversarial_server
    browser.harness = harness
    return origin, w, request_id


# As many parts as keep each case short: an administrator has the most pages and every section of Configuration.
@pytest.mark.parametrize('role, part', [(role, part) for role, cut in zip(ROLES, (parts(5, 4), parts(5), parts(2)), strict=True) for part in cut], ids=str)
def test_no_page_overflows_overlaps_or_clips(browser, adversarial_server, role, part):
    origin, w, request_id = adversarial_server
    sweep(browser, origin, None, role, part, prepared=(w, request_id))


def sweep(browser, live_server, h, role, part=WHOLE, *, prepared=None):
    w, request_id = prepared if prepared is not None else (adversarial(h), h.request['id'])
    context, page = sign_in(browser, live_server, role)
    guard = Guard(page, role)
    try:
        part.crawl(page, guard)
        if part.number == 0:
            sweep_open_items(page, guard, role, w, request_id)
    finally:
        context.close()
    lines = guard.lines()
    if os.getenv('OVERFLOW_REPORT'):
        with open(os.environ['OVERFLOW_REPORT'], 'a', encoding='utf-8') as out:
            out.write('\n'.join(lines) + '\n')
        return
    assert not lines, '\n'.join(lines)


def sweep_open_items(page, guard, role, w, request_id):
    """What no address of the sidebar shows: an open draft, a request opened by its address and the account menu."""
    if role in ('admin', 'coordinator', 'approver', 'auditor'):
        navigate(page, f'planner/{w["id"]}')
        wait_for_checks(page)
        guard.check('schedule draft')
    if role == 'coordinator':
        # L7: a docked panel narrows the page column; the Week's day heads and toolbar fit what is left.
        from .test_browser_sticky import open_fix_list
        navigate(page, f'schedule/week?draft={w["id"]}')
        wait_for_checks(page)
        open_fix_list(page)
        # Add session lives outside the collection toolbar in the Schedule header bar (never stranded in the toolbar).
        expect(page.locator('.planner-toolbar .add-session')).to_have_count(0)
        expect(page.locator('.planner-bar .add-session')).to_be_visible()
        guard.check('schedule week with the Fix list docked')
        page.keyboard.press('Escape')
    if role in ('admin', 'coordinator', 'approver', 'staff'):
        page.evaluate("id => location.hash = 'requests?open=' + id", request_id)
        expect(page.locator('.dock-panel')).to_be_visible()
        guard.check('request panel')
        page.keyboard.press('Escape')
    page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
    guard.check('account menu')
    page.keyboard.press('Escape')


def test_home_subtitle_fits_beside_the_greeting(browser, adversarial_server):
    """The long department name stays readable alongside the greeting at both desktop widths."""
    origin, _, _ = adversarial_server
    context, page = sign_in(browser, origin, 'coordinator', route='home')
    try:
        title = page.locator('.topbar h1')
        subtitle = page.locator('.topbar .page-sub')
        expect(subtitle).to_contain_text('Extended Hours Department (North)')
        fonts_ready(page)
        for width in (1024, 1440):
            page.set_viewport_size({'width': width, 'height': 900})
            for label in (title, subtitle):
                expect(label).to_be_visible()
                assert label.evaluate('e => e.scrollWidth <= e.clientWidth + 1'), (width, label)
            assert page.locator('.topbar').evaluate('e => e.scrollWidth <= e.clientWidth + 1'), width
    finally:
        context.close()


def test_sign_in_page(browser, live_server):
    context = new_context(browser)
    page = open_app(context, live_server)
    try:
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        guard = Guard(page, 'signed-out')
        guard.check('sign in')
        page.get_by_label('Username or email', exact=True).fill(LONG)
        guard.check('sign in, long username')
    finally:
        context.close()
    assert not guard.lines() or os.getenv('OVERFLOW_REPORT'), '\n'.join(guard.lines())


# A docked panel beside the Schedule (LEAD-UIUX, 7 Nov 2026: a live trace measured the planner 144 px wider than a
# 1280 window with the selection panel open). By the layout (app.css), it cannot happen:
# - Above 1180 px, .planner-body is a row of .planner-main (flex:1, min-width:0, size-contained) and one flex:none panel.
#   Its width is set by side_panel.ts so the page beside it keeps 360 px.
# - The session panel and the selection panel are one slot: opening either closes the other (planner_week onPanel →
#   unpin; planner_rules pin → onOpen → closeWeekPanel).
# - At 1180 px and below, panels stack; at 1100 px and below, the Schedule's side panel is a fixed overlay.
# This proves it on both layouts that dock them, so a future min-width cannot break it unnoticed.
SIDEWAYS = """s => {const d=document.documentElement,p=document.querySelector(s);
  return {page:d.scrollWidth,room:d.clientWidth,right:p?Math.round(p.getBoundingClientRect().right):null};}"""


def no_sideways(page, panel):
    expect(page.locator(panel).first).to_be_visible()
    got = page.evaluate(SIDEWAYS, panel)
    assert got['page'] <= got['room'], f'{panel}: the page scrolls sideways {got}'
    assert got['right'] is not None and got['right'] <= got['room'], f'{panel}: its right edge is off screen {got}'


@pytest.mark.parametrize('width', [1280, 1024])
@pytest.mark.parametrize('layout', ['week', 'coverage'])
def test_a_docked_schedule_panel_never_pushes_the_page_sideways(browser, live_server, h, layout, width):
    from .test_browser_qa_planner import checked_rota, settled
    w, _ = checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900})
    try:
        navigate(page, f"schedule/{layout}/2026-10-04?edit={w['id']}"); settled(page)
        view = page.locator('#schedule-view')
        # The session panel: a person's chip (Week), or a session in a Coverage cell's popover.
        if layout == 'week':
            view.locator(f'.wk-grid {DRAFT_CHIP}').first.click()
        else:
            view.locator('button.cov-cell').first.click()
            page.locator('.cov-popover .ag-item').first.click()
        no_sideways(page, '.wk-panel')
        # The selection panel, which replaces it: Ctrl+click a row head (Week) or a session in the popover (Coverage).
        if layout == 'week':
            view.locator('.wk-rowhead.rk-pinnable').first.click(modifiers=['Control'])
        else:
            view.locator('button.cov-cell').first.click()
            page.locator('.cov-popover .ag-item').first.click(modifiers=['Control'])
        no_sideways(page, '.rk-panel')
    finally:
        context.close()


def test_an_answers_help_button_stands_beside_its_words(browser, adversarial_server):
    """Insights leads with the answer and its "?": at phone widths and beside a panel the words wrap, the button keeps its
    size on their line, and nothing lies over anything, whatever the answer is."""
    def people(rows, *states, share=False):
        return [{**rows[0], 'person_id': f'{rows[0]["person_id"][:-4]}{n:04}', 'status': state, 'expected': 4 + n * share} for n, state in enumerate(states)]
    answers = {'Everyone is within the goal': (['within'] * 3, False), '1 person is within the goal': (['within'], False),
               '45 of 45 outside the goal: 23 over, 22 under': (['above'] * 23 + ['below'] * 22, False),
               '44 of 45 under the minimum': (['within'] + ['below'] * 44, True)}  # with a badge: how it is shared
    now, used = {}, set()

    def answered(route):
        response = route_fetch(route)
        body = response.json()
        goal = next((g for g in body.get('goals') or [] if g.get('people') and not g.get('pairs')), None)
        if goal is None:  # no rota to answer for yet: the page asks again for the one it finds
            return route.fulfill(response=response, body=json.dumps(body))
        states, share = answers[now['text']]
        goal.update(people=people(goal['people'], *states, share=share), **({'aim': 'equal_share', 'share_by': 'available_days'} if share else {}))
        body['goals'] = [goal]
        used.add(now['text'])
        route.fulfill(response=response, body=json.dumps(body))
    origin, w, _ = adversarial_server
    context, page = sign_in(browser, origin, 'coordinator', route='inbox')
    try:
        page.route('**/api/fairness/goals?**', answered)
        for text in answers:
            now['text'] = text
            page.set_viewport_size({'width': 1440, 'height': 900})
            page.evaluate("location.hash = 'inbox'")
            expect_loaded(page, 'inbox')
            page.reload()
            expect_loaded(page, 'inbox')
            # Nothing is published here: Insights is about the draft last open on the Schedule.
            navigate(page, f'schedule/week?draft={w["id"]}')
            wait_for_checks(page)
            navigate(page, 'insights')
            wait_for_checks(page)
            row = page.locator('#main .fx-verdict-words')
            expect(row).to_be_visible()
            assert text in used, 'the page shows an answer of its own'
            expect(row.locator('strong')).to_have_text(text)
            expect(row.locator('.badge')).to_have_count(int(answers[text][1]))
            for width in (320, 360, 390, 1024):
                page.set_viewport_size({'width': width, 'height': 900})
                found = [f for f in page.evaluate(GUARD_SETTLED, {'allow': list(ALLOW), 'focus': False}) if 'fx-' in f['where'] + f['detail']]
                assert not found, (text, width, found)
                words, button = row.locator('strong').bounding_box(), row.get_by_role('button', name='About this goal').bounding_box()
                assert min(button['width'], button['height']) >= (44 if width < 721 else 24), (text, width, button)
                assert button['x'] >= words['x'] + words['width'] and button['y'] < words['y'] + words['height'] and words['y'] < button['y'] + button['height'], (text, width, words, button)
    finally:
        context.close()


# One word longer than its place: a name with nowhere to break is what pushes a column, a panel's head or a chip apart.
ONE_WORD = WORD + 'departmentoutpatients'


def test_a_name_of_one_long_word_stays_in_its_place(browser, live_server, h):
    """The Day's row heads, the session panel's title and the Replace panel, with a clinic and a duty of one long word."""
    from .test_browser_qa_planner import settled
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Service).where(m.Service.id == h.seed['services'][0]).values(name=ONE_WORD))
        db.execute(update(m.AssignmentType).where(m.AssignmentType.id == h.seed['type']).values(name=ONE_WORD))
        db.execute(update(m.Person).where(m.Person.id == h.seed['people'][1]).values(display_name=ONE_WORD))
    w = h.shift(h.workspace('One long word'), people=[h.seed['people'][0]])['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    guard, view = Guard(page, 'coordinator'), page.locator('#schedule-view')

    def look(state):
        page.mouse.move(160, 1)
        for width in (1440, 1024):
            page.set_viewport_size({'width': width, 'height': 900})
            for f in page.evaluate(GUARD_SETTLED, {'allow': list(ALLOW), 'focus': True}):
                guard.found.setdefault((state, f['kind'], f['where'], f['detail']), []).append(str(width))
            if os.getenv('OVERFLOW_SHOTS'):
                page.screenshot(path=os.path.join(os.environ['OVERFLOW_SHOTS'], f'one-word-{state}-{width}.png'))
        page.set_viewport_size({'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/day/2026-10-04?edit={w['id']}"); settled(page)
        look('day')
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}"); settled(page)
        view.locator('.wk-cell[data-session]').first.click(position={'x': 4, 'y': 4})
        panel = page.locator('.rk-panel')
        title = panel.get_by_role('heading', level=2)
        expect(title).to_contain_text(ONE_WORD)
        assert title.evaluate('x => x.scrollWidth <= x.clientWidth + 1 && x.scrollHeight <= x.clientHeight + 1'), 'the title is cut'
        expect(panel.get_by_role('button', name='Close panel (Esc)', exact=True)).to_be_visible()
        look('session')
        panel.get_by_role('button', name='Open session', exact=True).click()
        expect(page.locator('.wk-panel')).to_contain_text(ONE_WORD)
        look('session opened')
        page.keyboard.press('Escape')
        view.locator(draft_chip(h.seed['people'][0])).first.focus()
        page.keyboard.press('Shift+F10')
        page.get_by_role('menuitem', name=re.compile('^Replace')).click()
        expect(page.locator('.wk-panel')).to_contain_text(ONE_WORD)
        look('replace')
    finally:
        context.close()
    assert not guard.lines(), '\n'.join(guard.lines())


# X3 (live verify 235391b): a Fix list row's words were squeezed to 49 px, one word per line ("sessio n"), beside its two
# actions in the 440 px dock. The row wraps its actions under the words instead: the words keep at least 12 ch and no
# word is broken, in the dock (desktop) and on the phone's Fix list page (390).
LONG_CAUSE = 'The duty type was edited after this session was added — refresh the session to use the new settings'
ROW_WORDS = """rows => rows.map(t => {
  const probe = document.createElement('span'); probe.textContent = '0'.repeat(12); t.append(probe);
  const ch12 = probe.getBoundingClientRect().width; probe.remove();
  const strong = t.querySelector('strong'), node = strong && strong.firstChild, broken = [];
  if (node && node.nodeType === 3) {
    const text = node.textContent; let at = 0;
    for (const word of text.split(/\\s+/)) { const i = text.indexOf(word, at); at = i + word.length;
      if (!word) continue; const r = document.createRange(); r.setStart(node, i); r.setEnd(node, i + word.length);
      if (r.getClientRects().length > 1) broken.push(word); }
  }
  return {width: t.getBoundingClientRect().width, ch12, broken};
})"""


@pytest.mark.parametrize('where', ['dock-1440', 'phone-390'])
def test_fix_list_row_words_keep_a_readable_width(browser, live_server, h, where):
    from .test_browser import open_rota
    from .test_browser_fix_list import serve
    from .test_browser_fix_list_qa3 import open_panel
    w = h.shift(h.workspace('Fix list row width'), people=[])['workspace']
    size = {'width': 390, 'height': 844} if where == 'phone-390' else {'width': 1440, 'height': 900}
    context, page = sign_in(browser, live_server, 'coordinator', viewport=size)
    try:
        body = serve(page, w['id'])
        body['causes'][0]['sentence'] = LONG_CAUSE  # its action and its "Show evidence": two actions beside the words
        if where == 'phone-390':
            navigate(page, f'schedule/issues?draft={w["id"]}')
            rows = page.locator('#main .fix-page li[data-cause] > .fix-row .home-need-text')
        else:
            open_rota(page, w['id'])
            rows = open_panel(page).locator('li[data-cause] > .fix-row .home-need-text')
        expect(rows.first).to_contain_text(LONG_CAUSE)
        for r in rows.evaluate_all(ROW_WORDS):
            assert r['width'] >= r['ch12'] - 1, r  # at least 12 ch
            assert not r['broken'], r  # no word split across lines
    finally:
        page.unroute_all(behavior='ignoreErrors')

MENU_PROBE = r'''([longLabel, longHint, shortHint]) => {
  // The shared menu's own markup and classes (dom.ts menuItem: icon, label, hint), placed as a popover is.
  const pop = document.createElement('div');
  pop.className = 'popover menu-list'; pop.setAttribute('role', 'menu');
  pop.style.setProperty('left', '8px'); pop.style.setProperty('top', '8px');
  const item = (label, hint, disabled) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'menu-item'; b.setAttribute('role', 'menuitem'); if (disabled) b.disabled = true;
    const icon = document.createElement('span'); icon.className = 'icon';
    const text = document.createElement('span'); text.textContent = label;
    b.append(icon, text);
    if (hint) { const h = document.createElement('span'); h.className = 'hint'; h.textContent = hint; b.append(h); }
    return b;
  };
  pop.append(item(longLabel, shortHint, false), item(longLabel, longHint, true), item('Open rule', '', false));
  document.body.append(pop);
  const box = pop.getBoundingClientRect(), problems = [];
  for (const span of pop.querySelectorAll('.menu-item > span:not(.icon)')) {
    const node = span.firstChild, words = node.textContent.split(' ');
    let at = 0;
    for (const w of words) {
      const r = document.createRange(); r.setStart(node, at); r.setEnd(node, at + w.length); at += w.length + 1;
      const tops = new Set([...r.getClientRects()].map(x => Math.round(x.top)));
      if (tops.size > 1) problems.push(`"${w}" breaks across lines in "${node.textContent}"`);
      for (const x of r.getClientRects()) if (x.right > box.right + 0.5 || x.left < box.left - 0.5) problems.push(`"${w}" is cut by the menu`);
    }
    if (span.scrollWidth > span.clientWidth + 1) problems.push(`"${node.textContent}" overflows its box`);
  }
  pop.remove();
  return problems;
}'''


@pytest.mark.parametrize('width', [1440, 390])
def test_a_menu_item_shows_its_whole_label_and_hint_without_breaking_a_word(browser, live_server, width):
    """UX-RULE-LINES review, issue 1: the shared menu's hint never wrapped, so "Make stricter for this rota" broke over 4
    lines and a disabled reason was cut mid-word. A long label keeps its words whole, a long disabled reason wraps beneath
    it, and nothing is cut by the menu, at 1440 and 390."""
    context = new_context(browser, {'width': width, 'height': 900})
    try:
        page = open_app(context, live_server)
        page.wait_for_load_state('load')  # app.css applied (the sign-in page carries it)
        fonts_ready(page)
        problems = page.evaluate(MENU_PROBE, ['Make stricter for this rota',
                                              'It has no number to make stricter here; the department rule changes with approval.',
                                              '3 changes'])
        assert problems == [], problems
    finally:
        context.close()


def test_rules_topbar_wraps_cleanly_beside_docked_panel_and_opens_blueprints(browser, live_server, h):
    """Regression for #5722 + #5720: at 1024 px with a docked rule panel narrowing .workspace-shell to 360 px, the Rules
    topbar wraps its page actions onto row 2 without overflowing header.topbar, keeps the heading whole and zero inline
    [style] attributes, restores single-row layout on close, and keeps Blueprints clickable."""
    h.policy({'kind': 'maximum_participants', 'maximum': 3}, scope={'service_ids': [h.seed['services'][0]]})
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1024, 'height': 900})
    try:
        navigate(page, 'rules')
        wait_for_checks(page)
        topbar = page.locator('header.topbar')
        expect(topbar).not_to_have_class(re.compile(r'\bactions-wrapped\b'))

        # Opening a rule docks its side panel, shrinking the work column to 360 px.
        page.locator('#main .rule-item .rl-text').first.click()
        expect(page.locator('.dock-panel')).to_be_visible()
        expect(topbar).to_have_class(re.compile(r'\bactions-wrapped\b'))
        assert page.locator('header.topbar [style]').count() == 0
        page.mouse.move(160, 1)
        page.keyboard.press('Shift')
        for scheme in ('dark', 'light'):
            page.emulate_media(color_scheme=scheme)
            found = page.evaluate(GUARD_SETTLED, {'allow': list(ALLOW), 'focus': scheme == 'light'})
            assert not found, (scheme, found)

        # Blueprints remains fully clickable from the wrapped Rules topbar and opens Policy blueprints cleanly.
        page.locator('header.topbar .page-actions').get_by_role('button', name='Blueprints', exact=True).click()
        panel = page.locator('.dock-panel')
        expect(panel).to_be_visible()
        expect(panel.get_by_role('heading', name='Policy blueprints', exact=True)).to_be_visible()
        assert panel.locator('[style]').count() == 0

        # Closing the docked panel restores single-row layout.
        page.keyboard.press('Escape')
        expect(page.locator('.dock-panel')).to_have_count(0)
        expect(topbar).not_to_have_class(re.compile(r'\bactions-wrapped\b'))
    finally:
        context.close()
