"""What an earlier build stored while a maximum was lost in the week in which somebody's own number begins (#5044): an open draft
says the breach when it is checked again, a published rota stays as issued, and the pages say what the check says."""
from contextlib import contextmanager
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import conditions
from tests.test_blank_strength_stored import breaches, finished_run, numbered, refused_at_apply, rota, stored
from tests.test_dated_person_quota_stored import WEEKS, steps
from tests.test_generation_superseded_apply import (_superseded_apply_pg_pool, _superseded_apply_sqlite_pool,  # noqa: F401
                                                    cp_sat_engine, h as sqlite, pg)  # noqa: F401
from tests.test_rule_catalogue_api import line, person
from tests.test_rule_catalogue_in_force import add_policy

WEDNESDAY = '2026-10-07'  # the rota has one duty on Monday, Tuesday and Wednesday


@pytest.fixture(params=['sqlite', pytest.param('pg', marks=pytest.mark.postgres)])
def h(request):
    return request.getfixturevalue(request.param)


@contextmanager
def earlier_build(patch):
    with numbered(patch, 'manual-core-90', 'cp-sat-90', 'bounded-greedy-70') as past:
        past.setattr(conditions, '_lines_count_together', lambda copies, *_: copies, raising=False)
        yield


def lines(h):  # noqa: F811
    """Everyone at most five duties a week, one person two from Wednesday."""
    week = {'block_quota': WEEKS}
    rows = [line(settings=week, numbers={'max': {'value': 5, 'level': 'mandatory'}}),
            line(who=person(h.seed['people'][0]), settings=week, numbers={'max': {'value': 2, 'level': 'mandatory'}}, starts_on=WEDNESDAY)]
    return add_policy(h, {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': rows}, name='Synthetic weekly duties',
                      approved_by=h.seed['identities']['approver'])


def older(h):  # noqa: F811
    return add_policy(h, {'kind': 'block_quota', 'comparison': 'maximum', 'amount': 5, **WEEKS}, name='Synthetic weekly duties',
                      approved_by=h.seed['identities']['approver'],
                      definition={'per_person': [{'person_id': h.seed['people'][0], 'amount': 2, 'starts_on': WEDNESDAY}]})


@pytest.fixture(params=[lines, older], ids=['lines', 'older format'])
def limit(request, h):  # noqa: F811
    return request.param(h)


def test_a_published_rota_stays_as_issued_and_its_live_page_says_the_breach(h, limit, monkeypatch):  # noqa: F811
    with earlier_build(monkeypatch):
        issued = steps(h, rota(h, [h.seed['people'][0]]))
    [publication] = h.get('coordinator', '/api/publications')['publications']
    page = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert page['original_validation']['valid'] and stored(h, issued)[1]['valid']
    shown = h.get('coordinator', f"/api/workspaces/{issued['id']}/summary")
    shown = shown.get('fix_list', shown)
    assert shown['summary']['must'] == 1 and shown['summary']['since']['new'] == 1
    again = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert (again['snapshot'], again['original_validation']) == (page['snapshot'], page['original_validation'])


def test_a_draft_is_checked_again_and_the_pages_say_the_same(h, limit, monkeypatch):  # noqa: F811
    first = h.seed['people'][0]
    with earlier_build(monkeypatch):
        draft = rota(h, [first])
        assert h.lifecycle(draft, 'validate')['validation']['valid']
    draft = h.detail(draft)['workspace']
    assert draft['validation_current'] is False
    checked = h.lifecycle(draft, 'validate')['validation']
    assert not checked['valid'] and breaches(checked['findings'], limit) == {'QUOTA_ABOVE_MAXIMUM'}
    report = h.get('coordinator', f"/api/workspaces/{draft['id']}/quotas?format=json&person_id={first}")
    assert {(row['actual'], row['amount'], row['status']) for row in report['rows'] if row['actual']} == {(3, 2, 'above_maximum'), (2, 5, 'met')}


def test_which_rule_applies_names_the_other_number_of_the_week(h, limit):  # noqa: F811
    def said(who, day):
        [row] = [row for row in h.get('coordinator', f"/api/policies/applies?person_id={h.seed['people'][who]}&day={day}")['rules']
                 if row['policy_id'] == limit['id']]
        return row['rule']['amount'], 'On other days of this week' in row['why']
    assert said(0, '2026-10-06') == (5, True) and said(0, WEDNESDAY) == (2, True)
    assert said(0, '2026-10-01') == (5, False) and said(0, '2026-10-12') == (2, False)
    assert said(1, WEDNESDAY) == (5, False)


def test_the_pages_say_which_of_two_ranks_has_the_week(h):  # noqa: F811
    """Promoted on Wednesday, from two duties a week to five: the later rank has the week in which both were worked, the earlier one its own days."""
    first, junior = h.seed['people'][0], h.seed['category']
    with transaction(h.app.state.engine, write=True) as db:
        [held] = db.scalars(select(m.Membership).where(m.Membership.person_id == first))
        rank = m.Category(department_id=held.department_id, name='Synthetic senior', starts_on=held.starts_on)
        db.add(rank)
        db.flush()
        senior, held.ends_on = rank.id, date.fromisoformat(WEDNESDAY)
        db.add(m.Membership(department_id=held.department_id, person_id=first, category_id=senior, starts_on=held.ends_on))
    week = {'block_quota': WEEKS}
    rows = [line(who={'conditions': [{'field': 'category_ids', 'values': [rank]}]}, settings=week, numbers={'max': {'value': value, 'level': 'mandatory'}})
            for rank, value in ((junior, 2), (senior, 5))]
    limit = add_policy(h, {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': rows}, name='Synthetic weekly duties',
                       approved_by=h.seed['identities']['approver'])
    draft = rota(h, [first])
    checked = h.lifecycle(draft, 'validate')['validation']
    assert not breaches(checked['findings'], limit)
    report = h.get('coordinator', f"/api/workspaces/{draft['id']}/quotas?format=json&person_id={first}")
    assert {(row['actual'], row['amount'], row['status']) for row in report['rows'] if row['actual']} == {(2, 2, 'met'), (3, 5, 'met')}

    def said(who, day):
        [row] = [row for row in h.get('coordinator', f"/api/policies/applies?person_id={h.seed['people'][who]}&day={day}")['rules']
                 if row['policy_id'] == limit['id']]
        assert not row['scope'].get('person_ids') and not row['scope']['conditions']  # as written
        return row['rule']['amount'], 'the one of the last day they work counts all the work' in row['why']
    assert said(0, '2026-10-06') == (2, True) and said(0, WEDNESDAY) == (5, True)
    assert said(0, '2026-09-23') == (2, False) and said(1, WEDNESDAY) == (2, False)


def test_a_finished_result_of_the_earlier_build_is_never_applied(h, limit, monkeypatch, cp_sat_engine):  # noqa: F811
    with earlier_build(monkeypatch):
        draft = rota(h, [])
        job = finished_run(h, draft)
    refused_at_apply(h, draft, job)
