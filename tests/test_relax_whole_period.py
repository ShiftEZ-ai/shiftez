"""Relax for one person: a limit that changes inside a week, a month or a run of days counts all of it, so the relaxed
number holds on every one of those days on which that number held. From Resolve issues and from the Fix list (#5044, #5401)."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from tests.test_rule_catalogue_api import approve, line, person, propose

REASON = 'Agreed with the person for these days only'
CODES = {'MAX_HOURS', 'MAX_DUTIES', 'CONSECUTIVE_DAYS', 'QUOTA_ABOVE_MAXIMUM'}
WEEK, MONTH = (('workload_limit', {'measure': 'duties', 'period': {'kind': kind}}) for kind in ('calendar_week', 'calendar_month'))
RUN = 'days_in_a_row', {}


def rota(h, days, start='2026-10-04', end='2026-10-11'):
    work = h.workspace(start=start, end=end)
    for day in days:
        work = h.shift(work, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00')['workspace']
    return work


def limits(h, kind, *numbers):
    """The rule with a line per (number, first day, day after its last): for one person where it has a date."""
    entry, period = kind
    rows = [line(**period, numbers={'max': {'value': number, 'level': 'mandatory'}}, **({'who': person(h.seed['people'][0])} if first or last else {}),
                 **{key: day for key, day in (('starts_on', first), ('ends_on', last)) if day}) for number, first, last in numbers]
    checked = h.client('coordinator').post(f'/api/rules/catalogue/{entry}/check', json={'catalogue_version': 2, 'lines': rows}).json()
    return rows, approve(h, propose(h, entry, rows, catalogue_version=2, acknowledged=[row['line_id'] for row in checked['overlaps']])['record'])


def broken(h, work):
    """{number: finding} of the limits the check says are broken."""
    h.command('coordinator', 'workspace.validate', {'reason': 'Check the rota'}, work['id'], h.detail(work)['workspace']['revision'])
    found = h.detail(work)['workspace']['validation']['findings']
    return {next(f['detail'][key] for key in ('amount', 'maximum') if key in f['detail']): f for f in found if f['code'] in CODES and f['severity'] == 'error'}


def from_issues(h, work, found):
    """Resolve issues sends the days of the finding (findings.ts findingDays)."""
    zone, span = ZoneInfo('Africa/Johannesburg'), found.get('window') or found
    a, b = (datetime.fromisoformat(span[key]).astimezone(zone) for key in ('start', 'end'))
    return str(a.date()), str((b - timedelta(milliseconds=1)).date() + timedelta(days=1))


def from_fix_list(h, work, found):
    """The Fix list sends the days of the cause's own action (app.ts fixAction)."""
    causes = h.get('coordinator', f"/api/workspaces/{work['id']}/fix-list")['causes']
    [scope] = [c['action']['scope'] for c in causes if c.get('action') and c['action']['kind'] == 'adjust_rota' and c['rule_lines'][0]['line'] == found['detail']['line']]
    return scope['starts_on'], scope['ends_on']


def relax(h, work, rule, row, days, amount):
    p0 = h.seed['people'][0]
    reply = h.client('coordinator').post(f"/api/policies/{rule['id']}/relax", json={
        'workspace_id': work['id'], 'person_id': p0, 'binding_line_id': row['id'], 'starts_on': days[0], 'ends_on': days[1]})
    assert reply.status_code == 200, reply.text
    seed = reply.json()['adjustment']
    current = h.detail(work)['workspace']
    h.command('coordinator', 'workspace.rule_adjust', {**seed, 'amount': amount, 'reason': REASON}, current['id'], current['revision'])
    return seed


def october(*days):
    return [f'2026-10-{day:02}' for day in days]


@pytest.mark.parametrize('way', [from_issues, from_fix_list], ids=['Resolve issues', 'Fix list'])
@pytest.mark.parametrize('kind,general,own,days,ends_on', [
    (WEEK, 3, 4, range(4, 10), '2026-10-11'), (WEEK, 5, 2, range(4, 9), '2026-10-11'),
    (MONTH, 14, 8, range(4, 14), '2026-10-18'), (RUN, 5, 3, range(4, 10), '2026-10-11'),
], ids=['more in a week', 'fewer in a week', 'fewer in a month', 'fewer days in a row'])
def test_the_relaxed_number_holds_wherever_the_persons_own_number_did(h, way, kind, general, own, days, ends_on):
    """Everyone has one number, a person another from Wednesday 7 October. Their work from before it counts against it too."""
    (_, row), rule = limits(h, kind, (general, None, None), (own, '2026-10-07', None))
    work = rota(h, october(*days), end=ends_on)
    found = broken(h, work)
    assert set(found) == {own}
    asked = way(h, work, found[own])
    seed = relax(h, work, rule, row, asked, len(days))
    assert (seed['starts_on'], seed['ends_on']) == ('2026-10-07', min(ends_on, asked[1]))
    assert broken(h, work) == {}
    with transaction(h.app.state.engine) as db:
        [event] = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.rule_adjust', m.AuditEvent.target_id == work['id'])).all()
        assert event.reason == REASON


@pytest.mark.parametrize('way,order', [(from_issues, (2, 3)), (from_issues, (3, 2)), (from_fix_list, (3, 2))],
                         ids=['Resolve issues', 'Resolve issues, the other first', 'Fix list'])
def test_relaxing_one_of_two_numbers_of_a_week_leaves_the_other(h, way, order):
    """Three until Tuesday, two from Wednesday, five worked: both count the five. Relaxed is the one that was chosen; the Fix list
    has both in one entry and offers them one after the other, as the rule lists them."""
    (_, first, then), rule = limits(h, WEEK, (6, None, None), (3, None, '2026-10-07'), (2, '2026-10-07', None))
    work = rota(h, october(*range(4, 9)))
    found = broken(h, work)
    assert set(found) == {2, 3}
    for number, left in zip(order, ({order[1]}, set()), strict=True):
        relax(h, work, rule, {3: first, 2: then}[number], way(h, work, found[number]), 5)
        assert set(broken(h, work)) == left


def test_days_on_which_the_number_does_not_hold_are_refused(h):
    (_, own), rule = limits(h, WEEK, (3, None, None), (4, '2026-10-07', None))
    work = rota(h, october(*range(4, 10)))
    broken(h, work)
    reply = h.client('coordinator').post(f"/api/policies/{rule['id']}/relax", json={
        'workspace_id': work['id'], 'person_id': h.seed['people'][0], 'binding_line_id': own['id'], 'starts_on': '2026-10-04', 'ends_on': '2026-10-07'})
    assert reply.status_code == 422 and reply.json()['error']['code'] == 'RELAX_PERIOD', reply.text


@pytest.mark.parametrize('whole', [True, False], ids=['the days of the finding', 'its first day'])
def test_an_exception_covers_a_week_only_with_all_its_days(h, whole):
    rule = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, exception=True)
    work = rota(h, october(4, 5, 6))
    [found] = broken(h, work).values()
    first, last = from_issues(h, work, found)
    assert (first, last) == ('2026-10-04', '2026-10-11')
    [asked] = h.command('coordinator', 'exception.create_many', {'reason': REASON, 'items': [
        {'policy_id': rule['id'], 'person_id': h.seed['people'][0], 'starts_on': first, 'ends_on': last if whole else '2026-10-05'}]})['records']
    assert set(broken(h, work)) == {2}
    h.command('approver', 'exception.approve', {'reason': 'Independent review'}, asked['id'], asked['revision'])
    assert set(broken(h, work)) == (set() if whole else {2})
