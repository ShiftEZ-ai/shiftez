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


def person(h, place=0):
    return {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][place]]}]}


def several(h, rule, new, status=200):
    """Beside other new lines of one proposal."""
    lines = [*(rule['definition']['rule']['lines'] if rule else []), limit(9, who=person(h)), new]
    said = propose(h, 'workload_limit', lines, status, rule and rule['revision'], policy_id=rule and rule['id'], catalogue_version=2)
    return said['record'] if status == 200 else said['error']


def combining(h, rule, new, status=200):
    """Sent along when the rule takes over an older one, whose start is long ago."""
    older = h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, {'person_ids': [h.seed['people'][1]]})
    said = propose(h, 'workload_limit', [*(rule['definition']['rule']['lines'] if rule else []), limit(6, who=person(h, 1), **WEEK), new], status, rule and rule['revision'],
                   policy_id=rule and rule['id'], catalogue_version=2, consolidates=[{'id': older['id'], 'revision': older['revision']}])
    return said['record'] if status == 200 else said['error']


def personal(h, rule, new, status=200):
    ask = {**workload(h), 'line': new}
    said = h.command('coordinator', 'person.workload.propose', ask, status=status)
    if status != 200:
        return said['error']
    return {'definition': {'rule': {'lines': [said['fact']['data']['line']]}}}


# Every way to save a line. Not in the table, because they write none: a conversion takes over lines with the dates they
# have, a plain rule refuses the catalogue's kind, and the Undo of a decline brings the same proposal back (below).
EVERY = {**WRITERS, 'several': several, 'combining': combining, 'personal': personal}


@pytest.mark.parametrize('writer', EVERY)
@pytest.mark.parametrize('beside', [False, True], ids=['alone', 'beside_another_line'])
def test_one_that_would_already_be_over_is_refused_by_every_writer(h, today, writer, beside):
    """Written anew, or as a copy of a line with its old start and no end."""
    beside = beside or writer == 'combining'  # a department takes over an older rule once it has one of the new form
    rule = in_force(h) if beside else None
    today('2026-11-20')
    new = limit(starts_on='2024-01-10')
    error = EVERY[writer](h, rule, new, status=422)
    if writer != 'bulk':
        assert (error['code'], error['message']) == ('LIMIT_ALREADY_ENDED', OVER)
    [issue] = checked(h, [*(rule['definition']['rule']['lines'] if rule else []), new])['issues']
    assert (issue['message'], issue['field']) == (OVER, f'definition.rule.lines.{int(beside)}')
    assert h.get('coordinator', '/api/policies?status=proposed')['policies'] == []
    with transaction(h.app.state.engine) as db:
        assert db.query(m.SchedulingFact).count() == 0


@pytest.mark.parametrize('writer', EVERY)
def test_with_no_dates_or_a_start_in_the_last_year_every_writer_saves_the_dates_the_check_names(h, today, writer):
    rule = in_force(h)
    today('2027-03-01')
    for own, expected in (({}, ('2027-03-01', '2028-02-29')), ({'starts_on': '2026-04-20'}, ('2026-04-20', '2027-04-20'))):
        new = limit(**own)
        assert tuple(checked(h, [*rule['definition']['rule']['lines'], new])['dated'][new['id']]) == expected
        saved = EVERY[writer](h, rule, new)
        assert dates(saved, new['id']) == expected
        if writer == 'personal':
            break
        h.command('coordinator', 'policy.decline', {'reason': 'Synthetic reason'}, saved['id'], saved['revision'])


@pytest.mark.parametrize('own, expected', [
    ({'ends_on': '2027-09-01'}, ('2027-03-01', '2027-09-01')), ({'ends_on': '2026-06-01'}, ('2026-01-10', '2026-06-01')),
    ({'period': {'kind': 'block', 'starts_on': '2026-06-01'}}, ('2026-06-01', '2027-06-01'))], ids=['end to come', 'end that has passed', 'first day of the block'])
def test_a_line_with_half_of_its_dates_gets_the_same_other_half_in_the_check_and_when_it_is_saved(h, today, own, expected):
    rule = in_force(h)
    today('2027-03-01')
    new = limit(**own)
    said = checked(h, [*rule['definition']['rule']['lines'], new])
    assert said['issues'] == [] and tuple(said['dated'][new['id']]) == expected == dates(by_page(h, rule, new), new['id'])


def test_the_undo_of_a_decline_brings_back_the_same_dates_and_says_when_they_are_over(h, today):
    rule = in_force(h)
    new = limit(starts_on='2026-01-20')
    saved = by_page(h, rule, new)
    declined = h.command('coordinator', 'policy.decline', {'reason': 'Synthetic reason'}, saved['id'], saved['revision'])['record']
    today('2027-03-01')
    back = h.command('coordinator', 'policy.restore_proposal', {'reason': 'Undo'}, declined['id'], declined['revision'])['record']
    assert dates(back, new['id']) == dates(saved, new['id']) == ('2026-01-20', '2027-01-20')
    entry = next(one for one in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if one['id'] == 'workload_limit')
    assert [one['message'] for one in entry['proposed']['check']['warnings'] if one['kind'] == 'already_ended'] == ['Already ended on 19 Jan 2027']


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
    """Changing a saved weekly limit in place to a block drops external work (#4535), so it is refused; a new block line begins today."""
    rule = in_force(h)
    [weekly] = rule['definition']['rule']['lines']
    today('2027-03-01')
    block = {**limit(5), 'id': weekly['id']}
    error = propose(h, 'workload_limit', [block], 422, rule['revision'], policy_id=rule['id'], catalogue_version=2)['error']
    assert error['code'] == 'SOLVER_RULE_INCOMPATIBLE'
    assert any(d['code'] == 'COUNTING_MODE_CHANGE' for d in error['details'])
    assert any(issue['code'] == 'COUNTING_MODE_CHANGE' for issue in checked(h, [block])['issues'])
    fresh = limit(5, who=person(h))
    saved = propose(h, 'workload_limit', [weekly, fresh], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record']
    assert tuple(checked(h, [weekly, fresh])['dated'][fresh['id']]) == dates(saved, fresh['id']) == ('2027-03-01', '2028-02-29')
