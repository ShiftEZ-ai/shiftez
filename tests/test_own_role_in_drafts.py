"""In a draft, too, whoever takes over a place takes over nothing that was decided for the person before: their role is the one
of their rank and skills on the day (#5418) and overtime starts anew, unless the planner chooses for them. Every way in which
another person comes to a place is tried here, one by one and in drawn sequences."""
import random
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.validation import chosen_role, role_on_duty
from .test_added_person_has_own_role import booked
from .test_fill_options import options
from .test_own_role_after_swap_and_move import like
from .test_reason_stays_with_its_person import FIRST, SECOND, leave, manual_swaps, rota  # noqa: F401
from .unit_seed import fast_shift, fast_workspace

THIRD = '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00'
REASON = 'Another person for this duty'
KEPT = {'fixed': False, 'participation': 'staff', 'overtime': False, 'supervisor_person_id': None, 'team_lead': False, 'segments': []}
OWN = {'T': 'trainee', 'U': 'trainee', 'P': 'staff', 'Q': 'staff', 'S': 'supervisor'}


class Draft:
    """T and U are trainees, P and Q colleagues, S supervises; nobody else may. The first and third duty have
    supervision, the second has none; `people` says who is there beside S, everybody with overtime a planner chose."""

    def __init__(self, h, people=('T', 'Q', 'P')):
        manual_swaps(h)
        self.h = h
        t, p, s = h.seed['people'][:3]
        h.command('coordinator', 'membership.create', {'person_id': t, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
        with transaction(h.app.state.engine, write=True) as db:
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id.in_([t, p]),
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

    def read(self):
        """Per duty who is on it: (role on the day, overtime, supervisor, the role a planner chose or None)."""
        data = self.h.snapshot(self.w)
        return [{self.names[p['person_id']]: (role_on_duty(data, row, p), p['overtime'], self.names[p['supervisor_person_id']], chosen_role(p))
                 for p in row['participants']} for row in sorted(data['shifts'], key=lambda row: row['start'])]

    def stored(self):
        return [{name: fields[:3] for name, fields in row.items()} for row in self.read()]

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

    def save(self, duty, people, **more):
        payload = self.session(duty, people) | more
        reply = self.h.command('coordinator', 'shift.update', payload, revision=self.w['revision'])
        self.w = self.h.detail(self.w)['workspace']
        return reply

    # The ways in which `comes` takes the place of `leaves`.
    def panel(self, duty, leaves, comes):
        """Replace in the panel of a session, saved as the client saves it."""
        reply = options(self.h, self.w, duty['id'], replace_assignment_id=self.seat(duty, leaves)['id'])
        row = next(c for c in reply['candidates'] if c['person_id'] == self.ids[comes])
        added = dict((row.get('supervision') or {}).get('proposal') or {
            **reply['slot'], 'person_id': self.ids[comes], 'fixed': False, 'supervisor_person_id': None, 'team_lead': False})
        self.save(duty, [*self.others(duty, leaves), added])

    def form(self, duty, leaves, comes):
        """The session form, with no role chosen."""
        self.save(duty, [*self.others(duty, leaves), self.new(duty, comes, participation='staff', overtime=False, fixed=False, team_lead=False)])

    def suggested(self, duty, leaves):
        """The place as Find staff hands it to the session form for whoever is picked, and the people it checked."""
        asked = self.h.client('coordinator').post('/api/planner/staffing-suggestions', json={
            'workspace_id': self.w['id'], 'shift_id': duty['id'], 'expected_revision': self.w['revision'],
            'replace_assignment_id': self.seat(duty, leaves)['id'], 'limit': 20})
        assert asked.status_code == 200, asked.text
        return asked.json()

    def find_staff(self, duty, leaves, comes):
        reply = self.suggested(duty, leaves)
        row = next(c for c in reply['candidates'] if c['person_id'] == self.ids[comes])
        named = ((row.get('supervision') or {}).get('proposal') or {}).get('supervisor_person_id')
        self.save(duty, [*self.others(duty, leaves), {**reply['slot'], 'person_id': self.ids[comes], 'supervisor_person_id': named}])

    def plain(self, duty, leaves, comes):
        """A save that names only the person and the times."""
        self.save(duty, [*self.others(duty, leaves), self.new(duty, comes)])

    def bulk(self, duty, leaves, comes):
        self.h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [{
            'item_kind': 'shift.update', 'expected_revision': self.w['revision'],
            'payload': self.session(duty, [*self.others(duty, leaves), self.new(duty, comes)])}]})
        self.w = self.h.detail(self.w)['workspace']

    def swap(self, duty, leaves, comes, theirs):
        """Exchange in the draft: `comes` gives duty number `theirs` to `leaves`."""
        other = self.duties()[theirs]
        self.command('draft.swap', {'workspace_id': self.w['id'], 'first_assignment_id': self.seat(duty, leaves)['id'],
                                    'second_assignment_id': self.seat(other, comes)['id']})

    def move(self, duty, leaves, comes, theirs):
        """The place is emptied and `comes` is dragged there from duty number `theirs`, which then gets `leaves`."""
        other = self.duties()[theirs]
        self.save(duty, self.others(duty, leaves))
        self.command('draft.move', {'workspace_id': self.w['id'], 'assignment_id': self.seat(other, comes)['id'], 'target_shift_id': duty['id']})
        other = next(row for row in self.duties() if row['id'] == other['id'])
        self.save(other, [*self.others(other), self.new(other, leaves)])


IN_PLACE = ['panel', 'form', 'find_staff', 'plain', 'bulk']
EXCHANGES = ['swap', 'move']


@pytest.mark.parametrize('way', IN_PLACE + EXCHANGES)
def test_whoever_takes_over_a_place_in_a_draft_has_their_own_role_and_overtime(rota, way):  # noqa: F811
    draft = Draft(rota)
    first, _, third = draft.duties()
    getattr(draft, way)(first, 'T', 'P', *([2] if way in EXCHANGES else []))
    assert draft.read()[0]['P'] == ('staff', False, None, None), 'a colleague in the place of a trainee with overtime'
    if way in EXCHANGES:
        assert draft.stored()[2]['T'][:2] == ('trainee', False)
    else:
        getattr(draft, way)(third, 'P', 'U')
        role, overtime, _, chosen = draft.read()[2]['U']
        assert (role, overtime, chosen) == ('trainee', False, None), 'a trainee in the place of a colleague with overtime'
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
        # A role chosen against the rank goes along with an exchange (test_role_on_duty.py), so those people stay where they are.
        free = [i for i in range(3) if now[i][there[i]][0] == draft.role(there[i], duties[i]['assignment_type_id'])]
        pairs = [(i, j) for i in free for j in free if there[i] != there[j]] if way in EXCHANGES else []
        if way in EXCHANGES and not pairs:
            continue
        here, other = draw.choice(pairs) if pairs else (draw.randrange(3), None)
        leaves = there[here]
        comes = there[other] if pairs else draw.choice([name for name in 'TUPQ' if name != leaves])
        steps.append((way, here, leaves, comes))
        expected = [dict(row) for row in now]
        typ = duties[here]['assignment_type_id']
        if way == 'chosen':
            draft.save(duties[here], [*draft.others(duties[here], leaves), draft.new(duties[here], comes, overtime=True, participation=(
                chosen := 'trainee' if typ == draft.supervised else 'staff'))])
            role = chosen, True
        else:
            getattr(draft, way)(duties[here], leaves, comes, *([other] if pairs else []))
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
    draft.save(first, [*draft.others(first, 'T'), draft.new(first, 'P', overtime=True, participation='trainee')])
    assert draft.read()[0]['P'] == ('trainee', True, None, 'trainee')
    first = draft.duties()[0]
    draft.save(first, draft.others(first))
    assert draft.read()[0]['P'] == ('trainee', True, None, 'trainee')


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
        row = next(c for c in draft.suggested(first, 'T')['candidates'] if c['person_id'] == draft.ids['P'])
        assert row['person_blockers'], 'the list of people in the session form says it too'
        return
    payload = draft.session(first, [*draft.others(first, 'T'), draft.new(first, 'P')])
    refused = h.command('coordinator', 'shift.update', payload, revision=draft.w['revision'], status=422)
    assert refused['error']['code'] == 'EDIT_INVALID'
    assert 'T' in draft.stored()[0]


@pytest.mark.parametrize('way', IN_PLACE)
def test_a_rank_that_ends_after_somebody_took_over_a_place_is_seen(rota, way):  # noqa: F811
    """U takes over from a trainee and nobody chooses a role. The rank ends before the duty: they are no trainee there, and the
    rule that must hold, one supervised duty in the week, says so."""
    draft = Draft(rota)
    h, first = draft.h, draft.duties()[0]
    getattr(draft, way)(first, 'T', 'U')
    first = draft.duties()[0]
    draft.save(first, [{**p, 'supervisor_person_id': draft.ids['S']} if p['person_id'] == draft.ids['U'] else p for p in draft.others(first)])
    rule = h.policy({'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 7, 'same_supervisor': False}, {'person_id': draft.ids['U']})

    def broken():
        found = h.lifecycle(h.detail(draft.w)['workspace'], 'validate')['validation']['findings']
        return {f['code'] for f in found if f['rule_id'] == rule['id'] and f['severity'] == 'error'}
    assert draft.read()[0]['U'] == ('trainee', False, 'S', None) and not broken()
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == draft.ids['U'],
                                                         m.Membership.category_id == h.seed['trainee_category'])):
            row.ends_on = date(2026, 10, 1)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert draft.stored()[0]['U'][0] == 'staff' and broken() == {'SUPERVISION_CONTINUITY'}


@pytest.mark.parametrize('way', IN_PLACE)
def test_a_typed_reason_and_keep_assigned_stay_with_the_person_they_were_given_for(rota, way):  # noqa: F811
    draft = Draft(rota)
    h, first = draft.h, draft.duties()[0]
    draft.save(first, draft.others(first, 'T'))
    leave(h, draft.ids['T'])
    draft.save(first, [*draft.others(first, 'T'), draft.new(first, 'T', fixed=True)], override_reason='Agreed with this person')

    def given():
        with transaction(h.app.state.engine) as db:
            return {draft.names[p.person_id]: (p.override_reason, p.fixed) for p in db.scalars(
                select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(m.Shift.id == first['id']))}
    before = {'T': ('Agreed with this person', True), 'S': (None, False)}
    after = {'P': (None, False), 'S': (None, False)}
    assert given() == before
    getattr(draft, way)(draft.duties()[0], 'T', 'P')
    assert given() == after
    draft.command('workspace.undo', {}, draft.w['id'])
    assert given() == before, 'and Undo gives it back to them alone'
    draft.command('workspace.redo', {}, draft.w['id'])
    assert given() == after
