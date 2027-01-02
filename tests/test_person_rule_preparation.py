"""Personal checks must include people whose findings survive an assignment edit."""
import pytest

from packages.domain import validation
from tests.rota_strategies import RANK, policy, snapshot, uid, with_places


def night_rota(first):
    data = snapshot({
        'first': first, 'zone': 'Europe/London', 'people': 3, 'duties': [[0, 'night'], [1, 'day']],
        'placed': [[0, 0], [1, 0]], 'rules': [], 'leave': [], 'cover': {'night': [0, None], 'day': [0, None]},
    })
    rest = {'kind': 'min_rest', 'hours': 11}
    present = {'field': 'person_ids', 'values': [uid('p0')]}
    absent = {'field': 'person_ids', 'values': [uid('p2')]}
    rank = {'field': 'category_ids', 'values': [RANK]}
    data['policies'] = [
        policy('retained', rest, {'person_id': uid('p0')}),
        policy('absent', rest, {'person_id': uid('p2')}),
        policy('empty', rest, {'conditions': {'match': 'all', 'conditions': [present, absent]}}),
        policy('either', rest, {'conditions': {'match': 'any', 'conditions': [absent, rank]}}),
        policy('everyone', {'kind': 'max_hours', 'hours': 12, 'window': 'week'}),
    ]
    return data


@pytest.mark.parametrize('incremental', [False, True])
def test_prepare_only_possible_rules_in_order_without_losing_budget_checks(monkeypatch, incremental):
    data = night_rota('2027-03-27')
    previous = validation.evaluate(data, session_parts=True)
    # Only p1 changes. In the assignment-only path p0 has no rebuilt commitments.
    edited = with_places(data, {(uid('d0'), uid('p0')), (uid('d1'), uid('p0')), (uid('d1'), uid('p1'))})
    whole = validation.evaluate(edited, session_parts=True)
    if incremental:
        edited['_partial'] = {'complete': True, 'assignment_only': True, 'previous': previous,
                              'people': {uid('p1')}, 'shifts': {uid('d1')}}
    prepared, checks = [], []
    read = validation.read_for

    def record(row):
        prepared.append((row['name'], len(checks)))
        return read(row)

    monkeypatch.setattr(validation, 'read_for', record)
    result = validation.evaluate({**edited, '_check_budget': lambda: checks.append(1)}, session_parts=True)
    assert result == whole
    assert [(f['code'], f['message']) for f in result['findings']] == [
        ('MIN_REST', 'retained'), ('MIN_REST', 'either'), ('MAX_HOURS', 'everyone')]
    assert [name for name, _ in prepared] == ['retained', 'either', 'everyone']
    assert prepared[1][1] - prepared[0][1] == 3  # Both skipped policies still check for cancellation.


def test_more_absent_rules_do_not_scan_the_roster_again():
    class CountedId(str):
        hashes = 0

        def __hash__(self):
            CountedId.hashes += 1
            return super().__hash__()

    data = snapshot({
        'first': '2027-03-27', 'zone': 'UTC', 'people': 128, 'duties': [[0, 'day']],
        'placed': [[0, n] for n in range(64)], 'rules': [], 'leave': [], 'cover': {'day': [0, None]},
    })
    for person in data['shifts'][0]['participants']:
        person['person_id'] = CountedId(person['person_id'])
    rules = [policy(f'rest-{n}', {'kind': 'min_rest', 'hours': 11}, {'person_id': uid(f'p{n}')})
             for n in range(64, 128)]

    def hashes_for(policies):
        CountedId.hashes = 0
        assert not validation.evaluate({**data, 'policies': policies})['findings']
        return CountedId.hashes

    # A disjointness check against a list would hash every participant again for every rule.
    assert hashes_for(rules) == hashes_for(rules[:1]) > 0


@pytest.mark.parametrize(('first', 'exceeds'), [('2027-03-27', False), ('2026-10-24', True)])
def test_cached_rules_follow_new_participants_across_the_clock_change(first, exceeds):
    data = night_rota(first)
    policies = validation.active_rules(data['policies'], context=data)
    data['_active_policies'] = policies
    data['_counted_policies'] = validation.counting_views(data, policies)
    cache = {}
    for places, expected in [
        ([], []),
        ([(uid('d0'), uid('p2'))], ['everyone'] if exceeds else []),
        ([(uid('d0'), uid('p2')), (uid('d1'), uid('p2'))], ['absent', 'either', 'everyone']),
        ([], []),
    ]:
        changed = with_places(data, places)
        checked = validation.evaluate(changed, trial_cache=cache)
        assert checked == validation.evaluate(changed)
        assert [f['message'] for f in checked['findings']] == expected


def test_rank_change_keeps_both_readings_of_the_limit():
    data = night_rota('2027-03-27')
    data['policies'] = [policy('hours', {'kind': 'max_hours', 'hours': 6, 'window': 'week'},
                               {'category_ids': [RANK]})]
    other = uid('other-rank')
    data['categories'][other] = {**data['categories'][RANK], 'id': other}
    before = data['memberships'][0]
    before['ends_on'] = '2027-03-28'
    data['memberships'].append({**before, 'id': uid('new-member'), 'category_id': other,
                                'starts_on': before['ends_on'], 'ends_on': None})
    # The first person's rank ends during the night. The second keeps it for both duties.
    for duty, expected in [('d0', {'p0', 'p1'}), ('d1', {'p1'})]:
        changed = with_places(data, [(uid(duty), uid('p0')), (uid(duty), uid('p1'))])
        findings = validation.evaluate(changed)['findings']
        assert sorted(f['person_id'] for f in findings if f['code'] == 'MAX_HOURS') == sorted(map(uid, expected))
