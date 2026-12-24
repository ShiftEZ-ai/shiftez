"""A rota is not submitted, approved or published while a rule in force that protects someone, or may, is damaged (#4546)."""
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.rule_catalogue import RULE_CATALOGUE
from packages.domain import rule_damage
from packages.domain.rule_damage import notices
from .governance_support import second_department
from .test_organisation_isolation import second_organisation
from .test_rule_damage import DAMAGE, FACT, HIDDEN, LISTED, REST, alone, but, change, kind_of, store

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
STEPS = {'submit': 'coordinator', 'approve': 'approver', 'publish': 'coordinator'}
UNKNOWN_KIND, SWITCH_IS_NULL = DAMAGE['unknown kind'], DAMAGE['switch is null']


def reach(h, rota, step, monkeypatch):
    """The rota just before this step, as a release without the stop left it: the damage was there all along, so no input changed."""
    with monkeypatch.context() as patch:
        patch.setattr(rule_damage, 'notices', lambda _record: [])
        for before in list(STEPS)[:list(STEPS).index(step)]:
            rota = h.lifecycle(rota, before, STEPS[before])['workspace']
    return rota


def refused(h, rota, step='submit', **payload):
    status = h.detail(rota)['workspace']['status']
    error = h.command(STEPS[step], f'workspace.{step}', {'reason': 'Synthetic decision', **payload}, rota['id'], rota['revision'], status=422)['error']
    assert error['code'] == 'VALIDATION_FAILED', error
    assert h.detail(rota)['workspace']['status'] == status
    return error


@BOTH
@pytest.mark.parametrize('step', STEPS)
@pytest.mark.parametrize('name', ['unknown kind', 'switch is null'])
def test_each_step_stops_beside_a_damaged_safety_rule(h, monkeypatch, name, step):
    alone(h)
    ident = store(h, DAMAGE[name], kind=kind_of(DAMAGE[name]))
    rota = reach(h, h.shift(h.workspace())['workspace'], step, monkeypatch)
    error = refused(h, rota, step)
    assert [(one['rule_id'], one['mandatory']) for one in error['details']['rule_notices']] == [(ident, True)]
    # A rule of a newer version is never to be retired; a damaged one is.
    assert ('Do not retire it.' in error['message'], 'Retire it, then add it again.' in error['message']) == (
        (True, False) if name == 'unknown kind' else (False, True))
    assert not h.get('coordinator', '/api/publications')['publications']


def test_acknowledging_a_gap_does_not_waive_a_damaged_rule(h, monkeypatch):
    alone(h)
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties', 'comparison': 'minimum', 'amount': 3},
             {'person_id': h.seed['people'][0]})
    ident = store(h, UNKNOWN_KIND)
    rota = h.shift(h.workspace())['workspace']
    [cause] = [one for one in h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes'] if one['acknowledgeable']]
    gaps = {'acknowledgements': [{'cause_id': cause['id'], 'reason': 'Acknowledge the shortfall'}]}
    assert [one['rule_id'] for one in refused(h, rota, **gaps)['details']['rule_notices']] == [ident]
    refused(h, rota, acknowledgements=[*gaps['acknowledgements'], {'cause_id': ident, 'reason': 'Accept the damaged rule'}])
    with monkeypatch.context() as patch:
        patch.setattr(rule_damage, 'notices', lambda _record: [])
        rota = h.command('coordinator', 'workspace.submit', {'reason': 'Synthetic decision', **gaps}, rota['id'], rota['revision'])['workspace']

    def decide(accept):
        return {'decisions': [{'item_id': cause['id'], 'kind': 'gap', 'accept': accept, 'reason': 'Synthetic review'}]}
    refused(h, rota, 'approve', **decide(True))
    # The rota can still go back to its coordinator.
    returned = h.command('approver', 'workspace.approve', {'reason': 'Return it', **decide(False)}, rota['id'], rota['revision'])
    assert returned['workspace']['status'] == 'draft'


def test_a_rota_in_review_can_be_reopened_and_goes_on_once_the_rule_is_replaced(h, monkeypatch):
    alone(h)
    ident = store(h, SWITCH_IS_NULL, kind='catalogue')
    rota = reach(h, h.shift(h.workspace())['workspace'], 'approve', monkeypatch)
    refused(h, rota, 'approve')
    rota = h.lifecycle(rota, 'reopen')['workspace']
    refused(h, rota)
    change(h, ident, LISTED)
    assert h.publish(rota)['workspace']['status'] == 'published'


def test_a_rule_the_check_cannot_read_at_all_is_a_refusal_and_not_an_error(h):
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    ident = store(h, REST)
    for name in ('unknown rule of the catalogue', 'empty', 'line is null', 'hours as text'):
        change(h, ident, DAMAGE[name], kind=kind_of(DAMAGE[name]))
        error = h.lifecycle(rota, 'submit', status=422)['error']
        assert (error['code'], [one['rule_id'] for one in error['details']['rule_notices']]) == ('VALIDATION_FAILED', [ident]), name


def test_a_personal_limit_this_version_cannot_read_stops_it_too(h):
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    ident = store(h, but(FACT, moon=1), m.SchedulingFact)
    assert [(one['rule_id'], one['source_kind']) for one in refused(h, rota)['details']['rule_notices']] == [(ident, 'fact')]


def test_only_a_rule_in_force_on_a_day_of_this_rota_stops_it(h):
    """The rota has the days 4 to 10 October; the end of a rule is the first day without it."""
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    other = h.workspace('Another rota', '2026-11-01', '2026-11-08')
    ident = store(h, UNKNOWN_KIND)
    for days in ((date(2026, 9, 1), date(2026, 10, 5)), (date(2026, 10, 10), None), (date(2026, 10, 6), date(2026, 10, 7))):
        change(h, ident, UNKNOWN_KIND, starts_on=days[0], ends_on=days[1])
        refused(h, rota)
    change(h, ident, {**UNKNOWN_KIND, 'workspace_id': rota['id']})
    refused(h, rota)
    change(h, ident, UNKNOWN_KIND, status='retired', active=False)

    department = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        second_organisation(db, 'not-a-password')
        foreign = db.query(m.Department).filter_by(name='Second organisation department (test)').one().id
    entries = iter([one['id'] for one in RULE_CATALOGUE if one['safety'] and one['id'] != 'rest_between_duties'])
    for harmless in (
            {'status': 'retired', 'active': False}, {'status': 'retired'}, {'active': False}, {'status': 'proposed'},
            {'starts_on': date(2026, 9, 1), 'ends_on': date(2026, 10, 4)}, {'starts_on': date(2026, 10, 11)},
            {'department_id': department}, {'department_id': foreign}):
        store(h, UNKNOWN_KIND, **harmless)
        body = {**SWITCH_IS_NULL, 'rule': {**SWITCH_IS_NULL['rule'], 'id': next(entries)}}  # one rule in force for an entry
        assert notices({'id': '', 'definition': body, 'kind': 'catalogue'})[0]['mandatory']
        store(h, body, **{'kind': 'catalogue', **harmless})
    store(h, {**UNKNOWN_KIND, 'workspace_id': other['id']})
    store(h, HIDDEN['switched off with a negative number'], kind='catalogue')
    store(h, DAMAGE['overtime as text'], kind='max_hours')  # damaged, and protects nobody
    store(h, REST)
    store(h, FACT, m.SchedulingFact)
    published = h.publish(rota)
    assert published['workspace']['status'] == 'published'


def test_beside_two_kinds_of_damage_the_refusal_tells_nobody_to_retire_the_wrong_rule(h):
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    found = {store(h, UNKNOWN_KIND, name='Night rest'), store(h, DAMAGE['hours as text'], name='Weekend rest')}
    error = refused(h, rota)
    assert {one['rule_id'] for one in error['details']['rule_notices']} == found
    assert not [word for word in ('etire', 'Night rest', 'Weekend rest') if word in error['message']]
