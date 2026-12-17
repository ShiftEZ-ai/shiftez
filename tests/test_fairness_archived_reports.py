"""Archiving a published rota takes it out of every fairness report until Restore; its ledger rows are retained."""
import json
from urllib.parse import quote

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import fairness
from tests.test_staff_wishes import wish

PERIOD = 'starts_on=2026-10-01&ends_on=2026-11-01'
REASON = 'Retain this rota in audited history'
WORKLOAD = ['person.workload:duties', 'person.workload:weekends', 'person.workload:wishes_declined']


def session(h, workspace, day, people):
    start, end = f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00'
    return h.shift(workspace, start=start, end=end, people=people)['workspace']


def ledger_rows(h, publication_id, *, ids=False):
    with transaction(h.app.state.engine) as db:
        L = m.FairnessLedger
        columns = (L.metric_key, L.person_id, L.other_person_id, L.bucket, L.value, L.expected) + ((L.id,) if ids else ())
        return sorted((tuple(row) for row in db.execute(select(*columns).where(L.publication_id == publication_id))), key=repr)


def who(person):
    return quote(json.dumps({'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]}))


def reports(h, a, b):
    """Every fairness report a planner reads for person `a` over October."""
    def by_person(path):
        return {r['person_id']: r['value'] for r in h.get('coordinator', path)['people']}

    goals = h.get('coordinator', '/api/fairness/goals?' + PERIOD)
    exposure = h.get('coordinator', f'/api/fairness/exposure?rows={who(a)}&cols={who(b)}&' + PERIOD)
    standing = h.get('coordinator', f'/api/people/{a}/fairness?' + PERIOD)
    response = h.client('coordinator').post('/api/people/properties', json={
        'person_ids': [a, b], 'keys': WORKLOAD, 'period': {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}})
    assert response.status_code == 200, response.text
    return {
        'duties': by_person('/api/fairness/distribution?metric=duties&' + PERIOD),
        'weekends': by_person('/api/fairness/distribution?metric=weekends&' + PERIOD),
        'available': {r['person_id']: r['available_days'] for r in h.get(
            'coordinator', '/api/fairness/distribution?metric=duties&' + PERIOD)['people']},
        'wishes': by_person('/api/fairness/distribution?metric=wishes_declined&' + PERIOD),
        'exposure': exposure['cells'],
        'sessions': [p['starts_on'] for p in h.get(
            'coordinator', f'/api/fairness/sessions?person_id={a}&metric=duties&' + PERIOD)['publications']],
        'weekend_total': h.get('coordinator', f'/api/fairness/sessions?person_id={a}&metric=weekends&' + PERIOD)['metric_value'],
        'wish_sessions': [p['starts_on'] for p in h.get(
            'coordinator', f'/api/fairness/sessions?person_id={a}&metric=wishes_declined&' + PERIOD)['publications']],
        'score_trend': [p['starts_on'] for p in goals['score_trend']],
        'goal_trend': sorted({t['starts_on'] for g in goals['goals'] for t in g['trend']}),
        'person_trend': sorted({t['starts_on'] for g in standing['goals'] for t in g['trend']}),
        'properties': response.json(),
    }


def test_archived_published_rota_leaves_fairness_reports_until_restore(h):
    a, b, _ = h.seed['people']
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'period': 'month'}, severity='advisory')
    wish(h, '2026-10-06', points=2)
    archived = session(h, session(h, h.workspace('Archived week'), 9, [a, b]), 6, [a])  # Friday 9 October
    archived_id = h.publish(archived)['publication_id']
    archived = h.detail(archived)['workspace']
    kept = session(h, h.workspace('Completed week', '2026-10-11', '2026-10-18'), 12, [a])
    h.publish(kept)

    before = reports(h, a, b)
    assert before['duties'][a] == 3 and before['duties'][b] == 1
    assert before['weekends'][a] == 1 and before['wishes'][a] == 2 and before['exposure'] == [[1.0]]
    assert before['sessions'] == before['score_trend'] == ['2026-10-04', '2026-10-11']
    assert before['weekend_total'] == 1 and before['wish_sessions'] == ['2026-10-04']
    assert '2026-10-04' in before['goal_trend'] and '2026-10-04' in before['person_trend']
    assert before['properties'][a] == {'person.workload:duties': 3, 'person.workload:weekends': 1,
                                       'person.workload:wishes_declined': 2}
    retained = ledger_rows(h, archived_id)
    assert retained

    archived = h.command('coordinator', 'workspace.archive', {'reason': REASON},
                         archived['id'], archived['revision'])['workspace']
    after = reports(h, a, b)
    # The completed rota still counts; the archived one counts nowhere.
    assert after['duties'][a] == 1 and after['duties'].get(b, 0) == 0
    assert after['weekends'].get(a, 0) == 0 and after['wishes'].get(a, 0) == 0 and after['exposure'] == [[0.0]]
    assert after['available'][a] < before['available'][a]
    assert after['sessions'] == after['score_trend'] == ['2026-10-11']
    assert after['weekend_total'] == 0 and after['wish_sessions'] == []
    assert '2026-10-04' not in after['goal_trend'] and '2026-10-04' not in after['person_trend']
    assert after['properties'][a] == {'person.workload:duties': 1, 'person.workload:weekends': 0,
                                      'person.workload:wishes_declined': 0}

    # Archive and a backfill while archived keep the rota's rows, so Restore needs no rebuild.
    assert ledger_rows(h, archived_id) == retained
    with transaction(h.app.state.engine, write=True) as db:
        fairness.backfill(db, h.seed['department_id'])
    assert ledger_rows(h, archived_id) == retained

    h.lifecycle(archived, 'restore')
    assert reports(h, a, b) == before


def goal_receipts(h, publication_id):
    """Each goal receipt with its value and expected share."""
    return [row for row in ledger_rows(h, publication_id) if row[0].startswith('goal:')]


def other_facts(h, publication_id):
    """Every non-goal fact with its value and row id."""
    return [row for row in ledger_rows(h, publication_id, ids=True) if not row[0].startswith('goal:')]


def test_restore_recomputes_goal_receipts_of_later_publications_rebuilt_while_archived(h):
    a, b, _ = h.seed['people']
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'period': 'month'}, severity='advisory')
    archived = session(h, session(h, h.workspace('Archived week'), 6, [a]), 7, [a])
    h.publish(archived)
    archived = h.detail(archived)['workspace']
    later = session(h, h.workspace('Later week', '2026-10-11', '2026-10-18'), 12, [b])
    later_id = h.publish(later)['publication_id']
    before = goal_receipts(h, later_id)
    assert before

    h.command('coordinator', 'workspace.archive', {'reason': REASON}, archived['id'], archived['revision'])
    # A later publication rebuilt while the rota is archived reads history without it.
    with transaction(h.app.state.engine, write=True) as db:
        fairness.backfill(db, h.seed['department_id'])
    assert goal_receipts(h, later_id) != before
    facts = other_facts(h, later_id)
    assert facts

    h.lifecycle(h.detail(archived)['workspace'], 'restore')
    assert goal_receipts(h, later_id) == before
    # Only goal receipts are replaced: the other facts keep their values and row ids.
    assert other_facts(h, later_id) == facts


def test_restore_keeps_later_facts_when_leave_changed_after_publication(h):
    a, b, c = h.seed['people']
    archived = session(h, h.workspace('Archived week'), 6, [a])
    h.publish(archived)
    archived = h.detail(archived)['workspace']
    later = session(h, h.workspace('Later week', '2026-10-11', '2026-10-18'), 12, [b])
    later_id = h.publish(later)['publication_id']
    # Leave recorded after the later week was published; a rebuild would drop c's available day.
    h.command('coordinator', 'availability.record', {'person_id': c, 'kind': 'recorded_leave', 'private_reason': 'Leave',
              'start': '2026-10-13T00:00:00+02:00', 'end': '2026-10-14T00:00:00+02:00'})
    later_period = 'starts_on=2026-10-11&ends_on=2026-10-18'

    def available():
        return {r['person_id']: r['available_days'] for r in h.get(
            'coordinator', '/api/fairness/distribution?metric=duties&' + later_period)['people']}

    facts, days = other_facts(h, later_id), available()
    assert days[c] == 7 and sum(1 for row in facts if row[0] == 'available_days' and row[1] == c) == 7

    archived = h.command('coordinator', 'workspace.archive', {'reason': REASON},
                         archived['id'], archived['revision'])['workspace']
    h.lifecycle(archived, 'restore')
    # Restore may refresh the later week's goal receipts, never its other facts or availability totals.
    assert other_facts(h, later_id) == facts and available() == days
    assert goal_receipts(h, later_id)
