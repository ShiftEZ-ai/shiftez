"""An open page follows the published rota it shows: the reader's access and the version in force."""
import re
import uuid
import weakref

import httpx
import pytest
from playwright.sync_api import expect

from .governance_support import identity
from .test_browser import TEST_PASSWORD, browser, draft_chip, holding, live_server, navigate, planner_tool, sign_in, wait_held  # noqa: F401
from .test_browser_schedule import show

pytestmark = pytest.mark.browser
WIDE = {'width': 1440, 'height': 900}
RELOADED = 60000  # the app started again and read its page: slow on a busy machine


def at(day, hour=8):
    return f'2026-10-{day:02}T{hour:02}:00:00+02:00'


def rota(h):
    """Version 1: person 0 on 6 October. The reader is person 1, on 7 October."""
    a, b, _ = h.seed['people']
    w = h.shift(h.workspace('October rota'), at(6), at(6, 12), people=[a])['workspace']
    w = h.shift(w, at(7), at(7, 12), people=[b])['workspace']
    return w, h.publish(w)['publication_id']


def reader(h, roles=('staff', 'coordinator')):
    who = identity(h, 'temporary-reader', list(roles), person=h.seed['people'][1])
    return next(b for b in h.get('admin', '/api/access')['bindings'] if b['identity_id'] == who and b['role'] == 'coordinator')


class Other:
    """Another person's HTTP session on the live server, so its stream announces each change at once."""
    def __init__(self, browser, origin, role):
        from .browser_seed import CSRF_COOKIE_NAMES, _cookie, auth_cache_valid
        self.origin = origin
        self.client = httpx.Client(base_url=origin, headers={'origin': origin}, timeout=30)
        self._finalizer = weakref.finalize(self, self.client.close)
        try:
            harness = getattr(browser, 'harness', None)
            cookies = getattr(harness, 'browser_auth', {}).get(role, {})
            if cookies and (harness is None or auth_cache_valid(harness, {role: cookies})):
                self.client.cookies.update(cookies)
                csrf = _cookie(cookies, CSRF_COOKIE_NAMES)
            else:
                reply = self.client.post('/auth/login', json={'username': role, 'password': TEST_PASSWORD})
                assert reply.is_success, f'Sign-in failed (HTTP {reply.status_code}): {reply.text}'
                csrf = _cookie(self.client.cookies, CSRF_COOKIE_NAMES)
            assert csrf, 'Missing CSRF cookie after sign-in'
            self.client.headers['x-csrf-token'] = csrf
        except BaseException:
            self.close()
            raise

    def close(self):
        self._finalizer()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def command(self, kind, payload, target=None, revision=None):
        reply = self.client.post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
                                 json={'kind': kind, 'payload': payload, 'target_id': target, 'expected_revision': revision})
        assert reply.is_success, reply.text
        return reply.json()


def revoke(admin, binding):
    admin.command('role.revoke', {'reason': 'Cover ended'}, binding['id'], binding['revision'])


def publish(coordinator, w):
    return coordinator.command('workspace.publish', {'reason': 'Independent test review decision'}, w['id'], w['revision'])['publication_id']


def moved(h, base):
    """An approved amendment that gives person 0's duty on 6 October to person 2."""
    w = h.workspace('October amendment', base=base)
    s = next(s for s in h.detail(w)['shifts'] if s['participants'][0]['person_id'] == h.seed['people'][0])
    c = h.seed['people'][2]
    w = h.command('coordinator', 'shift.update', {'shift_id': s['id'], 'workspace_id': w['id'], 'assignment_type_id': s['assignment_type_id'], 'location_id': s['location_id'],
        'service_ids': s['service_ids'], 'start': s['start'], 'end': s['end'], 'attributes': s['attributes'],
        'participants': [{'person_id': c, 'start': s['start'], 'end': s['end']}]}, revision=h.detail(w)['workspace']['revision'])['workspace']
    w = h.lifecycle(h.detail(w)['workspace'], 'submit')['workspace']
    return h.lifecycle(w, 'approve', 'approver')['workspace']


NO_ACCESS = 'You no longer have access to this rota.'
NEWER = 'A newer version was published.'
CURRENT = 'Show the current version'


def duty(page, h, person):
    return page.locator(f'#schedule-view {draft_chip(h.seed["people"][person])}:visible')


def week(page, h, query='', person=0):
    show(page, 'schedule/week/2026-10-06?edit=none' + query)
    expect(duty(page, h, person)).to_have_count(1)


def open_export(page):
    planner_tool(page, 'Export…')
    dialog = page.get_by_role('dialog', name='Print or export', exact=True)
    expect(dialog.locator('.export-actions .primary')).to_be_enabled()
    return dialog


@pytest.fixture
def reading(browser, live_server, h):
    """The reader's own page on version 1, with what it downloads; `end` takes the coordinator role away."""
    _, pub = rota(h)
    binding = reader(h)
    with Other(browser, live_server, 'admin') as admin:
        context, page = sign_in(browser, live_server, 'temporary-reader', viewport=WIDE, route='schedule/week/2026-10-06?edit=none')
        page.saved = []
        page.on('download', lambda d: page.saved.append(d.suggested_filename))
        page.end = lambda: revoke(admin, binding)
        page.publication = pub
        yield page


def only_their_own(page, h):
    """The reader keeps their own schedule; nothing of the team's stays."""
    expect(page.locator('.dock-panel, dialog[open], .popover')).to_have_count(0)
    expect(duty(page, h, 0)).to_have_count(0)
    expect(page.get_by_role('status').filter(has_text=NO_ACCESS + ' Your own schedule is still here.')).to_be_visible(timeout=RELOADED)
    expect(duty(page, h, 1)).to_have_count(1)


@pytest.mark.parametrize('surface', ['history', 'duty', 'search', 'menu', 'replace'])
def test_losing_access_clears_the_rota_whatever_is_open(reading, h, surface):
    page = reading
    week(page, h)
    if surface == 'history':
        planner_tool(page, 'Published versions…')
        expect(page.locator('.dock-panel .pub-versions')).to_be_visible()
    elif surface == 'menu':
        page.locator('.planner-toolbar').get_by_role('button', name=re.compile('^View settings')).click()
        expect(page.locator('.popover')).to_be_visible()
    elif surface == 'search':
        page.evaluate("""() => {const box = document.querySelector('.planner-toolbar input[type=search]');
            if (!box) document.querySelector('.planner-toolbar button[aria-label^=Search]').click();}""")
        page.locator('input[type=search]:visible').first.focus()
    else:
        duty(page, h, 0).click()
        expect(page.locator('.dock-panel [data-session-dock]')).to_be_visible()
        if surface == 'replace':
            page.locator('.dock-panel').get_by_role('button', name='Add a person', exact=True).click()
            expect(page.locator('.dock-panel .wk-cands [data-person], .dock-panel .wk-cands button').first).to_be_visible()
    page.end()
    only_their_own(page, h)


def test_losing_access_closes_a_prepared_export(reading, h):
    page = reading
    week(page, h)
    open_export(page)
    page.end()
    only_their_own(page, h)
    expect(page.locator('#export-print, .export-offscreen')).to_have_count(0)
    assert not page.saved


def test_losing_every_role_leaves_nothing_of_the_rota(browser, live_server, h):
    rota(h)
    binding = reader(h, roles=('coordinator',))
    with Other(browser, live_server, 'admin') as admin:
        context, page = sign_in(browser, live_server, 'temporary-reader', viewport=WIDE, route='schedule/week/2026-10-06?edit=none')
        week(page, h)
        dialog = open_export(page)
        revoke(admin, binding)
        expect(page.locator('main.login-layout')).to_contain_text('Your access was revoked.', timeout=30000)
        expect(dialog).to_have_count(0)
        expect(duty(page, h, 0)).to_have_count(0)


def test_a_change_under_way_ends_with_the_access(reading, h):
    page = reading
    week(page, h)
    duty(page, h, 0).click()
    page.locator('.dock-panel').get_by_role('button', name=re.compile('^Change .* on this session$')).click()
    with holding(page) as held:
        held.hold('**/api/commands')
        page.get_by_role('menuitem', name=re.compile('^Mark absent')).first.click()
        wait_held(page, held['**/api/commands'])
        page.end()
        expect(page.locator('.dock-panel')).to_have_count(0)
        expect(duty(page, h, 0)).to_have_count(0)
    only_their_own(page, h)
    expect(page.locator('.toast .toast-action')).to_have_count(0)
    expect(page.locator('.toast').filter(has_text='The change you were saving was not saved.')).to_have_count(1)


def test_words_typed_in_a_form_are_given_back_without_the_form(reading, h):
    page = reading
    week(page, h)
    page.get_by_role('button', name='New rota', exact=True).click()
    form = page.locator('dialog[open]')
    name = form.get_by_role('textbox', name=re.compile('name', re.I)).first
    name.fill('')
    name.press_sequentially('My own words')
    page.end()
    given = page.get_by_role('dialog', name='What you typed', exact=True)
    expect(given.get_by_role('textbox')).to_have_value('My own words', timeout=RELOADED)
    expect(page.locator('dialog[open]')).to_have_count(1)
    expect(page.locator('dialog form')).to_have_count(0)
    expect(duty(page, h, 0)).to_have_count(0)
    page.keyboard.press('Escape')
    only_their_own(page, h)


def test_an_export_of_a_withdrawn_draft_closes(browser, live_server, h):
    w = h.shift(h.workspace('Draft rota'), at(6), at(6, 12), people=[h.seed['people'][0]])['workspace']
    w = h.lifecycle(w, 'submit')['workspace']
    with Other(browser, live_server, 'coordinator') as other:
        context, page = sign_in(browser, live_server, 'approver', viewport=WIDE, route=f"schedule/week/2026-10-06?edit={w['id']}")
        saved = []
        page.on('download', lambda d: saved.append(d))
        show(page, f"schedule/week/2026-10-06?edit={w['id']}")
        dialog = open_export(page)
        other.command('workspace.reopen', {'reason': 'Withdrawn to correct a duty'}, w['id'], w['revision'])
        expect(dialog).to_have_count(0)
        expect(page.get_by_role('status').filter(has_text='This draft changed or was withdrawn.')).to_be_visible()
        assert not saved


@pytest.fixture
def amending(browser, live_server, h):
    """A coordinator's page and another one's session that publishes the amendment (person 0's duty goes to person 2)."""
    old, pub = rota(h)
    with Other(browser, live_server, 'coordinator') as other:
        context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE, route='schedule/week/2026-10-06?edit=none')
        w = moved(h, pub)
        page.publish = lambda: publish(other, w)
        page.publication, page.rota = pub, old
        yield page


def current(page, h):
    expect(duty(page, h, 2)).to_have_count(1)
    expect(duty(page, h, 0)).to_have_count(0)
    expect(page.locator('[data-outdated]')).to_have_count(0)


def test_an_open_duty_follows_the_version_in_force(amending, h):
    page = amending
    week(page, h)
    duty(page, h, 0).click()
    panel = page.locator('.dock-panel')
    expect(panel).to_contain_text('Staff 01')
    page.publish()
    expect(panel).to_contain_text('Staff 03')
    expect(panel).not_to_contain_text('Staff 01')
    current(page, h)


@pytest.mark.parametrize('surface', ['menu', 'replace', 'export'])
def test_what_cannot_be_redrawn_says_a_newer_version_was_published(amending, h, surface):
    page = amending
    week(page, h)
    if surface == 'menu':
        page.locator('.planner-toolbar').get_by_role('button', name=re.compile('^View settings')).click()
        host = page.locator('#main')
    elif surface == 'export':
        host = open_export(page)
    else:
        duty(page, h, 0).click()
        host = page.locator('.dock-panel')
        host.get_by_role('button', name='Add a person', exact=True).click()
        host.get_by_role('searchbox').fill('Staff')
    page.publish()
    said = host.locator('[data-outdated]')
    expect(said).to_contain_text(NEWER)
    if surface == 'replace':
        expect(host.get_by_role('searchbox')).to_have_value('Staff')
    if surface == 'menu':
        page.keyboard.press('Escape')
    said.get_by_role('button', name=CURRENT).click()
    current(page, h)
    expect(page.locator('dialog[open], .dock-panel')).to_have_count(0)


@pytest.mark.parametrize('surface', ['fix list', 'old version'])
def test_a_replaced_rota_leads_to_the_version_in_force(amending, h, surface):
    page = amending
    page.publish()
    if surface == 'fix list':
        navigate(page, f"schedule/issues?draft={page.rota['id']}")
        expect(page.locator('#main')).to_contain_text(NEWER)
    else:
        week(page, h, f'&source={page.publication}')
        expect(page.locator('#main')).to_contain_text('superseded and read-only')
    page.locator('#main').get_by_role('button', name=CURRENT).click()
    current(page, h)
    assert 'source=' not in page.url and page.publication not in page.url


def test_other_session_uses_http_without_browser_context_and_rejects_stale_revisions(browser, live_server, h):
    """Other() talks to live_server over HTTP without opening Chromium, while keeping real auth, CSRF, and conflicts."""
    w = h.workspace('Conflict check')
    shift_payload = {
        'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
        'service_ids': [h.seed['services'][0]], 'start': at(6), 'end': at(6, 12), 'participants': [],
        'attributes': {}, 'override_reason': 'Synthetic HTTP command',
    }
    before = len(browser.contexts)
    with Other(browser, live_server, 'coordinator') as other:
        assert len(browser.contexts) == before
        updated = other.command('shift.create', shift_payload, revision=w['revision'])['workspace']
        assert updated['revision'] > w['revision']
        with pytest.raises(AssertionError, match=r'CONFLICT|revision'):
            other.command('shift.create', shift_payload, revision=w['revision'])
        bad_csrf = other.client.post('/api/commands',
                                     headers={'x-csrf-token': 'invalid', 'idempotency-key': str(uuid.uuid4())},
                                     json={'kind': 'workspace.create', 'payload': {'name': 'No csrf',
                                           'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                                           'base_publication_id': None}, 'target_id': None, 'expected_revision': None})
        assert bad_csrf.status_code == 403
    with Other(browser, live_server, 'staff') as staff:
        assert len(browser.contexts) == before
        with pytest.raises(AssertionError, match=r'FORBIDDEN|permit|role'):
            staff.command('workspace.create', {'name': 'Forbidden', 'starts_on': '2026-10-04',
                                               'ends_on': '2026-10-11', 'base_publication_id': None})
