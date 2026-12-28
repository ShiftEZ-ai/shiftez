"""Two adjacent unpublished drafts, each with a proposal: limits read the joint result, never one draft alone."""
import copy
import csv
import io

import pytest

from packages.contracts.schemas import PolicyDefinition, QuotaProration
from packages.domain.proposal_reconciliation import overlay
from packages.domain.quotas import quota_csv
from packages.domain.validation import evaluate
from .test_finding_causes import cause_data, cause_snapshot, uid
from .test_quota_working_day_proration import working_data

# A 28-day block anchored on Sunday 2026-10-04, split between an earlier and a later draft.
BLOCK = {'starts_on': '2026-10-04', 'ends_on': '2026-11-01', 'window_alignment': 'fixed', 'window_days': 28,
         'window_anchor_on': '2026-10-04'}
EARLIER = uid('joint-earlier-draft')


def limit(data, name, scope, **changes):
    rule = {'kind': 'block_quota', **BLOCK, 'metric': 'duties', 'comparison': 'maximum', 'amount': 3, **changes}
    row = {'id': uid('joint-' + name), 'name': 'Constructed ' + name, 'revision': 2, 'status': 'active', 'active': True,
           'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
           'kind': 'block_quota', 'definition': PolicyDefinition.model_validate(
               {'rule': rule, 'scope': scope, 'severity': 'mandatory'}).model_dump(mode='json')}
    data['policies'].append(row)
    return row


def booking(session, person, **extra):
    return {'person_id': person, 'start': session['start'], 'end': session['end'], **extra}


class Drafts:
    """One snapshot of the later draft with the earlier draft as its context, and a pinned proposal for each."""

    def __init__(self, data, cut, last='2026-11-01', first='2026-10-04'):
        self.data, self.first, self.cut, self.last = data, first, cut, last
        self.template = copy.deepcopy(data['shifts'][0])
        data['shifts'], data['focus_ids'] = [], []
        data['workspace'].update(starts_on=cut, ends_on=last)
        data['context_draft'] = {'id': EARLIER, 'content_revision': 4, 'starts_on': first, 'ends_on': cut}
        data['quota_context']['planned_publication_intervals'] = [(first, cut)]
        self.proposals = {'earlier': {'additions': [], 'removals': []}, 'later': {'additions': [], 'removals': []}}

    def session(self, day, saved=(), *, assignment_type_id=None):
        row = {**copy.deepcopy(self.template), 'id': uid('joint-session-' + day), 'start': f'{day}T08:00:00+02:00',
               'end': f'{day}T12:00:00+02:00'}
        if assignment_type_id is not None:
            typ = self.data['types'][assignment_type_id]
            row['assignment_type_id'] = assignment_type_id
            row['type_snapshot'] = {**copy.deepcopy(row['type_snapshot']), 'id': assignment_type_id,
                                    'definition': copy.deepcopy(typ['definition'])}
        row['participants'] = [{**booking(row, person, **extra), 'id': uid(f'saved-{day}-{person}'),
                                'shift_id': row['id'], 'participation': extra.get('participation', 'staff'),
                                'overtime': extra.get('overtime', False), 'team_lead': False, 'revision': 1}
                               for person, extra in saved]
        if day < self.cut:
            row['workspace_id'] = EARLIER
        else:
            self.data['focus_ids'].append(row['id'])
        self.data['shifts'].append(row)
        return row

    def propose(self, day, person, *, replaces=None, assignment_type_id=None, **extra):
        """Suggest a person for one session, superseding a saved booking when `replaces` names its person."""
        row = self.session(day, saved=[(replaces, extra)] if replaces else [], assignment_type_id=assignment_type_id)
        proposal = self.proposals['earlier' if day < self.cut else 'later']
        proposal['additions'].append({'shift_id': row['id'], 'participant': booking(row, person, **extra)})
        for old in row['participants']:
            proposal['removals'].append({'shift_id': row['id'], 'assignment_id': old['id'], 'person_id': old['person_id']})
        return row

    def apply(self, data, *names):
        for name in names:
            proposal = self.proposals[name]
            data = overlay(data, proposal, range(len(proposal['additions'])), range(len(proposal['removals'])),
                           transient=True)
        return data

    def joint(self):
        return self.apply(self.data, 'earlier', 'later')

    def alone(self, name):
        """One draft with its own proposal and no neighbour."""
        data = self.apply(self.data, name)
        data.pop('context_draft')
        data['quota_context']['planned_publication_intervals'] = []
        data['shifts'] = [row for row in data['shifts'] if (row['workspace_id'] == EARLIER) == (name == 'earlier')]
        data['focus_ids'] = [row['id'] for row in data['shifts']]
        if name == 'earlier':
            data['workspace'].update(id=EARLIER, starts_on=self.first, ends_on=self.cut)
        return data


def report(data):
    result = evaluate(data, quota_only=True)['quota_report']
    assert result['complete'], result
    return result


def rows(data, policy, person):
    return [row for row in report(data)['rows'] if row['policy_id'] == policy['id'] and row['person_id'] == person]


def places(data):
    return {row['id']: [(p['id'], p['person_id'], p.get('overtime', False)) for p in row['participants']]
            for row in data['shifts']}


def other_person(data, person):
    return next(pid for pid in sorted(data['people']) if pid != person
                and any(m['person_id'] == pid for m in data['memberships']))


# ---- the overlay ----------------------------------------------------------------------------------------------------
def test_two_proposals_replace_superseded_work_exactly_once_in_any_order(working_data):
    data, pid = working_data
    other = other_person(data, pid)
    drafts = Drafts(data, '2026-10-18')
    first = drafts.propose('2026-10-12', pid, replaces=other)
    second = drafts.propose('2026-10-19', pid, replaces=other)
    kept = drafts.session('2026-10-20', saved=[(other, {})])
    frozen = copy.deepcopy(data)
    joint = drafts.joint()
    assert data == frozen
    people = {row['id']: [p['person_id'] for p in row['participants']] for row in joint['shifts']}
    assert people == {first['id']: [pid], second['id']: [pid], kept['id']: [other]}
    # The first suggestion of each proposal is a different place, so its identity differs too.
    identities = [p['id'] for row in joint['shifts'] for p in row['participants']]
    assert len(set(identities)) == 3
    assert places(drafts.apply(data, 'later', 'earlier')) == places(joint)
    assert places(drafts.apply(joint, 'earlier', 'later')) == places(joint)


def test_a_person_already_in_the_session_is_not_added_twice(working_data):
    data, pid = working_data
    drafts = Drafts(data, '2026-10-18')
    row = drafts.session('2026-10-19', saved=[(pid, {})])
    addition = {'shift_id': row['id'], 'participant': booking(row, pid, overtime=True)}
    drafts.proposals['later']['additions'] = [addition, copy.deepcopy(addition)]
    [shift] = drafts.joint()['shifts']
    assert [(p['person_id'], p['overtime']) for p in shift['participants']] == [(pid, True)]


# ---- 1. overtime over one block -------------------------------------------------------------------------------------
def test_overtime_that_passes_in_each_draft_exceeds_the_joint_block_ceiling(working_data):
    data, pid = working_data
    drafts = Drafts(data, '2026-10-18')
    ceiling = limit(data, 'overtime-ceiling', {'person_id': pid}, overtime='only')
    for day in ('2026-10-12', '2026-10-13', '2026-10-19', '2026-10-20'):
        drafts.propose(day, pid, overtime=True)
    drafts.propose('2026-10-21', pid)  # Regular work never counts towards the overtime ceiling.
    for name in ('earlier', 'later'):
        [row] = rows(drafts.alone(name), ceiling, pid)
        assert (row['actual'], row['amount'], row['status']) == (2, 3, 'met'), name
    [row] = rows(drafts.joint(), ceiling, pid)
    assert (row['starts_on'], row['ends_on']) == ('2026-10-04', '2026-11-01')
    assert (row['actual'], row['amount'], row['status']) == (4, 3, 'above_maximum')


def test_a_superseded_overtime_booking_does_not_leak_into_the_joint_block(working_data):
    data, pid = working_data
    other = other_person(data, pid)
    drafts = Drafts(data, '2026-10-18')
    ceiling = limit(data, 'overtime-ceiling', {'person_id': pid}, overtime='only')
    drafts.propose('2026-10-12', other, replaces=pid, overtime=True)
    for day in ('2026-10-13', '2026-10-19', '2026-10-20'):
        drafts.propose(day, pid, overtime=True)
    [row] = rows(drafts.joint(), ceiling, pid)
    assert (row['actual'], row['status']) == (3, 'met')


# ---- 2. weekends over a rolling window --------------------------------------------------------------------------------
def test_a_weekend_across_the_boundary_counts_once_in_every_rolling_window(working_data):
    data, pid = working_data
    drafts = Drafts(data, '2026-10-17')  # The boundary lies between a Friday and its Saturday.
    weekends = limit(data, 'weekend-limit', {'person_id': pid}, metric='weekends', weekend_start=4, weekend_days=2,
                     amount=2, starts_on='2026-09-20', window_alignment='rolling', window_anchor_on=None)
    for day in ('2026-10-09', '2026-10-16', '2026-10-17', '2026-10-24'):
        drafts.propose(day, pid)
    for name in ('earlier', 'later'):
        alone = rows(drafts.alone(name), weekends, pid)
        assert alone and all(row['status'] == 'met' for row in alone), name
    joint = {row['starts_on']: (row['actual'], row['status']) for row in rows(drafts.joint(), weekends, pid)}
    # Until 24 October enters the window there are two weekends, although three weekend days are worked.
    assert joint['2026-09-20'] == (2, 'met')
    assert joint['2026-10-04'] == (3, 'above_maximum')


# ---- 3. the block's anchor for trainee duties -----------------------------------------------------------------------
@pytest.mark.parametrize('anchor,window,actual,status', [
    ('2026-10-04', ('2026-10-04', '2026-11-01'), 4, 'above_maximum'),
    ('2026-10-18', ('2026-10-18', '2026-11-01'), 2, 'met'),
], ids=['configured-block', 'shifted-on-purpose'])
def test_trainee_duties_follow_the_anchor_of_the_configured_block(working_data, anchor, window, actual, status):
    data, pid = working_data
    drafts = Drafts(data, '2026-10-18')
    held = next(m['category_id'] for m in data['memberships']
                if m['person_id'] == pid and m['department_id'] == data['workspace']['department_id'])
    skill = uid('joint-supervisor-skill')
    data['capabilities'][skill] = {'id': skill, 'name': 'Synthetic supervisor skill', 'starts_on': '2020-01-01', 'ends_on': None}
    supervised_type = uid('joint-supervised-type')
    base_type = data['types'][drafts.template['assignment_type_id']]
    supervised_def = {**copy.deepcopy(base_type['definition']), 'supervision': {
        'trainee_category_ids': [held], 'capability_id': skill, 'trainees_per_supervisor': None}}
    data['types'][supervised_type] = {**copy.deepcopy(base_type), 'id': supervised_type, 'definition': supervised_def}
    trainee = limit(data, 'trainee-block', {'person_id': pid}, participation=['trainee'], window_anchor_on=anchor)
    for day in ('2026-10-12', '2026-10-13', '2026-10-19', '2026-10-20'):
        drafts.propose(day, pid, assignment_type_id=supervised_type, participation='trainee')
    drafts.propose('2026-10-21', pid)  # A staff duty is not a trainee duty.
    [row] = rows(drafts.joint(), trainee, pid)
    assert (row['starts_on'], row['ends_on']) == window
    assert (row['actual'], row['amount'], row['status'], row['participation']) == (actual, 3, status, ['trainee'])


# ---- 4. a rank with an overtime cap and a rank without overtime ------------------------------------------------------
@pytest.fixture
def ranked(working_data):
    data, capped = working_data
    barred = other_person(data, capped)
    ranks = {}
    for name, person in (('capped', capped), ('barred', barred)):
        rank = ranks[name] = uid('joint-rank-' + name)
        held = next(m for m in data['memberships'] if m['person_id'] == person
                    and m['department_id'] == data['workspace']['department_id'])
        data['categories'][rank] = {**data['categories'][held['category_id']], 'id': rank}
        data['memberships'] = [m for m in data['memberships'] if m['person_id'] != person] + [
            {**held, 'category_id': rank, 'starts_on': '2020-01-01', 'ends_on': None}]
    data.pop('_person_rows', None)
    drafts = Drafts(data, '2026-10-18')
    policies = {name: limit(data, name + '-overtime', {'category_id': ranks[name]}, overtime='only', amount=amount,
                            proration_bounds='maximum') for name, amount in (('capped', 3), ('barred', 0))}
    for day in ('2026-10-12', '2026-10-13', '2026-10-19', '2026-10-20'):
        drafts.propose(day, capped, overtime=True)
    drafts.propose('2026-10-14', barred, overtime=True)
    return drafts, policies, ranks, {'capped': capped, 'barred': barred}


@pytest.mark.parametrize('name,actual,amount,display', [
    ('capped', 4, 3, '4 of 3 (full, 20 of 20 days)'), ('barred', 1, 0, '1 of 0 (full, 20 of 20 days)')])
def test_overtime_cap_and_prohibition_name_their_source_scope_and_arithmetic(ranked, name, actual, amount, display):
    drafts, policies, ranks, people = ranked
    data = drafts.joint()
    [row] = rows(data, policies[name], people[name])
    assert (row['policy_id'], row['policy_revision'], row['overtime']) == (policies[name]['id'], 2, 'only')
    assert (row['starts_on'], row['ends_on'], row['scope']['category_id']) == ('2026-10-04', '2026-11-01', ranks[name])
    assert (row['actual'], row['amount'], row['status'], row['display']) == (actual, amount, 'above_maximum', display)
    # Neither rank is measured against the other rank's rule.
    assert not rows(data, policies['barred' if name == 'capped' else 'capped'], people[name])
    text = quota_csv(report(data), 'synthetic-publication', 1).lstrip('\ufeff')
    [record] = [r for r in csv.DictReader(io.StringIO(text))
                if r['policy_id'] == policies[name]['id'] and r['person_id'] == people[name]]
    assert (record['actual'], record['amount'], record['status']) == (str(actual), str(row['amount']), 'above_maximum')
    assert record['proration_commitments'] == str(row['proration']['commitments'])


@pytest.mark.parametrize('neighbour', ['draft', 'issued'])
def test_commitments_tell_draft_work_from_issued_work(ranked, neighbour):
    drafts, policies, _, people = ranked
    data = drafts.joint()
    if neighbour == 'issued':
        data.pop('context_draft')
        data['quota_context']['publications'] = [{'publication_id': uid('joint-issued'), 'sequence': 1,
                                                  'workspace_id': EARLIER}]
    [row] = rows(data, policies['capped'], people['capped'])
    proration = row['proration']
    assert (row['actual'], proration['commitments'], proration['remaining']) == (4, 2, 0)
    assert proration.get('tentative_commitments') == (2 if neighbour == 'draft' else None)
    QuotaProration.model_validate(proration)
    text = quota_csv(report(data), 'synthetic-publication', 1).lstrip('\ufeff')
    [record] = [r for r in csv.DictReader(io.StringIO(text))
                if r['policy_id'] == policies['capped']['id'] and r['person_id'] == people['capped']]
    assert record.get('proration_tentative_commitments') == ('2' if neighbour == 'draft' else None)


@pytest.mark.parametrize('proposed', [False, True])
def test_the_report_says_when_its_neighbour_is_an_unapplied_proposal(ranked, proposed):
    drafts, *_ = ranked
    data = drafts.joint()
    if proposed:
        data['context_draft'] = {**data['context_draft'], 'proposed': True}
    assert report(data)['source_draft'] == {'workspace_id': EARLIER, 'content_revision': 4,
                                            **({'proposed': True} if proposed else {})}
