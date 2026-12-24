"""A limit counted over one block and written without dates: the check, the approver and the rota check read the same year,
and no answer 200 stands for a limit that is already over."""
from datetime import date, datetime
import uuid

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .test_bulk import REASON, preview
from .test_rule_catalogue_api import approve, propose
from .test_rule_lines import line
from .test_scheduling_facts_api import workload

BLOCK, WEEK = {'measure': 'duties', 'period': {'kind': 'block'}}, {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
OVER = 'This limit would already have ended on 8 Jan 2025. Enter a later start.'


def limit(value=30, **more):
    return line(numbers={'max': {'value': value, 'level': 'mandatory'}}, **{**BLOCK, **more})


@pytest.fixture
def today(h, monkeypatch):
    """The department's day, for every page and for signing in."""
    def set_day(day):
        monkeypatch.setattr(m, 'clock_now', lambda: datetime.fromisoformat(day + 'T09:00:00+00:00'))
        for client in h.clients.values():
            client.close()
        h.clients.clear()
    set_day('2026-01-10')
    return set_day


def in_force(h):
    """A workload rule in force since 10 Jan 2026, with a weekly limit."""
    return approve(h, propose(h, 'workload_limit', [limit(5, **WEEK)], catalogue_version=2)['record'])


def dates(row, ident):
    [found] = [(one['starts_on'], one['ends_on']) for one in row['definition']['rule']['lines'] if one['id'] == ident]
    return found


def checked(h, lines):
    reply = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines})
    assert reply.status_code == 200, reply.text
    return reply.json()


def by_page(h, rule, new, status=200):
    lines = [*(rule['definition']['rule']['lines'] if rule else []), new]
    said = propose(h, 'workload_limit', lines, status, rule and rule['revision'], policy_id=rule and rule['id'], catalogue_version=2)
    return said['record'] if status == 200 else said['error']


def by_bulk(h, rule, new, status=200):
    item = ({'target_id': rule['id'], 'expected_revision': rule['revision'], 'payload': {'add_lines': [new]}} if rule else
            {'payload': {'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'lines': [new]}})
    body = {'item_kind': 'rule.propose', 'reason': REASON, 'items': [item]}
    row = preview(h, 'coordinator', body)['items'][0]
    said = h.command('coordinator', 'bulk.apply', body, status=status)
    if status == 200:
        return said['items'][0]['results'][0]['record']
    assert row['result'] == 'problem' and OVER in row['issues'][0]['message'], row
    return said['error']


WRITERS = {'page': by_page, 'bulk': by_bulk}


@pytest.mark.parametrize('writer', WRITERS)
@pytest.mark.parametrize('day, last', [('2026-11-20', '2027-11-20'), ('2027-03-01', '2028-02-29'), ('2028-02-29', '2029-02-28'), (None, '2027-01-10')])
def test_it_begins_on_the_day_it_is_written_and_the_check_says_so(h, today, writer, day, last):
    rule = in_force(h) if day else None
    today(day or '2026-01-10')
    new = limit()
    said = checked(h, [*(rule['definition']['rule']['lines'] if rule else []), new])
    saved = WRITERS[writer](h, rule, new)
    assert tuple(said['dated'][new['id']]) == dates(saved, new['id']) == (day or '2026-01-10', last)
    if rule:  # the rule and its other lines keep their dates
        kept = rule['definition']['rule']['lines'][0]['id']
        assert (saved['starts_on'], dates(saved, kept)) == (rule['starts_on'], dates(rule, kept))
    today('2028-12-01')  # the approver decides later: what was read is what comes into force
    assert dates(approve(h, saved), new['id']) == (day or '2026-01-10', last)


def test_in_a_rule_that_begins_later_it_begins_with_the_rule(h, today):
    rule = in_force(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, rule['id']).starts_on = date(2026, 6, 1)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    today('2026-03-01')
    new = limit()
    lines = [*rule['definition']['rule']['lines'], new]
    assert tuple(checked(h, lines)['dated'][new['id']]) == dates(by_page(h, rule, new), new['id']) == ('2026-06-01', '2027-06-01')


@pytest.mark.parametrize('writer', WRITERS)
@pytest.mark.parametrize('beside', [False, True], ids=['alone', 'beside_another_line'])
def test_one_that_would_already_be_over_is_refused_by_every_writer(h, today, writer, beside):
    rule = in_force(h) if beside else None
    today('2026-11-20')
    new = limit(starts_on='2024-01-10')
    error = WRITERS[writer](h, rule, new, status=422)
    if writer == 'page':
        assert (error['code'], error['message']) == ('LIMIT_ALREADY_ENDED', OVER)
    [issue] = checked(h, [*(rule['definition']['rule']['lines'] if rule else []), new])['issues']
    assert (issue['message'], issue['field']) == (OVER, f'definition.rule.lines.{int(beside)}')
    assert h.get('coordinator', '/api/policies?status=proposed')['policies'] == []
    # A start in the last year is accepted, with its true end.
    assert dates(WRITERS[writer](h, rule, limit(id=new['id'], starts_on='2026-01-20')), new['id']) == ('2026-01-20', '2027-01-20')


def test_a_personal_limit_does_the_same(h, today):
    today('2026-11-20')
    ask = workload(h, 30)
    ask['line']['period'] = {'kind': 'block'}
    error = h.command('coordinator', 'person.workload.propose', {**ask, 'line': {**ask['line'], 'starts_on': '2024-01-10'}}, status=422)['error']
    assert (error['code'], error['message']) == ('LIMIT_ALREADY_ENDED', OVER)
    fact = h.command('coordinator', 'person.workload.propose', ask)['fact']
    assert (fact['starts_on'], fact['ends_on']) == (fact['data']['line']['starts_on'], fact['data']['line']['ends_on']) == ('2026-11-20', '2027-11-20')


def test_a_stored_line_sent_as_it_was_keeps_its_dates(h, today):
    """Stored without dates by an older release, it is read from the start of its rule, and so it stays."""
    rule = approve(h, propose(h, 'workload_limit', [limit(5, **WEEK), limit()], catalogue_version=2)['record'])
    old = rule['definition']['rule']['lines'][1]['id']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        lines = [{**one, 'starts_on': None, 'ends_on': None} if one['id'] == old else one for one in row.definition['rule']['lines']]
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': lines}}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    today('2026-11-20')
    new = limit(12, who={'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]})
    for sent in (lines[1], {**lines[1], 'starts_on': '2026-01-10', 'ends_on': '2027-01-10'}):  # as stored, and as it is read
        assert checked(h, [lines[0], sent, new])['dated'].get(old, ['2026-01-10', '2027-01-10']) == ['2026-01-10', '2027-01-10']
        saved = propose(h, 'workload_limit', [lines[0], sent, new], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record']
        assert (dates(saved, old), dates(saved, new['id'])) == (('2026-01-10', '2027-01-10'), ('2026-11-20', '2027-11-20'))
        h.command('coordinator', 'policy.decline', {'reason': 'Synthetic reason'}, saved['id'], saved['revision'])


@pytest.mark.parametrize('period, first', [({'kind': 'calendar_week'}, None), ({'kind': 'rolling', 'days': 14}, None), ({'kind': 'calendar_month'}, '2026-01-10'),
                                           ({'kind': 'fixed', 'days': 14}, '2026-01-10')], ids=['week', 'rolling', 'month', 'fixed'])
def test_a_repeating_limit_begins_where_it_began_before(h, today, period, first):
    rule = in_force(h)
    today('2026-11-20')
    new = limit(20, period=period, who={'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]})
    assert dates(by_page(h, rule, new), new['id']) == (first, None)


# The dates of a stored line can come partly from its rule and partly from the line or its block (rule from 10 Jan 2026, no end).
QUOTA = {'metric': 'duties', 'window_alignment': 'calendar_week'}
PARTLY = {
    'line end': ('duties_per_week', {'ends_on': '2026-12-01'}, {}), 'block end': ('duties_per_week', {}, {**QUOTA, 'ends_on': '2026-12-01'}),
    'count, line end': ('other_counts_per_period', {'ends_on': '2026-12-01'}, {'metric': 'session_units'}),
    'count, line start and block end': ('other_counts_per_period', {'starts_on': '2026-01-10'}, {'metric': 'session_units', 'ends_on': '2026-12-01'}),
    'count, block start and line end': ('other_counts_per_period', {'ends_on': '2026-12-01'}, {'metric': 'session_units', 'starts_on': '2026-01-11'}),
}


@pytest.mark.parametrize('case', PARTLY)
def test_a_stored_line_with_part_of_its_dates_is_left_as_it_was(h, today, case):
    """Beside a new limit it is sent as it is stored, or left out: it is saved as before this change, from the start of its rule."""
    catalogue_id, own, block = PARTLY[case]
    rule = approve(h, propose(h, catalogue_id, [line(numbers={'min': {'value': 1, 'level': 'mandatory'}}, starts_on='2026-01-10', ends_on='2026-12-01',
                                                     settings={'block_quota': {'metric': block.get('metric', 'duties')}})])['record'])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        [one] = row.definition['rule']['lines']
        one = {**one, 'starts_on': None, 'ends_on': None, 'settings': {'block_quota': block} if block else {}, **own}
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': [one]}}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    today('2026-11-20')
    from apps.api.services.rule_catalogue import with_blocks
    [before] = with_blocks(catalogue_id, {}, [one], '2026-01-10')
    new = {**one, 'id': str(uuid.uuid4()), 'starts_on': '2026-11-20', 'ends_on': '2026-12-01', 'settings': {'block_quota': {'metric': block.get('metric', 'duties')}},
           'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]}}
    saved = propose(h, catalogue_id, [one, new], 200, rule['revision'], policy_id=rule['id'])['record']['definition']['rule']['lines'][0]
    assert {key: saved.get(key) for key in ('starts_on', 'ends_on')} == {key: before.get(key) for key in ('starts_on', 'ends_on')}
    assert saved['settings'].get('block_quota', {}).items() >= before['settings'].get('block_quota', {}).items()
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, rule['id']).definition['rule']['lines'] == [one]


def test_a_weekly_limit_changed_to_one_block_begins_today(h, today):
    """It had no dates because it needed none; as a block it is newly written."""
    rule = in_force(h)
    [weekly] = rule['definition']['rule']['lines']
    today('2027-03-01')
    block = {**limit(5), 'id': weekly['id']}
    saved = propose(h, 'workload_limit', [block], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record']
    assert tuple(checked(h, [block])['dated'][weekly['id']]) == dates(saved, weekly['id']) == ('2027-03-01', '2028-02-29')
