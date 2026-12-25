"""In a draft, too, whoever takes over a place has their own role and overtime there, by rank and skills, unless the planner
chooses for them. Every way in which another person comes to a place is tried here, one by one and in drawn sequences."""
import random

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .test_added_person_has_own_role import booked
from .test_fill_options import options
from .test_own_role_after_swap_and_move import like
from .test_reason_stays_with_its_person import FIRST, SECOND, manual_swaps, rota  # noqa: F401
from .unit_seed import fast_shift, fast_workspace

THIRD = '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00'
REASON = 'Another person for this duty'
KEPT = {'fixed': False, 'participation': 'staff', 'overtime': False, 'supervisor_person_id': None, 'team_lead': False, 'segments': []}
OWN = {'T': 'trainee', 'U': 'trainee', 'P': 'staff', 'Q': 'staff', 'S': 'supervisor'}


class Draft:
    """T and U are trainees, P and Q colleagues who may not supervise, S supervises. The first and third duty have
    supervision, the second has none; `people` says who is there beside S, everybody with overtime a planner chose."""

    def __init__(self, h, people=('T', 'Q', 'P')):
        manual_swaps(h)
        self.h = h
        t, p, s = h.seed['people'][:3]
        h.command('coordinator', 'membership.create', {'person_id': t, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
        with transaction(h.app.state.engine, write=True) as db:
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == p,
                                                                    m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
                grant.revoked = True
            db.flush()
            self.ids = {'T': t, 'P': p, 'S': s, 'U': like(db, t, 'aaaaaaaa-0000-4000-8000-000000000001'),
                        'Q': like(db, p, 'aaaaaaaa-0000-4000-8000-000000000002')}
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        self.names = {person: name for name, person in self.ids.items()} | {None: None}
        self.supervised = self.duty_type('Supervised duty', supervision={
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': False})
        self.ordinary = self.duty_type('Ordinary duty')
        w = fast_workspace(h)
        for span, typ, name in zip((FIRST, SECOND, THIRD), (self.supervised, self.ordinary, self.supervised), people):
            w = fast_shift(h, w, *span, typ=typ, people=[
                booked(self.ids[name], span, overtime=True, participation=self.role(name, typ),
                       supervisor_person_id=self.ids['S'] if self.role(name, typ) == 'trainee' else None),
                booked(self.ids['S'], span, participation=self.role('S', typ))])['workspace']
        self.w = w

    def duty_type(self, name, **definition):
        return self.h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01', 'definition': {
            'requirements': [{'minimum': 2}], **definition}})['record']['id']

    def role(self, name, typ):
        return OWN[name] if typ == self.supervised else 'staff'

    def duties(self, w=None):
        return sorted(self.h.detail(w or self.w)['shifts'], key=lambda row: row['start'])

    def seat(self, duty, name):
        return next(p for p in duty['participants'] if p['person_id'] == self.ids[name])

    def stored(self, w=None):
        """Per duty who is on it: (role, overtime, supervisor)."""
        with transaction(self.h.app.state.engine) as db:
            rows = {}
            for start, p in db.execute(select(m.Shift.start, m.Assignment).join(m.Assignment, m.Assignment.shift_id == m.Shift.id)
                                       .where(m.Shift.workspace_id == (w or self.w)['id']).order_by(m.Shift.start)):
                rows.setdefault(start, {})[self.names[p.person_id]] = (p.participation, p.overtime, self.names[p.supervisor_person_id])
            return list(rows.values())

    def command(self, kind, payload, target=None):
        reply = self.h.command('coordinator', kind, {'reason': REASON, **payload}, target, revision=self.w['revision'])
        self.w = self.h.detail(self.w)['workspace']
        return reply

    def session(self, duty, people):
        return {key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end')} | {
            'workspace_id': self.w['id'], 'shift_id': duty['id'], 'attributes': duty.get('attributes') or {}, 'participants': people}

    def others(self, duty, *without):
        gone = [self.ids[name] for name in without]
        return [{key: p[key] for key in ('person_id', 'start', 'end')} | {key: p.get(key) or value for key, value in KEPT.items()}
                for p in duty['participants'] if p['person_id'] not in gone]

    def new(self, duty, name, **chosen):
        return booked(self.ids[name], (duty['start'], duty['end']), **chosen)

    def save(self, duty, people):
        payload = self.session(duty, people)
        reply = self.h.command('coordinator', 'shift.update', payload, revision=self.w['revision'])
        self.w = self.h.detail(self.w)['workspace']
        return reply

    # The ways in which `comes` takes the place of `leaves`.
    def panel(self, duty, leaves, comes):
        """Replace in the panel of a session, saved as the client saves it."""
        reply = options(self.h, self.w, duty['id'], replace_assignment_id=self.seat(duty, leaves)['id'])
        row = next(c for c in reply['candidates'] if c['person_id'] == self.ids[comes])
        slot = {key: value for key, value in reply['slot'].items() if key != 'participation'}
        added = dict((row.get('supervision') or {}).get('proposal') or {
            **slot, 'person_id': self.ids[comes], 'fixed': False, 'supervisor_person_id': None, 'team_lead': False})
        self.save(duty, [*self.others(duty, leaves), added])

    def form(self, duty, leaves, comes):
        """The session form, with no role chosen."""
        self.save(duty, [*self.others(duty, leaves), self.new(duty, comes, overtime=False, fixed=False, team_lead=False)])

    def plain(self, duty, leaves, comes):
        """A save that names only the person and the times."""
        self.save(duty, [*self.others(duty, leaves), self.new(duty, comes)])

    def bulk(self, duty, leaves, comes):
        self.h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [{
            'item_kind': 'shift.update', 'expected_revision': self.w['revision'],
            'payload': self.session(duty, [*self.others(duty, leaves), self.new(duty, comes)])}]})
        self.w = self.h.detail(self.w)['workspace']

    def swap(self, duty, leaves, comes):
        """Exchange in the draft: `comes` gives their duty to `leaves`."""
        other = next(row for row in self.duties() if row['id'] != duty['id'] and any(p['person_id'] == self.ids[comes] for p in row['participants'])
                     and not any(p['person_id'] == self.ids[leaves] for p in row['participants']))
        self.command('draft.swap', {'workspace_id': self.w['id'], 'first_assignment_id': self.seat(duty, leaves)['id'],
                                    'second_assignment_id': self.seat(other, comes)['id']})

    def move(self, duty, leaves, comes):
        """The place is emptied and `comes` is dragged there from their duty, which then gets `leaves`."""
        other = next(row for row in self.duties() if row['id'] != duty['id'] and any(p['person_id'] == self.ids[comes] for p in row['participants'])
                     and not any(p['person_id'] == self.ids[leaves] for p in row['participants']))
        self.save(duty, self.others(duty, leaves))
        self.command('draft.move', {'workspace_id': self.w['id'], 'assignment_id': self.seat(other, comes)['id'], 'target_shift_id': duty['id']})
        other = next(row for row in self.duties() if row['id'] == other['id'])
        self.save(other, [*self.others(other), self.new(other, leaves)])


IN_PLACE = ['panel', 'form', 'plain', 'bulk']
EXCHANGES = ['swap', 'move']


@pytest.mark.parametrize('way', IN_PLACE + EXCHANGES)
def test_whoever_takes_over_a_place_in_a_draft_has_their_own_role_and_overtime(rota, way):  # noqa: F811
    draft = Draft(rota)
    first, _, third = draft.duties()
    getattr(draft, way)(first, 'T', 'P')
    assert draft.stored()[0]['P'] == ('staff', False, None), 'a colleague in the place of a trainee with overtime'
    if way in EXCHANGES:
        assert draft.stored()[2]['T'][:2] == ('trainee', False)
    else:
        getattr(draft, way)(third, 'P', 'U')
        assert draft.stored()[2]['U'][:2] == ('trainee', False), 'a trainee in the place of a colleague with overtime'
    assert all(row['S'] == (role, False, None) for row, role in zip(draft.stored(), ('supervisor', 'staff', 'supervisor')))


@pytest.mark.parametrize('seed', range(3))
def test_drawn_replacements_leave_everybody_with_their_own_role_or_the_chosen_one(rota, seed):  # noqa: F811
    draw, draft = random.Random(seed), Draft(rota)
    steps, before = [], None
    for _ in range(10):
        now, duties = draft.stored(), draft.duties()
        there = [next(name for name in row if name != 'S') for row in now]
        way = draw.choice([*IN_PLACE, *EXCHANGES, *EXCHANGES, 'chosen', *(['undo'] if before else [])])
        if way == 'undo':
            draft.command('workspace.undo', {}, draft.w['id'])
            assert draft.stored() == before, (seed, steps, 'undo brings back what each of them had')
            draft.command('workspace.redo', {}, draft.w['id'])
            assert draft.stored() == now, (seed, steps, 'redo')
            before = None
            continue
        pairs = [(i, j) for i in range(3) for j in range(3) if there[i] != there[j]] if way in EXCHANGES else []
        if way in EXCHANGES and not pairs:
            continue
        here, other = draw.choice(pairs) if pairs else (draw.randrange(3), None)
        leaves = there[here]
        comes = there[other] if pairs else draw.choice([name for name in 'TUPQ' if name != leaves])
        steps.append((way, here, leaves, comes))
        expected = [dict(row) for row in now]
        typ = duties[here]['assignment_type_id']
        if way == 'chosen':
            draft.save(duties[here], [*draft.others(duties[here], leaves), draft.new(duties[here], comes, overtime=True, participation='staff')])
            role = 'staff', True
        else:
            getattr(draft, way)(duties[here], leaves, comes)
            role = draft.role(comes, typ), False
        del expected[here][leaves]
        expected[here][comes] = role
        if pairs:
            del expected[other][comes]
            expected[other][leaves] = draft.role(leaves, duties[other]['assignment_type_id']), False
        after = draft.stored()
        assert [{name: fields[:2] for name, fields in row.items()} for row in after] == [
            {name: fields[:2] for name, fields in row.items()} for row in expected], (seed, steps)
        assert all(fields[2] is None or fields[0] == 'trainee' and fields[2] == 'S' for row in after for fields in row.values()), (seed, steps)
        # A drag is several edits; Undo then takes back the last of them only.
        before = None if way == 'move' else now


def test_what_a_planner_chooses_for_the_new_person_stays(rota):  # noqa: F811
    """Overtime chosen on purpose, and a role chosen in the form, also when the session is saved again without them."""
    draft = Draft(rota)
    first = draft.duties()[0]
    draft.save(first, [*draft.others(first, 'T'), draft.new(first, 'U', overtime=True, participation='staff')])
    assert draft.stored()[0]['U'] == ('staff', True, None)
    first = draft.duties()[0]
    draft.save(first, draft.others(first))
    assert draft.stored()[0]['U'] == ('staff', True, None)


@pytest.mark.parametrize('way', ['panel', 'form'])
def test_the_limit_without_overtime_counts_whoever_replaces_a_person_with_overtime(rota, way):  # noqa: F811
    draft = Draft(rota, people=('T', 'P', 'U'))
    h, (first, second, _) = draft.h, draft.duties()
    draft.save(second, [*draft.others(second, 'P'), draft.new(second, 'Q')])
    second = draft.duties()[1]
    draft.save(second, [*draft.others(second, 'Q'), draft.new(second, 'P', overtime=False, participation='staff')])
    h.policy({'kind': 'max_hours', 'hours': 4, 'window': 'week', 'include_overtime': False}, {'person_id': draft.ids['P']})
    draft.w = h.lifecycle(h.detail(draft.w)['workspace'], 'validate')['workspace']
    seat = draft.seat(first, 'T')
    if way == 'panel':
        reply = options(h, draft.w, first['id'], replace_assignment_id=seat['id'])
        row = next(c for c in reply['candidates'] if c['person_id'] == draft.ids['P'])
        assert any(f['severity'] == 'error' for f in row['findings']), 'eight hours, and four are allowed'
        asked = h.client('coordinator').post('/api/planner/staffing-suggestions', json={
            'workspace_id': draft.w['id'], 'shift_id': first['id'], 'expected_revision': draft.w['revision'],
            'replace_assignment_id': seat['id'], 'limit': 20})
        assert asked.status_code == 200, asked.text
        row = next(c for c in asked.json()['candidates'] if c['person_id'] == draft.ids['P'])
        assert row['person_blockers'], 'the list of people in the session form says it too'
        return
    payload = draft.session(first, [*draft.others(first, 'T'), draft.new(first, 'P')])
    refused = h.command('coordinator', 'shift.update', payload, revision=draft.w['revision'], status=422)
    assert refused['error']['code'] == 'EDIT_INVALID'
    assert 'T' in draft.stored()[0]


@pytest.mark.parametrize('way', ['new session', 'bulk', 'import', 'series'])
def test_people_of_a_new_session_have_their_own_role(rota, way):  # noqa: F811
    draft = Draft(rota)
    h, w, ids = draft.h, draft.w, draft.ids
    span = '2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00'
    people = [booked(ids[name], span) for name in 'TPS']
    session = {'workspace_id': w['id'], 'assignment_type_id': draft.supervised, 'location_id': h.seed['locations'][0],
               'service_ids': [h.seed['services'][0]], 'start': span[0], 'end': span[1], 'participants': people}
    if way == 'new session':
        h.command('coordinator', 'shift.create', session, revision=w['revision'])
    elif way == 'bulk':
        h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [{
            'item_kind': 'shift.create', 'target_id': w['id'], 'expected_revision': w['revision'], 'payload': session}]})
    elif way == 'import':
        from .test_operations import batch, csv_source, mappings
        source = batch(h, w, csv_source([['type', 'location', 'service', name, *span, 'true' if name == 'P' else 'false'] for name in 'TPS']))
        h.command('coordinator', 'import.apply', {'workspace_id': w['id'], 'batch_id': source['id'], 'reason': REASON, 'mappings': [
            {**row, 'assignment_type_id': draft.supervised} for row in mappings(h, [ids[name] for name in 'TPS'])]}, revision=w['revision'])
    else:
        series = h.configure('recurring_series', weekly(draft, ['T', 'P', 'S']))['record']
        h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_id': series['id']}, revision=w['revision'])
    new = draft.stored()[3]
    assert {name: fields[0] for name, fields in new.items()} == {'T': 'trainee', 'P': 'staff', 'S': 'supervisor'}
    assert {name: fields[1] for name, fields in new.items()} == {'T': False, 'P': way == 'import', 'S': False}, 'overtime only as the file says'


def weekly(draft, people):
    """Every Friday, always with these people."""
    h = draft.h
    return {'name': 'Synthetic weekly duty', 'starts_on': '2026-10-01', 'ends_on': '2026-10-31', 'assignment_type_id': draft.supervised,
            'location_id': h.seed['locations'][0], 'definition': {
                'timezone': 'Etc/GMT-2', 'anchor': '2026-10-09', 'days': [{'weekday': 4, 'start_time': '08:00', 'end_time': '12:00'}],
                'service_ids': [h.seed['services'][0]], 'default_person_ids': [draft.ids[name] for name in people], 'usual_assignees_fixed': True}}


def test_this_and_following_gives_the_new_usual_person_their_own_role(rota):  # noqa: F811
    """The usual person changes from a colleague, whose overtime a planner chose, to a trainee."""
    from .test_resources_calendars import update
    draft = Draft(rota)
    value = weekly(draft, ['P', 'S'])
    series = draft.h.configure('recurring_series', value)['record']
    draft.command('series.expand', {'workspace_id': draft.w['id'], 'series_id': series['id']})
    friday = next(row for row in draft.duties() if row.get('series_id') == series['id'])
    draft.save(friday, [{**p, 'overtime': True} if p['person_id'] == draft.ids['P'] else p for p in draft.others(friday)])
    assert draft.stored()[3]['P'] == ('staff', True, None)
    series = update(draft.h, 'recurring_series', series, definition=weekly(draft, ['T', 'S'])['definition'])
    draft.command('series.reconcile', {
        'workspace_id': draft.w['id'], 'series_id': series['id'], 'expected_series_revision': series['revision'], 'from_on': '2026-10-04',
        'replace_modified': True, 'participant_policy': 'clear'})
    assert {name: fields[:2] for name, fields in draft.stored()[3].items()} == {'T': ('trainee', False), 'S': ('supervisor', False)}


@pytest.mark.parametrize('way', ['copy of the rota', 'copy of a session'])
def test_a_copy_keeps_what_each_person_had(rota, way):  # noqa: F811
    """The same people come along, so what was decided for them does too."""
    draft = Draft(rota)
    before, h = draft.stored(), draft.h
    if way == 'copy of the rota':
        copied = h.command('coordinator', 'workspace.create', {
            'name': 'Copied rota', 'starts_on': draft.w['starts_on'], 'ends_on': draft.w['ends_on'],
            'source_workspace_id': draft.w['id'], 'source_revision': draft.w['revision'], 'copy_people': True})['workspace']
        assert draft.stored(copied) == before
    else:
        draft.command('shift.copy', {'workspace_id': draft.w['id'], 'shift_ids': [draft.duties()[0]['id']], 'offset_days': 7})
        assert draft.stored() == [*before, before[0]]


def test_a_private_draft_brings_the_own_role_into_the_shared_one(rota):  # noqa: F811
    from .test_p2_groups import apply, fork, preview
    from .test_planning_groups_drafts import group
    draft = Draft(rota)
    group(rota, people=[draft.ids[name] for name in 'TUPQS'])
    shared = rota.command('admin', 'workspace.designate', {'reason': REASON}, draft.w['id'], draft.w['revision'])['workspace']
    draft.w = private = rota.detail(fork(rota, shared))['workspace']
    draft.plain(draft.duties()[0], 'T', 'P')
    assert private['id'] == draft.w['id']
    apply(rota, shared, preview(rota, draft.w, shared))
    assert draft.stored(shared)[0] == {'P': ('staff', False, None), 'S': ('supervisor', False, None)}


@pytest.mark.parametrize('leaves, comes', [('T', 'P'), ('P', 'T')])
def test_auto_schedule_gives_the_replacement_their_own_role(rota, leaves, comes):  # noqa: F811
    """The person on the place is away, so Auto-schedule gives it to the only other one who may take it."""
    from apps.worker.main import process_one
    from .test_autoschedule_budget_worker import _ensure_cp_sat
    h = _ensure_cp_sat(rota)
    draft = Draft(h, people=(leaves, 'Q', 'U'))
    away = [name for name in 'TUPQ' if name != comes]
    for name in away:
        h.command('coordinator', 'availability.record', {
            'person_id': draft.ids[name], 'kind': 'recorded_leave', 'leave_type': 'Annual leave', 'start': '2026-10-06T00:00:00+02:00',
            'end': '2026-10-07T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    draft.w = h.lifecycle(h.detail(draft.w)['workspace'], 'validate')['workspace']
    job = h.command('coordinator', 'job.create', {
        'workspace_id': draft.w['id'], 'kind': 'generation', 'session_ids': [draft.duties()[0]['id']], 'repair_unavailable': True},
        revision=draft.w['revision'])['job']
    for _ in range(5):
        if h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] not in ('queued', 'running'):
            break
        process_one(h.app.state.engine)
    draft.w = h.detail(draft.w)['workspace']
    draft.command('generation.apply', {'workspace_id': draft.w['id'], 'job_id': job['id']})
    assert {name: fields[:2] for name, fields in draft.stored()[0].items()} == {
        comes: (OWN[comes], False), 'S': ('supervisor', False)}
