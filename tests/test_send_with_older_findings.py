"""A finding the published rota has already does not stop a change to it; whatever the change adds or worsens does."""
import pytest

from packages.domain.feasibility import unworsened_observations
from packages.domain.finding_identity import already_published
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_published_changes import change
from .unit_seed import fast_publish, fast_shift, fast_workspace


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgres'])
def both(request):
    return request.getfixturevalue(request.param)


def issued(h):
    """Two duties: the first person's, then the second's on the next day."""
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    w = fast_workspace(h)
    for person, day in ((0, 4), (1, 5)):
        w = fast_shift(h, w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00',
                       people=[h.seed['people'][person]])['workspace']
    publication = fast_publish(h, w)['publication_id']
    return publication, h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']


def leave(h, person, day):
    row = h.command('coordinator', 'request.create', {'person_id': h.seed['people'][person], 'kind': 'leave',
        'start': f'2026-10-{day:02}T00:00:00+02:00', 'end': f'2026-10-{day + 1:02}T00:00:00+02:00',
        'private_reason': 'Private synthetic leave note'})['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve synthetic leave'}, row['id'], row['revision'])


def send(h, publication, changed, status=200):
    return h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the cover'}, target=publication,
                     revision=changed['workspace']['revision'], status=status)


def codes(rows):
    return {(f['code'], f['person_id']) for f in rows if f['severity'] == 'error'}


@pytest.mark.parametrize('over', [False, True], ids=['still to come', 'already over'])
def test_a_replacement_is_sent_and_published_beside_another_unresolved_absence(both, monkeypatch, over):
    h = both
    publication, shifts = issued(h)
    away, covered = (0, 1) if over else (1, 0)
    leave(h, away, 4 + away)
    if over:
        freeze_clock(monkeypatch, aware('2026-10-04T18:00:00+02:00'))
        for client in h.clients.values():
            client.close()
        h.clients.clear()  # sign in again at that time
    changed = change(h, publication, shifts[covered])
    absent = ('UNAVAILABLE', h.seed['people'][away])
    assert absent in codes(changed['validation']['findings'])
    assert changed['sending'] == {'blocked': False, 'findings': []}
    assert changed['change']['must_fix'] == []
    pending = h.get('coordinator', f'/api/publications/{publication}/pending-changes')
    assert pending['sending'] == changed['sending']

    sent = send(h, publication, changed)['workspace']
    # The approver still sees it, marked, and does not have to accept it as a gap.
    causes = [c for c in h.get('approver', f"/api/workspaces/{sent['id']}/fix-list")['causes'] if c['level'] == 'must']
    assert absent in {(row['code'], row['person_id']) for c in causes for row in c['evidence']}
    assert causes and all(c['already_published'] and not c['acknowledgement'] for c in causes)
    assert not any((c.get('workflow_effect') or {}).get('blocks_submission') for c in causes)
    approved = h.lifecycle(sent, 'approve', 'approver')['workspace']
    latest = h.lifecycle(approved, 'publish')['publication_id']
    people = [[p['person_id'] for p in sh['participants']]
              for sh in h.get('coordinator', '/api/publications/' + latest)['snapshot']['shifts']]
    assert people[covered] == [h.seed['people'][2]] and people[away] == [h.seed['people'][away]]


def test_what_the_change_adds_still_stops_it_and_is_named(both):
    h = both
    publication, shifts = issued(h)
    leave(h, 1, 5)
    changed = change(h, publication, shifts[0], kind='absence', person_id=None)
    assert changed['sending']['blocked']
    stops = changed['sending']['findings']
    assert {f['shift_id'] for f in stops} == {shifts[0]['id']}, 'only the open place the change leaves, by its published session'
    assert all(f['starts_on'] == '2026-10-04' and f['level'] == 'must' for f in stops)
    assert changed['change']['must_fix']
    assert send(h, publication, changed, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_longer_run_than_the_rule_allows_stops_the_change_that_makes_it(both):
    h = both
    rule = h.policy({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [h.seed['type']], 'maximum': 1},
                    {'person_id': h.seed['people'][2]})
    publication, shifts = issued(h)
    assert not change(h, publication, shifts[0])['sending']['blocked']
    second = change(h, publication, shifts[1])
    assert second['sending']['blocked']
    assert rule['id'] in {f['rule_id'] for f in second['sending']['findings']}
    assert send(h, publication, second, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_rule_the_rota_was_published_with_stops_only_the_change_that_breaks_it(both):
    """Somebody comes under a known mandatory rule after the publication. The finding stays a safety finding, is shown, and
    stops nothing elsewhere; putting one more such person on a duty is a new one."""
    h = both
    rank = h.configure('categories', {'name': 'Synthetic protected rank', 'starts_on': '2026-01-01'})['record']
    rule = h.policy({'kind': 'restriction'}, {'category_id': rank['id']})
    publication, shifts = issued(h)
    h.command('coordinator', 'membership.create', {'person_id': h.seed['people'][1], 'category_id': rank['id'],
                                                   'starts_on': '2026-10-01'})
    changed = change(h, publication, shifts[0])
    older, = [f for f in changed['validation']['findings'] if f['code'] == 'RESTRICTION']
    assert older['severity'] == 'error' and older['rule_id'] == rule['id'] and older['person_id'] == h.seed['people'][1]
    assert not changed['sending']['blocked']
    h.command('coordinator', 'publication.change.undo', {'change_id': changed['change']['id'], 'reason': 'Try another way'},
              target=publication, revision=changed['workspace']['revision'])
    moved = change(h, publication, shifts[0], assignment_id=shifts[0]['participants'][0]['id'], kind='swap', person_id=None,
                   target_shift_id=shifts[1]['id'], target_assignment_id=shifts[1]['participants'][0]['id'])
    stops = [f for f in moved['sending']['findings'] if f['code'] == 'RESTRICTION']
    assert moved['sending']['blocked'] and {f['shift_id'] for f in stops} == {shifts[0]['id']}


@pytest.mark.parametrize('kind', ['restriction', 'minimum_cover'])
def test_a_rule_made_after_the_publication_still_stops_the_change(both, kind):
    """What became stricter is not an old finding, even on a session the change leaves alone."""
    h = both
    publication, shifts = issued(h)
    if kind == 'restriction':
        rule = h.policy({'kind': 'restriction'}, {'person_id': h.seed['people'][1]})
    else:
        rule = h.policy({'kind': 'minimum_cover', 'minimum': 2})
    changed = change(h, publication, shifts[0])
    assert changed['sending']['blocked']
    assert rule['id'] in {f['rule_id'] for f in changed['sending']['findings']}
    assert send(h, publication, changed, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_an_absence_recorded_after_approval_stops_the_publication_only_where_the_change_is(both):
    h = both
    publication, shifts = issued(h)
    sent = send(h, publication, change(h, publication, shifts[0]))['workspace']
    approved = h.lifecycle(sent, 'approve', 'approver')['workspace']
    leave(h, 2, 4)
    refused = h.lifecycle(approved, 'publish', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert ('UNAVAILABLE', h.seed['people'][2]) in codes(refused['details']['findings'])


def test_the_comparison_sees_nothing_of_the_changed_rota(both, monkeypatch):
    """The published rota is checked as it is. A booking, an absence or a cache of the change in it would excuse the change."""
    from apps.api.services import planning
    h = both
    publication, shifts = issued(h)
    leave(h, 1, 5)
    evaluate, seen = planning.evaluate, []

    def watched(data, **options):
        own = [sh for sh in data['shifts'] if sh['id'] in data['focus_ids'] and sh['start'].startswith('2026-10-04')]
        seen.append(({p['person_id'] for sh in own for p in sh['participants']},
                     set(data.get('_supervision_commitments') or ()) & set(h.seed['people']),
                     {row['person_id'] for row in data['availability'] if row['kind'] == 'actual_absence'},
                     id(data['_policy_applies_cache'])))
        return evaluate(data, **options)

    monkeypatch.setattr(planning, 'evaluate', watched)
    changed = change(h, publication, shifts[0], absence_reason='sick')
    first, second, third = h.seed['people'][:3]
    assert not changed['sending']['blocked']
    proposed, published = seen[-2:]
    assert proposed[:3] == ({third}, {second, third}, {first})
    assert published[:3] == ({first}, {first, second}, set())
    assert proposed[3] != published[3]


def test_a_check_without_errors_is_not_compared(both, monkeypatch):
    h = both
    publication, shifts = issued(h)
    monkeypatch.setattr('packages.domain.feasibility.unworsened_observations', lambda *args: pytest.fail('nothing to compare'))
    assert not change(h, publication, shifts[0])['sending']['blocked']


def test_without_the_rules_of_the_publication_a_finding_of_a_rule_stops(both, monkeypatch):
    """A rota published before its rules were kept, or whose kept rules cannot all be read."""
    h = both
    rank = h.configure('categories', {'name': 'Synthetic protected rank', 'starts_on': '2026-01-01'})['record']
    h.policy({'kind': 'restriction'}, {'category_id': rank['id']})
    publication, shifts = issued(h)
    h.command('coordinator', 'membership.create', {'person_id': h.seed['people'][1], 'category_id': rank['id'],
                                                   'starts_on': '2026-10-01'})
    monkeypatch.setattr('apps.api.publication_rules._read', lambda *args: ({}, False))
    changed = change(h, publication, shifts[0])
    assert changed['sending']['blocked']
    assert {f['code'] for f in changed['sending']['findings']} >= {'RESTRICTION'}


def finding(code='MAX_HOURS', person='p1', shift='s1', *, rule='r1', start='2026-10-04T08:00:00+02:00', **detail):
    return {'code': code, 'severity': 'error', 'message': code, 'rule_id': rule, 'person_id': person, 'shift_id': shift,
            'start': start, 'end': '2026-10-04T12:00:00+02:00', 'detail': detail or None}


HOURS = finding(maximum=40, actual=44)
REST = finding('MIN_REST', required_hours=11, actual_hours=8)
RUN = finding('MAX_CONSECUTIVE_DUTY_DAYS', maximum=5, actual=6)
COVER = {**finding('COVERAGE_GAP', person=None, rule=None), 'required': 3, 'available': 2}
AWAY = finding('UNAVAILABLE', rule=None)


@pytest.mark.parametrize('before,after', [
    ([HOURS], finding(maximum=40, actual=45)),
    ([REST], finding('MIN_REST', required_hours=11, actual_hours=7)),
    ([RUN], finding('MAX_CONSECUTIVE_DUTY_DAYS', maximum=5, actual=7)),
    ([COVER], {**COVER, 'available': 1}),
    ([AWAY], {**AWAY, 'person_id': 'p2'}),
    ([AWAY], {**AWAY, 'shift_id': 's2'}),
    ([AWAY], {**AWAY, 'code': 'NOT_ELIGIBLE'}),
    ([AWAY], {**AWAY, 'detail': {'a_fact_nobody_knows': True}}),
    ([{**AWAY, 'severity': 'warning'}], AWAY),
    ([], AWAY),
    ([HOURS], finding(maximum=40, actual=None)),
], ids=['more hours', 'less rest', 'longer run', 'one more short', 'another person', 'another session', 'another kind',
        'unknown fact', 'was advice', 'new', 'no measure'])
def test_worse_new_or_unknown_findings_are_never_older_ones(before, after):
    check = {'findings': [after]}
    check['already_published'] = unworsened_observations({'findings': before}, check, lambda row: True)
    assert check['already_published'] == [] and not already_published(check)(after)


@pytest.mark.parametrize('row,now', [(HOURS, HOURS), (HOURS, finding(maximum=40, actual=42)), (REST, REST), (RUN, RUN),
    (COVER, COVER), (AWAY, {**AWAY, 'message': 'Other words'})], ids=['hours', 'fewer hours', 'rest', 'run', 'cover', 'words'])
def test_the_same_or_a_smaller_finding_is_an_older_one(row, now):
    check = {'findings': [now]}
    check['already_published'] = unworsened_observations({'findings': [row]}, check, lambda _: True)
    assert already_published(check)(now)
    assert unworsened_observations({'findings': [row]}, check, lambda _: False) == []


def test_a_group_of_findings_is_older_only_as_a_whole():
    group = {**HOURS, 'detail': {**HOURS['detail'], 'derived_findings': [AWAY]}}
    check = {'findings': [group]}
    check['already_published'] = unworsened_observations({'findings': [HOURS]}, check, lambda _: True)
    assert check['already_published'] and not already_published(check)(group)


def test_two_equal_findings_are_not_covered_by_one():
    check = {'findings': [AWAY, dict(AWAY)]}
    check['already_published'] = unworsened_observations({'findings': [AWAY]}, check, lambda _: True)
    assert not already_published(check)(AWAY)
