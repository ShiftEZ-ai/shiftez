"""A private draft is merged with the roles that nobody chose: what the merge checked is what it saves (#5583)."""
import pytest

from apps.worker.main import process_one
from packages.domain.validation import DERIVED_ROLE_SOURCES, chosen_role
from .test_planning_groups_drafts import REASON, edit, group
from .test_role_on_duty import both, by_hand, filled

DAYS = [(f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00') for day in (4, 5)]


class Rota:
    """A shared rota with two supervised duties of two places. T is a trainee by rank, S and Z may supervise, O and P do neither."""

    def __init__(self, h, first, second):
        self.h, supervisor = h, h.seed['people'][1]
        self.ids = {name: h.configure('people', {'display_name': f'Synthetic {name}'})['record']['id'] for name in 'TOPZ'} | {'S': supervisor}
        for person in (self.ids[name] for name in 'TOPZ'):
            h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
            h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
        h.command('credentialer', 'grant.create', {'person_id': self.ids['Z'], 'capability_id': h.seed['supervisor_capability'],
                                                   'evidence': 'Synthetic supervision qualification', 'starts_on': '2020-01-01'})
        rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']['id']
        self.member = h.command('coordinator', 'membership.create', {'person_id': self.ids['T'], 'category_id': rank, 'starts_on': '2020-01-01'})['record']
        duty = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
            'requirements': [{'minimum': 2, 'maximum': 2}], 'supervision': {'trainee_category_ids': [rank], 'require_pairing': True,
                'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': None}}})['record']['id']
        rota = h.workspace('Synthetic rota', '2026-10-04', '2026-10-11')
        for (start, end), names in zip(DAYS, (first, second)):
            rota = h.shift(rota, start, end, typ=duty, people=self.places(names, start, end))['workspace']
        group(h, people=[*self.ids.values()])  # the coordinator's own people: only those they may merge
        self.rota = h.command('admin', 'workspace.designate', {'reason': REASON}, rota['id'], rota['revision'])['workspace']
        self.draft = h.command('coordinator', 'workspace.create', {'name': 'Synthetic private draft', 'starts_on': '2026-10-04',
            'ends_on': '2026-10-11', 'purpose': 'sandbox', 'visibility': 'private',
            'fork_from': {'workspace_id': self.rota['id'], 'revision': self.rota['revision']}})['workspace']

    def places(self, names, start, end, **fields):
        return [{'person_id': self.ids[name], 'start': start, 'end': end,
                 **({'supervisor_person_id': self.ids['S']} if name == 'T' else {}), **fields.get(name, {})} for name in names]

    def set(self, which, day, names, role='coordinator', **fields):
        """These people on this duty of the rota or the draft, placed by hand; whoever stays keeps their place."""
        now = self.h.detail(getattr(self, which))
        shift = sorted(now['shifts'], key=lambda row: row['start'])[day]
        there = {p['person_id']: p for p in shift['participants']}
        people = [{**there.get(p['person_id'], {}), **p} for p in self.places(names, *DAYS[day], **fields)]
        setattr(self, which, edit(self.h, now['workspace'], shift, people, role=role)['workspace'])

    def auto(self, name, which='draft'):
        setattr(self, which, filled(self.h, self.h.detail(getattr(self, which))['workspace'], self.ids[name], 1))

    def swap(self, one, two):
        first, second = self.seats('draft')
        self.draft = self.h.command('coordinator', 'draft.swap', {'workspace_id': self.draft['id'], 'reason': REASON,
            'first_assignment_id': first[one]['id'], 'second_assignment_id': second[two]['id']},
            revision=self.h.detail(self.draft)['workspace']['revision'])['workspace']

    def seats(self, which):
        names = {person: name for name, person in self.ids.items()}
        return [{names[p['person_id']]: p for p in shift['participants']}
                for shift in sorted(self.h.detail(getattr(self, which))['shifts'], key=lambda row: row['start'])]

    def roles(self, which):
        """What people read on each duty: who is there, as what, and under whom."""
        return [{name: (p.get('role_on_duty') or p['participation'], p['supervisor_person_id']) for name, p in seats.items()} for seats in self.seats(which)]

    def preview(self, choices=None):
        self.rota = self.h.detail(self.rota)['workspace']
        payload = {'source_workspace_id': self.draft['id'], 'reason': REASON, 'background': False}
        if choices:
            payload['choices'] = choices
        return self.h.command('coordinator', 'workspace.merge.preview', payload,
                              self.rota['id'], self.rota['revision'])['merge']

    def merge(self, background=False):
        """Every change of the draft goes into the rota, also where both changed it."""
        found = self.preview()
        wanted = {b['id']: 'yours' for b in found['bundles']}
        if found.get('choices') != wanted:
            found = self.preview(choices=wanted)
        reply = self.h.command('coordinator', 'workspace.merge.apply', {
            'merge_id': found['id'], 'reason': REASON, 'background': background, 'bundle_ids': [b['id'] for b in found['bundles']],
            'choices': wanted}, self.rota['id'], self.rota['revision'])
        if background:
            while (job := self.h.get('coordinator', '/api/jobs/' + reply['job']['id'])['job'])['status'] in ('queued', 'running'):
                assert process_one(self.h.app.state.engine, settings=self.h.settings)
            assert (job['status'], job['error_code']) == ('succeeded', None)
        return found


def added(h):
    rota = Rota(h, 'S', 'SO')
    rota.auto('T')
    return rota, 'T', 0


def supervisor_added(h):
    rota = Rota(h, 'O', 'SP')
    rota.auto('Z')
    return rota, 'Z', 0


def replaced(h):
    rota = Rota(h, 'SO', 'SP')
    rota.set('draft', 0, 'S')
    rota.auto('T')
    return rota, 'T', 0


def moved(h):
    rota = Rota(h, 'ST', 'S')
    rota.set('draft', 0, 'SO')
    rota.auto('T')
    return rota, 'T', 1


def both_changed(h):
    rota = Rota(h, 'S', 'SO')
    rota.auto('T')
    rota.set('rota', 0, 'ST', role='admin', T={'overtime': True})
    return rota, 'T', 0


def swapped(h):
    rota = Rota(h, 'ST', 'SO')
    rota.swap('T', 'O')
    return rota, 'T', 1


def supervisor_swapped(h):
    rota = Rota(h, 'ZO', 'P')
    rota.swap('Z', 'P')
    return rota, 'Z', 1


def swapped_and_both_changed(h):
    rota = Rota(h, 'ST', 'SO')
    rota.swap('T', 'O')
    rota.set('rota', 1, 'SO', role='admin', O={'overtime': True})
    return rota, 'T', 1


@both
@pytest.mark.parametrize('case, background', [
    *((case, False) for case in (added, supervisor_added, replaced, moved, both_changed, swapped, supervisor_swapped, swapped_and_both_changed)),
    (added, True), (swapped, True)], ids=lambda value: value.__name__ if callable(value) else 'background' if value else 'direct')
def test_a_draft_with_a_role_nobody_chose_is_merged_as_it_was_checked(h, case, background):
    rota, name, day = case(h)
    seat = rota.seats('draft')[day][name]
    role = 'trainee' if name == 'T' else 'supervisor'
    assert seat['participation'] == role and seat['source'] in DERIVED_ROLE_SOURCES  # stored by Auto-schedule or a swap
    wanted = rota.roles('draft')
    assert wanted[day][name][0] == role
    rota.merge(background)
    assert rota.roles('rota') == wanted
    merged = rota.seats('rota')[day][name]
    assert (merged['participation'], merged['source'], chosen_role(merged)) == ('staff', 'manual', None)
    now = h.detail(rota.rota)['workspace']
    assert now['validation_current'] and by_hand(now['validation']) == []


@both
def test_a_role_that_a_planner_chose_is_a_difference_and_is_merged_as_chosen(h):
    rota = Rota(h, 'SO', 'S')
    rota.set('draft', 0, 'SO', O={'participation': 'trainee', 'supervisor_person_id': rota.ids['S']})
    rota.merge()
    merged = rota.seats('rota')[0]['O']
    assert (chosen_role(merged), merged['supervisor_person_id']) == ('trainee', rota.ids['S'])
    assert [f['person_id'] for f in by_hand(h.detail(rota.rota)['workspace']['validation'])] == [rota.ids['O']]


def test_a_role_nobody_chose_is_no_difference_whoever_placed_them(h):
    # Placed by Auto-schedule in the draft and by hand in the rota: the same place, so nobody is asked to choose.
    rota = Rota(h, 'S', 'SO')
    rota.auto('T')
    rota.set('rota', 0, 'ST', role='admin')
    found = rota.preview()
    assert found['bundles'] == [] and found['already_in_rota'] == 1


def test_a_chosen_role_against_one_by_rank_is_still_asked_about(h):
    rota = Rota(h, 'S', 'SO')
    rota.auto('T')
    rota.set('rota', 0, 'ST', role='admin', T={'participation': 'trainee'})
    assert [bundle['kind'] for bundle in rota.preview()['bundles']] == ['both_changed']


@pytest.mark.parametrize('index', [0, 1])
def test_a_proposal_accepted_in_part_is_saved_as_it_was_checked(h, index):
    rota = Rota(h, 'S', 'S')
    draft = h.detail(rota.draft)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation', 'generation_scope': {
        'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [rota.ids['T']]}]},
        'protection': 'keep_existing'}}, revision=draft['revision'])['job']
    while h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] in ('queued', 'running'):
        assert process_one(h.app.state.engine, settings=h.settings)
    assert len(h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']['additions']) == 2
    h.command('coordinator', 'generation.apply', {'workspace_id': draft['id'], 'job_id': job['id'], 'reason': REASON,
        'addition_indexes': [index], 'removal_indexes': []}, revision=h.detail(draft)['workspace']['revision'])
    placed = [seats['T'] for seats in rota.seats('draft') if 'T' in seats]
    assert [(p['participation'], p['source']) for p in placed] == [('trainee', 'auto_schedule')]
    assert h.detail(draft)['workspace']['validation_current']
