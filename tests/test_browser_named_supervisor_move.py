"""Keyboard Move with a dated trainee rank, a real supervisory decision and a single assignment write."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_manual_supervision_journey import open_manual_week
from .test_manual_supervision_staffing import world

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('scheme,undo', [('light', False), ('dark', True)])
@pytest.mark.both_looks
def test_move_into_training_place_requires_the_exact_name(browser, live_server, h, scheme, undo, record_property):
    w, _, target, trainee, supervisor, _ = world(h)
    created = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[trainee])
    w = h.lifecycle(created['workspace'], 'validate')['workspace']
    before = h.detail(w)
    source = next(s for s in before['shifts'] if s['id'] == created['shift_id'])
    seat, = source['participants']
    assert seat.get('participation', 'staff') == 'staff'
    context, page = sign_in(browser, live_server, 'coordinator',
                            viewport={'width': 1440, 'height': 1000}, color_scheme=scheme)
    from time import perf_counter
    writes, option_reads = [], []
    page.on('request', lambda r: option_reads.append(perf_counter())
            if r.url.endswith('/api/planner/supervisor-options') else None)
    page.on('request', lambda r: writes.append(r.post_data_json)
            if r.url.endswith('/api/commands') and r.method == 'POST' and
            r.post_data_json.get('kind') in ('draft.move', 'shift.update', 'shift.create', 'draft.swap', 'workspace.undo') else None)

    def chip(shift):
        return page.locator(f"button.pchip[data-shift='{shift}'][data-person='{trainee}']")

    try:
        open_manual_week(page, w)
        if undo:
            chip(source['id']).evaluate("c => c.dispatchEvent(new DragEvent('dragstart', {bubbles: true, cancelable: true, dataTransfer: new DataTransfer()}))")
            expect(page.locator('.toast.info')).to_contain_text('Whole rota loaded · drag again')
        with page.expect_response('**/api/planner/supervisor-options') as options:
            if undo:
                chip(source['id']).drag_to(page.locator(f"button.pchip.gap[data-move-target][data-shift='{target['id']}']"))
            else:
                chip(source['id']).press('Shift+F10')
                page.get_by_role('menuitem', name='Move to…', exact=True).press('Enter')
        assert options.value.ok, options.value.text()
        assert options.value.request.post_data_json == {
            'workspace_id': w['id'], 'expected_revision': w['revision'], 'trainee_person_id': trainee,
            'shift_id': target['id'], 'move_assignment_id': seat['id'],
        }
        assert options.value.json()['is_trainee'] is True
        assert options.value.json()['eligible_ids'] == [supervisor]
        dialog = page.get_by_role('dialog').filter(has=page.get_by_label('Move to session', exact=True))
        named = dialog.get_by_label('Named supervisor', exact=True)
        expect(named).to_be_enabled()
        record_property('supervisor_options_to_control_ms', round(1000 * (perf_counter() - option_reads[0]), 1))
        expect(named).to_have_value('')
        move = dialog.get_by_role('button', name='Move', exact=True)
        move.press('Enter')
        expect(named).to_be_focused()
        assert writes == []
        named.press('Enter')
        expect(page.get_by_role('listbox', name='Named supervisor').get_by_role('option')).to_have_count(1)
        with page.expect_response('**/api/planner/preview') as preview:
            page.keyboard.press('Enter')
        assert preview.value.ok, preview.value.text()
        record_property('supervisor_options_requests_to_preview', len(option_reads))
        expect(named).to_have_value(supervisor)
        expect(dialog).to_contain_text('Not saved yet')
        assert writes == []
        assert h.detail(w)['shifts'] == before['shifts']
        command = preview.value.request.post_data_json
        assert command == {'kind': 'draft.move', 'expected_revision': w['revision'], 'payload': {
            'workspace_id': w['id'], 'assignment_id': seat['id'], 'target_shift_id': target['id'],
            'reason': 'Routine update', 'supervisor_person_id': supervisor,
        }}
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and
                                  r.request.post_data_json.get('kind') == 'draft.move') as saved:
            move.press('Enter')
        assert saved.value.ok, saved.value.text()
        expect(dialog).to_have_count(0)
        assert writes == [{**command, 'expected_fingerprint': preview.value.json()['source_fingerprint']}]
        rows = {s['id']: s for s in h.detail(w)['shifts']}
        assert not rows[source['id']]['participants']
        moved, = [p for p in rows[target['id']]['participants'] if p['person_id'] == trainee]
        assert (moved['id'], moved['supervisor_person_id']) == (seat['id'], supervisor)
        if undo:
            with page.expect_response(lambda r: r.url.endswith('/api/commands') and
                                      r.request.post_data_json.get('kind') == 'workspace.undo') as restored:
                page.locator('.toast').get_by_role('button', name='Undo', exact=True).press('Enter')
            assert restored.value.ok, restored.value.text()
        page.reload()
        open_manual_week(page, w)
        expect(chip(source['id'] if undo else target['id'])).to_be_visible()
        current = {s['id']: s for s in h.detail(w)['shifts']}
        for s in before['shifts']:
            assert current[s['id']]['participants'] == (s if undo else rows[s['id']])['participants']
        assert [c['kind'] for c in writes] == (['draft.move', 'workspace.undo'] if undo else ['draft.move'])
    finally:
        context.close()


def test_session_reads_only_the_inspected_participant_and_records_time(browser, live_server, h, record_property):
    from time import perf_counter
    from .test_browser import navigate, open_session
    from .test_manual_attachment_pairing import pairing_setup, participants

    a, b, first, second, typ = pairing_setup(h, 'required')
    saved = h.shift(h.workspace(), typ=typ, people=participants([a, b], [first, second]))
    workspace = h.lifecycle(saved['workspace'], 'validate')['workspace']
    before = h.detail(workspace)
    context, page = sign_in(browser, live_server, 'coordinator')
    requests = []

    def capture(request):
        if request.url.endswith('/api/planner/supervisor-options'):
            requests.append((perf_counter(), request.post_data_json))

    page.on('request', capture)
    try:
        navigate(page, 'planner/' + workspace['id'])
        open_session(page)
        with page.expect_response('**/api/planner/supervisor-options') as initial:
            page.get_by_role('button', name='Edit session', exact=True).click()
        assert initial.value.ok, initial.value.text()
        form = page.locator('.dock-panel')

        def row(person):
            return form.locator(f'.nested-card:has(select[name="Participant"] option[value="{person}"]:checked)')

        active = initial.value.json()['trainee_person_id']
        assert active in (a, b)
        other = b if active == a else a
        expect(row(active).get_by_label('Named supervisor', exact=True)).to_be_enabled()
        record_property('initial_supervisor_ms', round(1000 * (perf_counter() - requests[0][0]), 1))
        assert len(requests) == 1
        with page.expect_response('**/api/planner/supervisor-options') as switched:
            row(other).locator('button').filter(has_text='Check supervisors').press('Enter')
        assert switched.value.ok, switched.value.text()
        expect(row(other).get_by_label('Named supervisor', exact=True)).to_be_focused()
        record_property('switch_supervisor_ms', round(1000 * (perf_counter() - requests[-1][0]), 1))
        record_property('supervisor_reads', len(requests))
        assert [q['trainee_person_id'] for _, q in requests] == [active, other]
        assert all(len(q['shift']['participants']) == 4 for _, q in requests)
        assert requests[0][1]['shift'] == requests[1][1]['shift']
        assert h.detail(workspace)['shifts'] == before['shifts']
    finally:
        context.close()
