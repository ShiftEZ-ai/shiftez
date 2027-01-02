"""Person card read budgets, disclosure boundaries and cross-period workload parity."""
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime

from apps.api import models as m
from apps.api.auth import PASSWORDS, authenticate
from apps.api.db import transaction
from apps.api.services import person_card, person_workload
from packages.contracts import schemas as s
from packages.domain import conditions, quotas
from .conftest import TEST_PASSWORD
from .rota_strategies import policy, uid
from .test_changes_inside_a_duty import SUNDAY, world
from .test_organisation_isolation import OTHER, second_organisation
from .test_person_card_requests_home_sql_budget import _count_selects
from .test_rule_catalogue_api import approve, line, person, propose
from .test_rule_lines import rule as catalogue_rule


def test_warm_card_matches_uncached_card_and_isolates_callers(h):
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        h.seed['identities'].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))['identities'])
    target = h.seed['people'][0]
    h.shift(h.workspace(), people=[target])
    client = h.client('coordinator')
    path = f'/api/people/{target}/card'
    cold, cold_count = _count_selects(engine, lambda: client.get(path))
    warm, warm_count = _count_selects(engine, lambda: client.get(path))
    assert cold.status_code == warm.status_code == 200
    assert warm.content == cold.content and warm.headers['etag'] == cold.headers['etag']
    assert warm_count <= 8 and warm_count < cold_count
    assert warm.json()['coming_up']
    assert not client.get(path, params={'upcoming': 0}).json()['coming_up']
    assert 'rules_incomplete' in client.get(path, params={'partial': True}).json()
    assert 'rules_incomplete' not in warm.json()
    with transaction(engine) as db:
        actor = authenticate(db, client.cookies['rota_session'], settings=h.settings)
        direct, count = _count_selects(engine, lambda: person_card.read(db, actor, target))
        assert count <= 3
        assert s.PersonCard.model_validate(direct).model_dump(mode='json', exclude_none=True) == cold.json()
        expected = deepcopy(direct)
        direct['coming_up'][0]['team'].clear()
        assert person_card.read(db, actor, target) == expected
        assert 'availability' in expected
        # The same identity can lose permissions or become a support reader.
        auditor = replace(actor, roles=frozenset({'auditor'}))
        db.info['workspace_actor'] = auditor
        assert 'availability' not in person_card.read(db, auditor, target)
        support = replace(actor, support_grant_id=m.uid())
        db.info['workspace_actor'] = support
        assert expected['availability']['leave_reason_display'] == 'type'
        assert person_card.read(db, support, target)['availability']['leave_reason_display'] == 'none'
    other = h.client(OTHER + 'coordinator')
    assert other.get(path, headers={'If-None-Match': warm.headers['etag']}).status_code == 404


def test_card_rechecks_after_leave_change_and_bypasses_write_transactions(h, monkeypatch):
    target = h.seed['people'][0]
    client = h.client('coordinator')
    path = f'/api/people/{target}/card'
    before = client.get(path)
    assert before.status_code == 200 and before.json()['availability']['requests'] == []
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, client.cookies['rota_session'], settings=h.settings)
        request = m.RequestRecord(
            department_id=h.seed['department_id'], person_id=target, kind='leave',
            start=datetime(2026, 10, 7, 8, tzinfo=UTC), end=datetime(2026, 10, 7, 16, tzinfo=UTC),
            status='submitted', private_reason='Synthetic leave', created_by=h.seed['identities']['staff'],
        )
        db.add(request)
        db.flush()
        with monkeypatch.context() as writes:
            def refuse_cache(*args):
                raise AssertionError('Uncommitted reads must bypass the shared cache')

            writes.setattr(person_card, '_single_flight', refuse_cache)
            [pending] = person_card.read(db, actor, target)['availability']['requests']
        assert pending['id'] == request.id
    after = client.get(path, headers={'If-None-Match': before.headers['etag']})
    assert after.status_code == 200 and after.headers['etag'] != before.headers['etag']
    assert [row['id'] for row in after.json()['availability']['requests']] == [pending['id']]


def test_prepared_limit_windows_match_independent_reads_across_a_rank_change():
    general = policy('Weekly cap', {'kind': 'max_hours', 'hours': 40, 'window': 'week'})
    data = world(SUNDAY, [general], [('p0', 'rank', 7)])
    before = deepcopy(data)
    target = uid('p0')
    rules = conditions.active_rules(data['policies'], context=data)
    prepared = {**data, 'policies': rules, '_limit_plan': person_workload._prepare_limit_plan(rules, target),
                '_limit_entries': person_workload._limit_entries(data['shifts'], target)}
    for first, last in [(date(2027, 6, 14), date(2027, 6, 21)), (date(2027, 6, 1), date(2027, 7, 1))]:
        actual = person_workload._limits(prepared, target, first, last)
        assert actual == person_workload._limits(data, target, first, last)
        assert any(row['actual'] > 0 and row['maximum'] == 40 for row in actual)
    assert data == before


def test_workload_reuses_closure_rules_across_periods(h, monkeypatch):
    target = h.seed['people'][0]
    h.policy({'kind': 'absence_closure', 'exclude_from_workload_targets': True})
    h.publish(h.shift(h.workspace(), '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                      people=[target])['workspace'])
    calls = []
    active = conditions.active_rules

    def counted(*args, **kwargs):
        calls.append(kwargs.get('catalogue_ids'))
        return active(*args, **kwargs)

    token = h.client('coordinator').cookies['rota_session']
    monkeypatch.setattr(conditions, 'active_rules', counted)
    monkeypatch.setattr(person_workload, 'active_rules', counted)
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, token, settings=h.settings)
        result = person_workload.read(db, actor, target, on=date(2026, 10, 5))
    assert len(result['periods']) == 4
    assert all(period['totals']['duties'] == 1 for period in result['periods'])
    assert 0 < len(calls) <= 3, calls


def _long_quota(target):
    return line(who=person(target), numbers={'min': {'value': 2, 'level': 'mandatory'}},
                settings={'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2027-04-01',
                                          'prorate_department_days': False}})


def test_pre_period_catalogue_keeps_the_original_v1_window():
    quota = catalogue_rule('duties_per_period', _long_quota(uid('p0')))
    data = {'policies': [quota], 'organisation': {'timezone': 'UTC'},
            'workspace': {'department_id': 'd', 'starts_on': '2027-03-01', 'ends_on': '2027-03-08'}}
    active = conditions.active_rules(data['policies'], context=data, catalogue_ids=person_workload._PRE_PERIOD_CATALOGUE_IDS)
    [window] = quotas.applicable_policies(data, active=active)
    assert [window] == quotas.applicable_policies(data)
    assert quotas.quota_context_bounds(window, 'UTC') == (
        datetime(2026, 10, 4, tzinfo=UTC), datetime(2027, 4, 1, tzinfo=UTC))


def test_v1_quota_includes_publications_outside_the_default_workload_window(h):
    target = h.seed['people'][0]
    october = h.workspace('October published', start='2026-10-05', end='2026-10-12')
    h.publish(h.shift(october, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                      people=[target])['workspace'])
    march = h.workspace('March published', start='2027-03-01', end='2027-03-08')
    h.publish(h.shift(march, '2027-03-03T08:00:00+01:00', '2027-03-03T12:00:00+01:00',
                      people=[target])['workspace'])
    rule = approve(h, propose(h, 'duties_per_period', [_long_quota(target)], catalogue_version=1)['record'])
    result = h.get('coordinator', f'/api/people/{target}/workload?on=2027-03-03')
    week = next(period for period in result['periods'] if period['key'] == 'this_week')
    assert week['complete'] and week['totals']['duties'] == 1
    assert [row['actual'] for row in week['quotas'] if row['policy_id'] == rule['id']] == [2]
