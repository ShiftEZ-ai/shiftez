"""A session edit asks many sessions the same questions. What they share is worked out once, and only what they share (#4497)."""
import copy
from datetime import datetime, timedelta
import json

import pytest
from sqlalchemy import update

from apps.api import errors, models as m, snapshots
from apps.api.db import transaction
from packages.domain import conditions, input_manifest, validation
from packages.domain.rule_map import rule_map
from packages.domain.validation_scope import assignment_scope, evaluate_assignments
from tests.synthetic_departments import seed_synthetic

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


@pytest.fixture(scope='module')
def rota(scale_harness):
    """The snapshot of a small synthetic department that uses every rule of the catalogue."""
    return seed_synthetic(scale_harness(), 's').snapshot()


def one_place(data):
    place = data['shifts'][-1]['location_id']
    data['shifts'] = [{**row, 'location_id': place} for row in data['shifts']]


def later(data, hours=9):
    data['shifts'] = [{**row, **{key: (datetime.fromisoformat(row[key]) + timedelta(hours=hours)).isoformat()
                                 for key in ('start', 'end')}} for row in data['shifts']]


CHANGES = {
    'time': later,
    'place': one_place,
    'clinics': lambda data: [row.update(service_ids=[]) for row in data['shifts'][:20]],
    'closed session': lambda data: data['shifts'][0].update(cancelled=True),
    'type department': lambda data: data['types'][data['shifts'][0]['assignment_type_id']].update(department_id='another'),
    'rule dates': lambda data: [rule.update(ends_on='2027-03-05') for rule in data['policies']],
    'rules': lambda data: data.update(policies=data['policies'][::2]),
}


@pytest.mark.parametrize('change', CHANGES)
def test_kept_session_selections_answer_only_for_the_same_sessions_and_rules(rota, change):
    store = {}

    def kept(token):
        return store.setdefault(token, {})
    before = copy.deepcopy(rota)
    assert rule_map(before, reach_only=True, masks=kept) == rule_map(copy.deepcopy(rota), reach_only=True)
    assert any(token.endswith(':sessions') and len(entry) > 20 for token, entry in store.items())
    changed = copy.deepcopy(rota)
    CHANGES[change](changed)
    fresh = rule_map(copy.deepcopy(changed), reach_only=True)
    assert fresh != rule_map(copy.deepcopy(rota), reach_only=True), 'The change must matter to this proof'
    assert rule_map(changed, reach_only=True, masks=kept) == fresh


def test_a_kept_selection_is_read_and_not_worked_out_again(rota, monkeypatch):
    store, asked = {}, []
    real = conditions.scope_matches_throughout
    monkeypatch.setattr('packages.domain.rule_map.scope_matches_throughout', lambda *args: asked.append(True) or real(*args))
    first = rule_map(copy.deepcopy(rota), reach_only=True, masks=lambda token: store.setdefault(token, {}))
    assert asked
    asked.clear()
    edited = copy.deepcopy(rota)  # an assignment-only edit
    edited['shifts'][0].update(participants=[], revision=9)
    edited['workspace'].update(revision=9, content_revision=9)
    rule_map(edited, reach_only=True, masks=lambda token: store.setdefault(token, {}))
    assert not asked and first == rule_map(copy.deepcopy(rota), reach_only=True)


@BOTH
def test_only_an_edits_preparation_shares_a_decoded_type_and_only_if_the_stored_text_is_the_same(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    for day in (6, 7):
        w = h.shift(w, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00', people=[])['workspace']
    engine = h.app.state.engine

    def read(db):
        rows = snapshots.full_shifts(db, w['id'], shared=True)
        for own in (snapshots.full_shifts(db, w['id']), snapshots.workspace_shifts(db, w['id']),
                    snapshots.shift_records(db, db.query(m.Shift).where(m.Shift.workspace_id == w['id'])
                                            .order_by(m.Shift.start, m.Shift.id))):
            assert rows == own
            # Everyone else may write to a session without changing another of the same type.
            assert len({id(row['type_snapshot']) for row in own}) == len(own) == 3
        return rows
    with transaction(engine) as db:
        first, second, third = read(db)
        assert first['type_snapshot'] is second['type_snapshot'] is third['type_snapshot']
        assert first['series_snapshot'] is None
    with transaction(engine, write=True) as db:
        # The same type and revision, stored with another name: an older session keeps what it was issued with.
        db.execute(update(m.Shift).where(m.Shift.id == second['id']).values(
            type_snapshot={**second['type_snapshot'], 'name': 'As it was issued'}))
    with transaction(engine) as db:
        first, second, third = read(db)
        assert first['type_snapshot'] is third['type_snapshot']
        assert second['type_snapshot']['name'] == 'As it was issued' != first['type_snapshot']['name']


@pytest.mark.parametrize('operational', [False, True])
def test_each_effective_definition_behind_the_sessions_is_found(rota, operational):
    data, decoded = {**copy.deepcopy(rota), 'operational': operational}, {}
    for row in data['shifts']:  # as an edit's preparation reads them
        row.update({key: decoded.setdefault(json.dumps(row[key]), row[key]) for key in snapshots.SHARED_SESSION_JSON})
    first, second = data['shifts'][:2]
    second.update(assignment_type_id=first['assignment_type_id'], type_snapshot=first['type_snapshot'])
    # Two sessions with the same issued type, one of them tightened by a newer department definition.
    tightened = {**first['type_snapshot']['definition'], 'supervision': {'capability_id': 'only-in-the-tightened-type'}}
    second['start'] = '2027-03-09T07:00:00+00:00'
    data['_draft_type_safety'] = {validation.draft_type_safety_key(second): (tightened, {})}
    if not operational:
        assert validation._prepared_draft_type(data, second) and not validation._prepared_draft_type(data, first)

    def plain(definitions):
        return {json.dumps(value, sort_keys=True) for value in definitions}
    each = [validation.effective_type_definition(data, row) for row in data['shifts']]
    found = input_manifest.duty_definitions(data, data['shifts'])
    assert plain(found) == plain(each) and len(found) < len(each)
    granted = {'only-in-the-tightened-type', *data['capabilities']}
    assert input_manifest.skill_dependencies(found, granted) == input_manifest.skill_dependencies(each, granted)


def test_both_checks_of_an_edit_share_session_answers_only_while_the_facts_are_the_same(rota, monkeypatch):
    data = validation.prepare_assignment_trials(copy.deepcopy(rota))
    row = next(row for row in data['shifts'] if row['id'] in data['focus_ids'])
    person = next(iter(data['people']))
    after_row = {**row, 'participants': [{'id': 'new', 'shift_id': row['id'], 'person_id': person, 'start': row['start'], 'end': row['end'],
                 'participation': 'staff', 'fixed': False, 'overtime': False, 'supervisor_person_id': None, 'team_lead': False,
                 'segments': []}]}
    after = {**data, 'shifts': [after_row if one is row else one for one in data['shifts']]}
    scope = assignment_scope(data, [row], [after_row])
    asked, real = [], conditions.scope_segments
    monkeypatch.setattr(conditions, 'scope_segments', lambda *args, **kwargs: asked.append(True) or real(*args, **kwargs))

    def check(value, shared):
        asked.clear()
        result = evaluate_assignments({**value, '_session_answers_cache': shared} if shared is not None else value, scope,
                                      explain_findings=False)
        return result, len(asked)
    alone_before, _ = check(data, None)
    alone_after, alone = check(after, None)
    shared = {}
    assert check(data, shared)[0] == alone_before
    together, fewer = check(after, shared)
    assert together == alone_after and fewer < alone
    # Another set of rules, even an equal one, is another fact: nothing kept is used for it.
    def other_rules():
        value = copy.deepcopy(rota)
        value['policies'] = value['policies'][::2]
        prepared = validation.prepare_assignment_trials(value)
        return {**prepared, 'shifts': [after_row if one['id'] == row['id'] else one for one in prepared['shifts']]}
    assert check(other_rules(), shared) == check(other_rules(), None)


def test_session_answers_end_when_a_place_moves_under_the_same_rules(rota):
    """The rules and the session are the very same objects; only the building the room belongs to differs."""
    data = copy.deepcopy(rota)
    row = next(row for row in data['shifts'] if row['id'] in data['focus_ids'])
    room = data['locations'][row['location_id']]
    data['locations'] = {**data['locations'], 'building': {**room, 'id': 'building', 'parent_id': None},
                         room['id']: {**room, 'parent_id': 'building'}}
    rule = next(rule for rule in data['policies'] if rule['status'] == 'active')
    data['policies'] = [{**rule, 'id': 'cover', 'starts_on': None, 'ends_on': None, 'definition': {
        'severity': 'mandatory', 'scope': {'location_id': 'building'}, 'rule': {'kind': 'minimum_cover', 'minimum': 99}}}]
    data['source_bindings'], data['scheduling_facts'] = [], []
    inside = validation.prepare_assignment_trials(data)
    elsewhere = validation.prepare_assignment_trials({**data, 'locations': {**data['locations'], room['id']: {**room, 'parent_id': None}}})
    elsewhere.update({key: inside[key] for key in ('policies', '_active_policies', '_counted_policies', 'shifts')})
    scope = assignment_scope(inside, [row], [row])

    def gaps(value, shared):
        found = evaluate_assignments({**value, '_session_answers_cache': shared}, scope, explain_findings=False)['findings']
        return [finding for finding in found if finding['code'] == 'SCOPED_COVERAGE_GAP' and finding.get('shift_id') == row['id']]
    shared = {}
    assert gaps(inside, shared) and gaps(inside, shared)
    assert not gaps(elsewhere, {}) and not gaps(elsewhere, shared)


@pytest.mark.parametrize('place', ['type_snapshot', 'series_snapshot', 'attributes'])
def test_a_read_only_format_is_found_wherever_a_session_holds_it(h, place):
    from tests.test_be18_command_latency import edit, optional_type, worker_up
    typ = optional_type(h)
    w = h.shift(h.workspace(), people=[h.seed['people'][0]], typ=typ)['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[], typ=typ)['workspace']
    worker_up(h)
    shift, peer = h.detail(w)['shifts']
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Shift).where(m.Shift.id == peer['id']).values({place: {**(peer.get(place) or {}), 'weekly_rounds': []}}))
    assert edit(h, w, shift, [], status=409)['error']['code'] == 'SUPERVISION_READ_ONLY'
    assert errors.incompatible_supervision({'weekly_rounds': []})
