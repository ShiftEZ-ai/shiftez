"""#3816 on a 500-session month: "saved" never precedes the changed grid, and a check that ends while the next session's
editor is open stops its clock and frees Submit without redrawing the grid or touching that form."""
from datetime import date, datetime, timedelta, timezone
import re
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from sqlalchemy import insert, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.worker.main import process_one
from .test_be18_command_latency import worker_up
from .test_browser import browser, live_server, route_fetch, sign_in, wait_held  # noqa: F401

pytestmark = pytest.mark.browser

FIRST, DAYS, SESSIONS = date(2027, 3, 1), 31, 500
# Every painted state of the save message beside the edited chip: a message shown for one frame is still recorded.
WATCH = """([shift, person]) => { const seen = window.__seen = []; const look = () => {
  const said = [...document.querySelectorAll('#toast-tray .toast')].some(t => /session saved/i.test(t.textContent));
  const chip = document.querySelector(`#schedule-view .pchip[data-shift="${shift}"][data-person="${person}"]`);
  seen.push([said, chip?.getAttribute('aria-label') || '']); requestAnimationFrame(look); }; look(); }"""


def month(h, sessions=SESSIONS):
    """500 supervised sessions (or `sessions`) over 75 trainees and 45 supervisors. The three to edit have a second supervisor and a day of
    their own, so the month cell always draws them whole."""
    typ_id = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    service, location = h.seed['services'][0], h.seed['locations'][0]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        rank = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0]))
        people = [m.Person(organisation_id=department.organisation_id, display_name=f'Synthetic person {i:03}') for i in range(120)]
        db.add_all(people)
        db.flush()
        ids, since = [p.id for p in people], date(2020, 1, 1)
        db.add_all(m.Membership(person_id=p, category_id=rank if i < 45 else h.seed['trainee_category'],
                                department_id=department.id, starts_on=since) for i, p in enumerate(ids))
        db.add_all(m.Eligibility(person_id=p, service_id=service, department_id=department.id, starts_on=since) for p in ids)
        db.add_all(m.CapabilityGrant(person_id=p, capability_id=h.seed['supervisor_capability'], department_id=department.id,
                                     granted_by=h.seed['identities']['admin'], evidence='Synthetic qualification',
                                     starts_on=since) for p in ids[:45])
    w = h.workspace('Synthetic March', FIRST.isoformat(), (FIRST + timedelta(days=DAYS)).isoformat())
    supervisors, trainees, targets = ids[:45], ids[45:], []
    with transaction(h.app.state.engine, write=True) as db:
        typ = db.get(m.AssignmentType, typ_id)
        shifts, links, seats, snapshot = [], [], [], record(typ)
        for i in range(sessions):
            on, (start, end) = FIRST + timedelta(days=i if i < 3 else 3 + i * (DAYS - 3) // sessions), [(6, 10), (11, 15), (18, 21)][i % 3]
            at = {'start': datetime(on.year, on.month, on.day, start, tzinfo=timezone.utc),
                  'end': datetime(on.year, on.month, on.day, end, tzinfo=timezone.utc)}
            shift, lead, trainee = str(uuid4()), supervisors[i % 45], trainees[i % 75]
            group = [(lead, 'supervisor', None), (trainee, 'trainee', lead)]
            if i < 3:
                other = supervisors[(i + 22) % 45]
                group.append((other, 'supervisor', None))
                targets.append((shift, trainee, other))
            shifts.append({'id': shift, 'workspace_id': w['id'], 'assignment_type_id': typ.id, 'type_revision': typ.revision,
                           'type_snapshot': snapshot, 'location_id': location, 'attributes': {}, **at})
            links.append({'shift_id': shift, 'service_id': service})
            seats += [{'id': str(uuid4()), 'shift_id': shift, 'person_id': p, 'participation': kind,
                       'supervisor_person_id': named, **at} for p, kind, named in group]
        for table, rows in ((m.Shift, shifts), (m.ShiftService, links), (m.Assignment, seats)):
            db.execute(insert(table), rows)
    w = h.lifecycle(h.refresh_draft_baseline(h.detail(w)['workspace']), 'validate')['workspace']
    names = {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}
    return w, targets, names


def open_editor(page, target):
    """The session editor of a drawn chip, once its supervisor list is ready."""
    shift, person, _ = target
    page.locator(f"#schedule-view .pchip[data-shift='{shift}'][data-person='{person}']").first.click()
    panel = page.locator('.wk-panel')
    panel.get_by_text('Whole session', exact=True).click()
    panel.get_by_role('button', name='Edit session', exact=True).click()
    row = page.locator('.dock-panel form .nested-card').filter(
        has=page.locator(f'select[name="Participant"] option[value="{person}"]:checked'))
    box = row.get_by_label('Named supervisor', exact=True)
    expect(box).to_be_enabled(timeout=20000)
    return box


def choose(page, box, name):
    box.press('Enter')
    page.get_by_role('listbox', name='Named supervisor').get_by_role('option').filter(has_text=name).click()


def save(page):
    """Presses Save and returns once the server has answered it, however slow the machine; what the page shows is asserted after."""
    with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json['kind'] == 'shift.update',
                              timeout=60000) as answer:
        page.get_by_role('button', name='Save draft session', exact=True).click()
    assert answer.value.ok, answer.value.text()


# Every painted frame from here on: the editor open, the session's names, "saved" said, and the grid still the one before.
FRAMES = """shift => { const seen = window.__frames = [], grid = document.querySelector('#schedule-view .wk-grid'); const look = () => {
  seen.push({editor: !!document.querySelector('.dock-panel form'), same: document.contains(grid),
    names: [...document.querySelectorAll(`#schedule-view .pchip[data-shift="${shift}"]`)].map(n => n.getAttribute('aria-label')).join(' | '),
    said: [...document.querySelectorAll('#toast-tray .toast')].some(t => /session saved/i.test(t.textContent))}); requestAnimationFrame(look); }; look(); }"""


def test_the_saved_change_is_painted_before_the_page_is_redrawn(browser, live_server, h):
    """The reply closes the editor and changes its session's cell; the browser shows that, and only then is the page redrawn.
    "Saved" never stands beside the names from before."""
    w, (first, _, _), names = month(h, 60)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    try:
        page.locator('#schedule-view .team-box').first.wait_for()
        box = open_editor(page, first)
        choose(page, box, names[first[2]])
        page.evaluate(FRAMES, first[0])
        save(page)
        expect(page.locator('#toast-tray .toast').filter(has_text='Session saved')).to_be_visible()
        page.wait_for_function('() => !window.__frames.at(-1).same')
        frames, new = page.evaluate('() => window.__frames'), 'with ' + names[first[2]]
        assert [f for f in frames if f['same'] and not f['editor'] and new in f['names']], frames[-6:]
        assert not [f for f in frames if not f['editor'] and new not in f['names']], frames[-6:]
        assert not [f for f in frames if f['said'] and new not in f['names']], frames[-6:]
    finally:
        context.close()


def test_a_check_that_ends_under_the_next_editor_tells_the_truth_at_once(browser, live_server, h):
    w, (first, second, _), names = month(h)
    worker_up(h)
    h.live_worker = True
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    held, holding, asked, whole_reads = [], [False], [], []
    rota_path = '/api/workspaces/' + w['id']
    page.on('request', lambda r: asked.append(r.post_data_json) if r.url.endswith('/api/planner/supervisor-options')
            else whole_reads.append(r.url) if r.method == 'GET' and r.url.split('?')[0].endswith(rota_path) else None)

    def refresh(route):
        if holding[0] and route.request.method == 'GET':
            held.append(route)
        else:
            route.continue_()

    try:
        page.route('**/api/workspaces/**', refresh)
        page.locator('#schedule-view .team-box').first.wait_for()
        box = open_editor(page, first)
        page.evaluate(WATCH, list(first[:2]))
        choose(page, box, names[first[2]])
        holding[0] = True
        save(page)
        chip = page.locator(f"#schedule-view .pchip[data-shift='{first[0]}'][data-person='{first[1]}']").first
        expect(chip).to_have_attribute('aria-label', re.compile('with ' + re.escape(names[first[2]])))
        expect(page.locator('#toast-tray .toast').filter(has_text='Session saved')).to_be_visible()
        frames = page.evaluate('() => window.__seen')
        assert [label for said, label in frames if said and names[first[2]] not in label] == []
        holding[0] = False
        for route in held:
            route.continue_()

        submit = page.locator('.rota-decisions [data-step]')
        footer = page.locator('.app-footer')
        expect(footer.locator('[data-check-line]')).to_be_visible()
        expect(submit).to_have_attribute('aria-disabled', 'true')
        asked.clear()
        whole_reads.clear()
        box = open_editor(page, second)
        assert len(asked) == 1
        # A choice not yet saved, the focus and the scroll are the person's: the check may not touch them.
        box.focus()
        page.evaluate("""() => { const form = document.querySelector('.dock-panel form'), grid = document.querySelector('#schedule-view .pchip');
            window.__kept = {form, grid, focus: document.activeElement, scroll: [...document.querySelectorAll('*')].filter(n => n.scrollTop).map(n => [n, n.scrollTop])}; }""")
        while process_one(h.app.state.engine):
            pass
        expect(footer).to_contain_text('Check finished · awaiting results', timeout=15000)
        expect(footer.locator('[data-check-line]')).to_have_count(0)
        expect(footer).not_to_contain_text(re.compile(r'Checking the rota|Waiting to check'))
        expect(submit).not_to_have_attribute('aria-disabled', 'true')
        assert page.evaluate("""() => { const k = window.__kept; return k.form.isConnected && k.grid.isConnected
            && document.activeElement === k.focus && k.scroll.every(([n, top]) => n.scrollTop === top); }""")
        assert len(asked) == 1, 'the check that ended never asks the open session again'
        assert whole_reads == [], 'applying the complete-check delta in place triggers no whole-rota read while busy'
        # Done with the form: the held results are drawn, current, with no wait left and plannerMemo kept warm.
        page.locator('.dock-panel form').get_by_role('button', name='Cancel', exact=True).click()
        expect(footer.get_by_text('awaiting results')).to_have_count(0, timeout=15000)
        expect(footer.locator('.fix-stale')).to_have_count(0)
        expect(submit).not_to_have_attribute('aria-disabled', 'true')
        assert whole_reads == [], 'closing the next editor redraws from warm plannerMemo with zero whole-rota reads'
    finally:
        context.close()


@pytest.mark.parametrize('order', ['save-reply-only', 'refresh-before-save-reply', 'quick-saves', 'leave-recorded'])
def test_submit_opens_under_the_next_editor_only_for_the_inputs_on_screen(browser, live_server, h, order):
    """Save, open the next session, then the check ends. This page's own saves are the state on screen, so Submit opens:
    with nothing but the save's reply, with a refresh that read the saved rota before that reply arrived, and after two
    quick saves. Leave recorded meanwhile keeps the rota's revision but moves its inputs: Submit stays closed until the
    page has loaded them, then opens."""
    w, (first, second, third), names = month(h, 12)
    worker_up(h)
    h.live_worker = True
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    submit, footer = page.locator('.rota-decisions [data-step]'), page.locator('.app-footer')
    form, rota = page.locator('.dock-panel form'), '/api/workspaces/' + w['id']
    reads, commands, replies, waiting = [], [], [], []
    page.on('request', lambda r: reads.append(r.url) if r.url.endswith(rota) else
            commands.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)

    def check():
        while process_one(h.app.state.engine):
            pass

    def hold_reply(route):
        if route.request.post_data_json['kind'] == 'shift.update':
            replies.append((route, route_fetch(route)))  # saved on the server; the page does not know yet
        else:
            route.continue_()

    try:
        choose(page, open_editor(page, first), names[first[2]])
        if order == 'refresh-before-save-reply':
            # The first save's check has ended without an in-place delta, so a read of the checked rota is on its way
            # when the next session is saved: that read answers with this save in it before the save's own reply arrives.
            def strip_first_delta(route):
                response = route_fetch(route)
                body = response.json()
                if body.get('job', {}).get('status') == 'succeeded':
                    body['job']['delta'] = None
                route.fulfill(response=response, json=body)
            save(page)
            expect(form).to_have_count(0)
            page.route('**/api/jobs/*/status', strip_first_delta)
            page.route('**' + rota + '*', lambda route: waiting.append(route))
            check()
            wait_held(page, waiting)
            page.unroute('**/api/jobs/*/status')
            choose(page, open_editor(page, second), names[second[2]])
            page.route('**/api/commands', hold_reply)
            page.get_by_role('button', name='Save draft session', exact=True).click()
            wait_held(page, replies)
            page.unroute('**' + rota + '*')
            with page.expect_response(lambda x: x.url.split('?')[0].endswith(rota) and x.request.method == 'GET') as read:
                for route in waiting:
                    route.continue_()
            assert read.value.json()['workspace']['revision'] == w['revision'] + 2
            route, reply = replies[0]
            route.fulfill(response=reply)
        else:
            save(page)
        expect(form).to_have_count(0)
        if order == 'quick-saves':
            choose(page, open_editor(page, second), names[second[2]])
            save(page)
            expect(form).to_have_count(0)
        expect(submit).to_have_attribute('aria-disabled', 'true')
        reads.clear()
        open_editor(page, third).focus()  # someone in a field: live updates wait for them
        revision = h.detail(w)['workspace']['revision']
        assert revision == w['revision'] + (2 if order in ('quick-saves', 'refresh-before-save-reply') else 1)
        if order == 'leave-recorded':  # someone on no session that day: no new problem, no new revision
            h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'actual_absence',
                'start': '2027-03-20T00:00:00+02:00', 'end': '2027-03-21T00:00:00+02:00', 'private_reason': 'Synthetic absence'})
        check()
        checked = h.detail(w)
        assert checked['workspace']['revision'] == revision and checked['workspace']['validation_current']
        own = order != 'leave-recorded'
        expect(footer).to_contain_text('Check finished · awaiting results' if own else 'Newer rota information to load', timeout=15000)
        expect(footer.locator('[data-check-line]')).to_have_count(0)
        if order != 'refresh-before-save-reply':
            assert reads == [], 'nothing but the saves themselves told the page about its new state'
        if own:
            expect(submit).not_to_have_attribute('aria-disabled', 'true')
            submit.click()  # the checked rota is read for the review: no second check
            expect(page.locator('dialog[open]')).to_be_visible(timeout=15000)
            assert 'workspace.validate' not in commands
            return
        expect(submit).to_have_attribute('aria-disabled', 'true')
        expect(footer.locator('.fix-pills .health-pill[aria-haspopup]')).to_have_count(0)
        form.get_by_role('button', name='Cancel', exact=True).click()
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=15000)
        expect(footer).not_to_contain_text('Newer rota information')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
