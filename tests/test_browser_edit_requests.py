"""P0 edit latency (LEAD-UIUX, maintenance/005/008): after an Assign, its Undo and its Redo, the edit's own reply is the only
source of the new must-fix count and the chips. Between the press and the edit drawn, the client sends the edit and
nothing that re-reads what the reply carries: no rota detail, no rota list, no Fix list, no summary. The footer, its
Rota health popover and the Fix list panel then say the same count. Real clicks on server findings.

(The rota's own check after an edit is the server's background work; how its result arrives is LEAD-PERFORMANCE's
frozen contract, asserted here once it lands.)"""
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from .test_browser import DRAFT_CHIP, browser, live_server, sign_in  # noqa: F401
from .test_browser_fix_list_panel import DESKTOP, real_gaps
from .test_browser_fixlist_undo import open_panel_at, must_counts, settled, people_on

pytestmark = pytest.mark.browser

# What an edit's reply already carries: reading any of these again between the press and the edit drawn is a refetch.
REFETCH = re.compile(r'^/api/workspaces(\?|/[^/?]+(\?|$)|/[^/?]+/(fix-list|summary|rule-map|parts))')


class Sent:
    """Every /api request the page sends (the live stream and pulse aside), in order: (method, path with query)."""
    def __init__(self, page):
        self.log = []
        def seen(r):
            u = urlsplit(r.url)
            if u.path.startswith('/api/') and u.path not in ('/api/events', '/api/pulse'):
                self.log.append((r.method, u.path + ('?' + u.query if u.query else '')))
        page.on('request', seen)

    def mark(self):
        return len(self.log)

    def since(self, at):
        return self.log[at:]


def no_refetch(sent, at, edit):
    seen = sent.since(at)
    assert ('POST', '/api/commands') in seen, seen
    refetched = [(m, p) for m, p in seen if m == 'GET' and REFETCH.match(p)]
    if refetched:
        pytest.fail(f'{edit}: re-read what the reply carries: {refetched}\nRequests: {seen}')
    # The fix in place for the next session asks once at most.
    assert sum(p == '/api/planner/fill-options' for _, p in seen) <= 1, seen


# What the rota's own check after an edit may read at most once: settled from the job's complete-check delta it reads
# none of these; without a worker (this harness) or on a null/stale/partial delta, the governed full read reads each once.
# The live capture (c31f9cd) saw the rota read three times, the rota list three times and the Fix list twice per edit.
ONCE = {'rota': re.compile(r'^/api/workspaces/[^/?]+(\?|$)'), 'rota list': re.compile(r'^/api/workspaces\?'),
        'Fix list': re.compile(r'^/api/workspaces/[^/?]+/fix-list'), 'whole job': re.compile(r'^/api/jobs/[^/?]+$')}


def once_after_check(sent, at, edit):
    seen = [p for m, p in sent.since(at) if m == 'GET']
    for what, pattern in ONCE.items():
        n = sum(bool(pattern.match(p)) for p in seen)
        assert n <= 1, f'{edit} and its check read the {what} {n} times: {seen}'


def test_assign_undo_and_redo_draw_from_their_own_reply(browser, live_server, h):
    w, gaps, gap = real_gaps(h, 'edit requests')
    before_people = people_on(h, w, gaps[0])
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    sent = Sent(page)
    try:
        row = open_panel_at(page, w, gap)
        settled(page)
        before = must_counts(page)

        # Assign: the ✓ chip with who and the counts come from the reply.
        row.locator('.fix-chip', has_text=re.compile(r'^\w{3} 8')).click()
        assign = row.locator('.fix-fill-box').get_by_role('button', name=re.compile(r'^Assign '))
        expect(assign.first).to_be_visible()
        chips = page.locator(f'#schedule-view {DRAFT_CHIP}[data-rk*=\'"shift":"{gaps[0]}"\']')
        had = chips.count()
        assert had == before_people == 1
        at = sent.mark()
        assign.first.click()
        expect(row.locator('.fix-chip.done')).to_have_count(1)
        toast = page.locator('#toast-tray .toast').filter(has=page.get_by_role('button', name='Undo', exact=True)).first
        expect(toast).to_be_visible()
        # maintenance: the editor's own cell is drawn from the reply at once: the person in it, its open place gone.
        expect(chips).to_have_count(had + 1)
        expect(page.locator(f'#schedule-view [data-session~="{gaps[0]}"] .wk-open-row')).to_have_count(0)
        no_refetch(sent, at, 'Assign')  # with no read behind it
        assert people_on(h, w, gaps[0]) == before_people + 1
        toast.hover()  # the message waits while the pointer is on it
        settled(page)
        once_after_check(sent, at, 'Assign')

        # Undo from the toast: its own reply puts the session back; the ✓ chip goes.
        at = sent.mark()
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('#toast-tray .toast').filter(has_text=re.compile(r'^Undone'))).to_be_visible()
        expect(row.locator('.fix-chip.done')).to_have_count(0)
        no_refetch(sent, at, 'Undo')
        assert people_on(h, w, gaps[0]) == before_people
        settled(page)
        once_after_check(sent, at, 'Undo')
        assert must_counts(page) == before

        # Redo from the top bar: the same edit again, from its own reply.
        at = sent.mark()
        page.locator('.planner-bar').get_by_role('button', name='Redo', exact=True).click()
        expect(row.locator('.fix-chip.done')).to_have_count(1)
        no_refetch(sent, at, 'Redo')
        assert people_on(h, w, gaps[0]) == before_people + 1
        settled(page)
        once_after_check(sent, at, 'Redo')
        now = must_counts(page)
        assert now[0] == now[1] == now[2], now
    finally:
        context.close()


@pytest.mark.parametrize('seated', [False, True], ids=['unseated', 'assign'])
def test_another_persons_edit_reaches_the_watcher_from_its_pulse(browser, live_server, h, seated):
    """PERF remote-watcher (1f08c8059): someone else's edit of a session with nobody on it carries its delta on the
    workspace pulse; the watcher, holding the draft at that delta's base revision, draws it from memory (the same path as
    an edit's own reply), with no GET /api/workspaces/{id}. An Assign never does (#3906): its rows carry labels projected
    for each reader, so its pulse only names the session, and a watcher that holds the whole draft reads it under its own access.
    A save from another tab: sent through the live server, not this page's own command()."""
    from .test_browser import PAGE_LOAD_MS, route_fetch, wait_held
    from .test_browser_draft_window import whole_read
    from .test_browser_live_scopes import RECORD_PULSES, command
    from .test_browser_operator_governance_actions import command_response
    from .test_browser_team_box import open_view
    created = h.shift(h.workspace('Remote watcher'), people=[])
    w, shift_id = created['workspace'], created['shift_id']
    person = h.seed['people'][0]
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    sent = Sent(page)
    try:
        context.add_init_script(RECORD_PULSES)
        page.reload()  # the recorder is installed on load
        expect(page.locator('#main[data-loaded-view]')).to_have_count(1, timeout=PAGE_LOAD_MS)
        open_view(page, w, 'Week')
        settled(page)
        page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)  # the stream's starting point

        # Week opens on a window. The first selection replays on the whole draft.
        box = page.locator(f'#schedule-view .wk-check[data-shift="{shift_id}"]')
        schedule = whole_read(w)
        with page.expect_response(lambda r: r.request.method == 'GET' and schedule(r.url)) as loaded:
            box.click()
        assert loaded.value.ok, loaded.value.status
        draft = loaded.value.json()
        assert draft['workspace']['id'] == w['id'] and not draft.get('partial')
        base = draft['workspace']['revision']
        s, = draft['shifts']
        assert s['id'] == shift_id and not s['participants']
        expect(box).to_be_checked()
        box.uncheck()
        expect(box).not_to_be_checked()
        box.blur()  # A focused input defers live updates.
        settled(page)
        chips = page.locator(f'#schedule-view {DRAFT_CHIP}[data-rk*=\'"shift":"{s["id"]}"\']')
        expect(chips).to_have_count(0)

        # Only the workerless automatic check's settlement may reread the rota.
        checking, replies = [], []

        def hold_check(route):
            body = route.request.post_data_json or {}
            if (body.get('kind') == 'workspace.validate' and body.get('target_id') == w['id']
                    and body['payload'].get('automatic') is True and body.get('expected_revision') == base + 1):
                checking.append(route)
                replies.append((route, route_fetch(route)))
            else:
                route.continue_()

        page.route('**/api/commands', hold_check)
        end = s['end'] if seated else (datetime.fromisoformat(s['end']) - timedelta(hours=1)).isoformat()
        expect(box).to_have_accessible_name(re.compile('08:00–12:00$'))
        pulses = page.evaluate('window.livePulses.length')
        at = sent.mark()
        with page.expect_response(command_response('shift.update')) as saved:
            command(page, 'shift.update', {
                'workspace_id': w['id'], 'shift_id': s['id'], 'assignment_type_id': s['assignment_type_id'],
                'location_id': s['location_id'], 'service_ids': s['service_ids'], 'start': s['start'], 'end': end,
                'attributes': s.get('attributes') or {}, 'override_reason': 'Remote watcher test',
                'participants': [{'person_id': person, 'start': s['start'], 'end': end}] if seated else []}, revision=base)
        request = saved.value.request
        assert request.post_data_json['expected_revision'] == base
        edited = saved.value.json()['workspace']
        assert edited['revision'] == base + 1
        change = page.wait_for_function("""([since, id, key]) => window.livePulses.slice(since)
            .flatMap(p => p.changes || []).find(c => c.scope === 'workspace' && c.id === id && c.command === key)""",
            arg=[pulses, w['id'], request.headers['idempotency-key']], timeout=15000).json_value()
        if seated:
            assert change == {'scope': 'workspace', 'id': w['id'], 'command': request.headers['idempotency-key'],
                              'edit': {'base_revision': base, 'revision': base + 1, 'shift_ids': [shift_id],
                                       **{key: saved.value.json()['delta'][key] for key in ('base_check', 'check')}}}
            assigned, = next(row['participants'] for row in saved.value.json()['delta']['shifts'] if row['id'] == shift_id)
            assert assigned['person_id'] == person
            expect(chips).to_have_count(1)
            expect(chips).to_have_attribute('data-person', person)
            expect(chips).to_have_attribute('data-assignment', assigned['id'])
            whole = whole_read(w)
            assert [p for m, p in sent.since(at) if m == 'GET' and whole(p)] == [f"/api/workspaces/{w['id']}?view=schedule"]
            once_after_check(sent, at, 'Remote Assign')
            return
        delta = change['delta']
        assert change['workspace']['id'] == edited['id'] == w['id']
        assert delta['base_revision'] == base
        assert delta['revision'] == change['workspace']['revision'] == edited['revision']
        moved, = delta['shifts']
        assert moved['id'] == shift_id and not moved['participants']
        assert datetime.fromisoformat(moved['end']) == datetime.fromisoformat(end)
        # The new end is drawn on the session's own card.
        expect(box).to_have_accessible_name(re.compile('08:00–11:00$'))
        no_refetch(sent, at, 'Remote edit')
        assert not {'undo_edit', 'undo_change_id', 'last_edited_by'} & change['workspace'].keys()
        # The same account in another tab owns this edit. Its new Undo target comes with the jobs read.
        undo = page.locator('.planner-bar [data-undo-edit]')
        label = re.escape(edited['undo_edit']['label'])
        expect(undo).to_have_accessible_name(re.compile(r'^Undo last edit, You ' + label + ' · '))
        expect(undo).to_be_enabled()
        expect(undo).to_have_attribute('aria-keyshortcuts', 'Control+Z Meta+Z')
        no_refetch(sent, at, 'Remote edit and Undo availability')
        assert [p for m, p in sent.since(at) if m == 'GET' and urlsplit(p).path == '/api/jobs'] == [
            f"/api/jobs?workspace_id={w['id']}&undo_revision={base + 1}"]
        if checking:
            wait_held(page, replies, count=len(checking))
            for route, reply in replies:
                route.fulfill(response=reply)
    finally:
        context.close()
