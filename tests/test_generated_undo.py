"""Undo returns exactly the rota an edit replaced, after any generated run of edits. Profiles: tests/rota_strategies.py."""
import time

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
import pytest

from packages.contracts.schemas import ParticipantInput
from packages.domain.input_manifest import shift_input
from packages.domain.time import aware
from tests.rota_strategies import profile

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=(
    'tests/rota_strategies.py', 'tests/conftest.py', 'requirements/', 'packages/contracts/',
    'packages/domain/input_manifest.py', 'apps/api/services/planning',
    'apps/api/services/workspace_inputs.py'))]

DAYS = [f'2026-10-{day:02}' for day in range(4, 9)]
CLOCKS = [('08:00', '12:00'), ('13:00', '17:00')]
EDITS = st.one_of(
    st.tuples(st.just('create'), st.sampled_from(DAYS), st.sampled_from(CLOCKS), st.sets(st.integers(0, 1)).map(sorted)),
    st.tuples(st.just('staff'), st.integers(0, 9), st.sets(st.integers(0, 1)).map(sorted), st.booleans()),
    st.tuples(st.just('move'), st.integers(0, 9), st.sampled_from(DAYS), st.sampled_from(CLOCKS)),
    st.tuples(st.sampled_from(['cancel', 'lock', 'remove']), st.integers(0, 9)),
)
SESSION = ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')


def content(rows):
    """Every stored scheduling field of every duty. Revisions count writes, so they move on with each Undo."""
    rows = [shift_input(row) for row in rows]
    return sorted(({key: value for key, value in row.items() if key != 'revision'} for row in rows), key=lambda r: r['id'])


def command(h, workspace, kind, payload, target=None):
    return h.command('coordinator', kind, payload, target, workspace['revision'], hydrate_validation=False)['workspace']


def double_booked(rows):
    """Every person with two duties at once: {(person, the two duties)}."""
    active = [row for row in rows if not row['cancelled']]
    people = lambda row: {p['person_id'] for p in row['participants']}
    return {(person, frozenset((a['id'], b['id']))) for n, a in enumerate(active) for b in active[:n]
            if aware(a['start']) < aware(b['end']) and aware(b['start']) < aware(a['end']) for person in people(a) & people(b)}


def update(h, workspace, rows, payload):
    """The rota after a duty is changed. The server refuses a change that puts a person on two duties at once, also with a
    reason, and changes nothing. (A new duty may overlap: the draft then shows the conflict.)"""
    changed = [{**row, **payload, 'id': row['id']} if row['id'] == payload['shift_id'] else row for row in rows]
    if double_booked(changed) <= double_booked(rows):
        from apps.api.services.planner_tools import normalise_shift
        if all(normalise_shift(a) == normalise_shift(b) for a, b in zip(rows, changed, strict=True)):
            # A randomly repeated edit is reason-only. Check the refusal, then exercise the ordinary no-op and its Undo.
            refused = h.command('coordinator', 'shift.update', payload, None, workspace['revision'], status=422)
            assert refused['error']['code'] == 'EDIT_INVALID' and 'one person' in refused['error']['message']
            assert content(h.detail(workspace)['shifts']) == content(rows)
            payload.pop('override_reason')
        return command(h, workspace, 'shift.update', payload)
    refused = h.command('coordinator', 'shift.update', payload, None, workspace['revision'], status=422)
    assert refused['error']['code'] == 'EDIT_INVALID', refused
    assert {finding['code'] for finding in refused['error']['details']['findings']} == {'TIME_OVERLAP'}, refused
    after = h.detail(workspace)
    assert content(after['shifts']) == content(rows) and after['workspace']['revision'] == workspace['revision']
    return workspace


def apply(h, workspace, rows, edit):
    """The rota after one edit, or the same rota when the edit asks for nothing."""
    action, *values = edit
    if action == 'create':
        day, (start, end), people = values
        start, end = f'{day}T{start}:00+02:00', f'{day}T{end}:00+02:00'
        return command(h, workspace, 'shift.create', {
            'workspace_id': workspace['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
            'service_ids': [h.seed['services'][0]], 'start': start, 'end': end, 'attributes': {},
            'participants': [{'person_id': h.seed['people'][n], 'start': start, 'end': end} for n in people]})
    if not rows:
        return workspace
    row = sorted(rows, key=lambda row: (row['start'], row['id']))[values[0] % len(rows)]
    if row['locked']:
        # The server refuses every change to a locked duty until somebody unlocks it. That refusal has tests of its own:
        # test_locked_full_lead_gap_points_to_the_picker_and_every_write_is_refused (test_team_lead.py) for an edit, and
        # test_bulk_session_selection_keeps_scope_and_preconditions (test_resolve_issues.py) for the actions.
        return workspace
    if action in {'cancel', 'lock', 'remove'}:
        return command(h, workspace, 'shift.action', {'workspace_id': workspace['id'], 'shift_ids': [row['id']],
                                                      'action': action, 'reason': 'Synthetic generated edit'})
    if row['cancelled']:
        return workspace
    payload = {**{key: row[key] for key in SESSION}, 'workspace_id': workspace['id'], 'shift_id': row['id'],
               'participants': [{key: p[key] for key in ParticipantInput.model_fields if key in p} for p in row['participants']],
               'override_reason': 'Synthetic generated edit'}
    if action == 'staff':
        _, people, overtime = values
        payload['participants'] = [{'person_id': h.seed['people'][n], 'start': row['start'], 'end': row['end'],
                                    'overtime': overtime} for n in people]
    else:
        _, day, (start, end) = values
        payload.update(start=f'{day}T{start}:00+02:00', end=f'{day}T{end}:00+02:00')
        for p in payload['participants']:
            p.update(start=payload['start'], end=payload['end'])
    return update(h, workspace, rows, payload)


@pytest.fixture
def patient(h):
    """The harness, waiting as long as the server's own command limit asks: the thorough profile sends far more commands."""
    send = h.command

    def command(*args, status=200, **options):
        while True:
            reply = send(*args, status=(status, 429), **options)
            if reply.get('error', {}).get('code') != 'RATE_LIMITED':
                return reply
            time.sleep(reply['error']['details']['retry_after'])
    h.command = command
    return h


@example([('create', DAYS[0], CLOCKS[0], [0]), ('move', 0, DAYS[0], CLOCKS[0])])
@example([('create', DAYS[3], CLOCKS[0], [0]), ('create', DAYS[0], CLOCKS[0], [0]), ('move', 1, DAYS[0], CLOCKS[0])])
@example([('create', DAYS[0], CLOCKS[0], [0]), ('create', DAYS[0], CLOCKS[0], [0, 1]), ('staff', 1, [0], True), ('move', 0, DAYS[0], CLOCKS[1])])
@settings(profile(6), suppress_health_check=list(HealthCheck))  # each example has its own rota in one database
@given(st.lists(EDITS, min_size=1, max_size=5))
def test_undo_walks_back_through_every_earlier_state(patient, edits):
    h = patient
    workspace = h.workspace()
    history = []
    for edit in edits:
        rows = h.detail(workspace)['shifts']
        edited = apply(h, workspace, rows, edit)
        if edited['content_revision'] != workspace['content_revision']:
            history.append(content(rows))
        workspace = edited
    while history:
        workspace = command(h, workspace, 'workspace.undo', {'reason': 'Return to the earlier rota'}, workspace['id'])
        assert content(h.detail(workspace)['shifts']) == history.pop()
    refused = h.command('coordinator', 'workspace.undo', {'reason': 'Return to the earlier rota'}, workspace['id'],
                        workspace['revision'], status=409)
    assert refused['error']['code'] == 'NO_UNDO'
