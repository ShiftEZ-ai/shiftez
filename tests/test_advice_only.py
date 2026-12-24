"""A mandatory "No limit" beside numbers that are all advice: the rule only recommends, and says so. It is never refused."""
from datetime import date, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.rule_catalogue import with_blocks
from apps.api.services.rule_numbers import check_warnings, one_each, true_on
from packages.contracts.rule_catalogue import CATALOGUE_REGISTRIES
from packages.contracts.schemas import ADVICE_ONLY, ADVICE_ONLY_FIX, NO_NUMBER
from packages.domain.conditions import active_rules, effective_severity
from packages.domain.rule_numbers import advice_notice, lacks_number, notice, number_ceases, only_recommends
from .test_mandatory_number import CAP, NONE, NUMBER, RULE, WEEK, before, combined, number, offer, refused, rota_only  # noqa: F401
from .test_rule_catalogue_api import approve, line, person

DAY = '2026-10-03'  # the day the tests run on (conftest)
ADVICE = {'max': {'value': 3, 'level': 'medium'}}
ONE, OTHER = person('00000000-0000-4000-8000-000000000001'), person('00000000-0000-4000-8000-000000000002')


def rule(*lines, ident=RULE, version=2, **more):
    return {'kind': 'catalogue', 'id': ident, 'catalogue_version': version, 'on': True, 'settings': {}, 'lines': list(lines), **more}


def row(*lines, ident=RULE, **more):
    return {'id': 'r', 'status': 'active', 'active': True, 'starts_on': '2026-01-01', 'ends_on': None, 'definition': {'rule': rule(*lines, ident=ident)}, **more}


def said(record, day, last=None, **more):
    return [n['effect'] for n in one_each(true_on([(n, []) for n in (notice(record), advice_notice(record)) if n], day, last, **more))]


def store(h, value, name='Synthetic advice', **more):
    """A rule in force, written before the app has read anything."""
    with transaction(h.app.state.engine, write=True) as db:
        policy = m.Policy(**{'department_id': h.seed['department_id'], 'kind': 'catalogue', 'name': name, 'owner': 'Test', 'source': 'Test',
                             'status': 'active', 'active': True, 'starts_on': date(2026, 1, 1), 'created_by': h.seed['identities']['coordinator'],
                             'approved_by': h.seed['identities']['approver'], 'definition': {'scope': {}, 'severity': 'mandatory', 'rule': value}, **more})
        db.add(policy)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        db.flush()
        return policy.id


# When it is said ------

NOBODY_BOUND = {
    'one person has advice': [line(numbers=NONE), line(numbers=ADVICE, who=ONE)],
    'advice in the same place for somebody else': [line(numbers=NONE, who=ONE), line(numbers=ADVICE, who=OTHER)],
}
HEALTHY = {
    'a number for everyone': [line(numbers=NUMBER)],
    'an exception to a number': [line(numbers=NUMBER), line(numbers=NONE, who=ONE)],
    'a number for one person': [line(numbers=NONE), line(numbers=NUMBER, who=ONE)],
    'a number for one person beside advice': [line(numbers=NONE), line(numbers=ADVICE, who=ONE), line(numbers=NUMBER, who=OTHER)],
    'a number still to come': [line(numbers=NONE), line(numbers=ADVICE, who=ONE), line(numbers=NUMBER, who=OTHER, starts_on='2027-01-01')],
    'only advice': [line(numbers=ADVICE)],
    'an exception to advice': [line(numbers=ADVICE), line(numbers=NONE, who=ONE)],
    'advice without a number for one person': [line(numbers=ADVICE), line(numbers={'max': {'value': None, 'level': 'medium'}}, who=ONE)],
    'a level left open': [line(numbers={'max': {'value': None, 'level': None}}), line(numbers=ADVICE, who=ONE)],
}


@pytest.mark.parametrize('case', NOBODY_BOUND)
def test_it_is_said_when_no_number_must_hold(case):
    assert said(row(*NOBODY_BOUND[case]), DAY) == ['advice_only']


@pytest.mark.parametrize('case', HEALTHY)
def test_a_healthy_rule_hears_nothing(case):
    assert said(row(*HEALTHY[case]), DAY) == []


def test_a_rule_that_binds_nobody_hears_nothing():
    lines = NOBODY_BOUND['one person has advice']
    assert said(row(*lines), DAY) and not said(row(*lines, active=False), DAY) and not said(row(*lines, status='proposed'), DAY)
    off = row(*lines)
    off['definition']['rule']['on'] = False
    assert said(off, DAY) == []


def test_no_duties_for_somebody_must_hold_so_the_rule_does_more_than_recommend():
    lines = [line(numbers=NONE, settings=WEEK), line(numbers=ADVICE, settings=WEEK, who=ONE)]
    barred = line(numbers={'apply': {'value': None, 'level': 'mandatory'}}, who=OTHER)
    assert said(row(*lines, ident='workload_limit'), DAY) == ['advice_only']
    assert said(row(*lines, barred, ident='workload_limit'), DAY) == []


def test_each_day_has_one_notice_at_most():
    """The number that must hold ends, then the advice, then the line without a number."""
    record = row(line(numbers=NUMBER, ends_on='2026-11-01'), line(numbers=ADVICE, who=ONE, ends_on='2026-12-01'), line(numbers=NONE, who=OTHER, ends_on='2027-01-01'))
    # Beside everybody's own number the line is an exception; the rule itself is not one that only recommends.
    assert [said(record, day) for day in ('2026-10-31', '2026-11-30', '2026-12-01', '2027-01-01')] == [[], [], ['no_number'], []]
    record = row(line(numbers=NUMBER, who=ONE, ends_on='2026-11-01'), line(numbers=ADVICE, who=ONE, ends_on='2026-12-01'), line(numbers=NONE, ends_on='2027-01-01'))
    days = ('2026-10-31', '2026-11-01', '2026-11-30', '2026-12-01', '2027-01-01')
    assert [said(record, day) for day in days] == [[], ['advice_only'], ['advice_only'], ['no_number'], []]
    # On its own page, where an older rota leads, too.
    assert [said(record, day, ended=True) for day in days] == [[], ['advice_only'], ['advice_only'], ['no_number'], ['no_number']]
    assert said(record, '2026-11-25', '2026-12-06') == ['advice_only']  # a rota is judged from its first day


ENTRIES = [(v, ident) for v, entries in CATALOGUE_REGISTRIES.items() for ident in entries]


@pytest.mark.parametrize('v,ident', ENTRIES)
def test_the_sentence_is_true_for_every_rule_of_the_catalogue(v, ident):
    """Where it is said, nothing the checker reads from the rule must hold; what must hold silences it. Every number, every
    level, on the line itself and on another person's."""
    entry, found = CATALOGUE_REGISTRIES[v][ident], 0
    for none in entry['numbers']:
        for other in entry['numbers']:
            for level in entry['levels']:
                for who in (None, ONE):
                    value = None if other == 'apply' else 3
                    first = {'id': 'a', 'numbers': {none: {'value': None, 'level': 'mandatory'}}}
                    second = {'id': 'b', 'numbers': {other: {'value': value, 'level': level}}, 'who': who}
                    if who is None:
                        if other == none:
                            continue
                        first, second = {**first, 'numbers': {**first['numbers'], **second['numbers']}}, None
                    body = rule(*filter(None, (first, second)), ident=ident, version=v)
                    try:
                        copies = [c for c in active_rules([{**row(), 'kind': 'catalogue', 'definition': {'scope': {}, 'severity': 'mandatory', 'rule': body}}])]
                    except (KeyError, TypeError, ValueError):
                        continue
                    strict = [c for c in copies if effective_severity(c['definition']['rule']['kind'], c['definition']['severity'],
                                                                     advisory_slot=c.get('_advisory_catalogue_slot', False)) == 'mandatory']
                    if only_recommends(body):
                        found += 1
                        assert not strict, (none, other, level, who, [c['definition'] for c in strict])
    if ident in ('weekends_in_a_row', 'duties_per_week', 'workload_limit'):
        assert found


@pytest.mark.parametrize('size,shape', [('micro', 'clinic'), ('s', 'multi-site')])
def test_no_rule_of_a_healthy_department_is_named(size, shape):
    from scripts.golden_department import load_department
    rules = [r['payload'] for r in load_department(size, shape=shape)['commands'] if r['kind'] == 'rule.propose']
    values = [{'kind': 'catalogue', 'id': r['catalogue_id'], **r} for r in rules]
    assert values and not [v['id'] for v in values if only_recommends(v) or number_ceases(v, '2000-01-01')]


# In the app ------

def named(h, path='/api/rules/catalogue?version=2'):
    return [(n['rule_id'], n['effect'], n['message'], n['correction']) for n in h.get('coordinator', path)['rule_notices']]


STORED = {
    'weekends': (RULE, lambda h: [line(numbers=NONE), line(numbers=ADVICE, who=person(h.seed['people'][0]))]),
    'workload_target': ('workload_limit', lambda h: [line(numbers={**NONE, 'target': {'value': 4, 'level': 'medium'}},
                                                              settings={**WEEK, 'block_quota': {'metric': 'duties', 'window_alignment': 'calendar_week'}})]),
    'people_target': ('people_per_session', lambda h: [line(numbers={**number('min', None), 'target': {'value': 3, 'level': 'high'}})]),
}


@pytest.mark.parametrize('case', STORED)
def test_one_stored_before_the_app_reads_it_is_named_on_every_page(h, case):
    ident, lines = STORED[case]
    # A target gets its counting block as the app writes it.
    policy = store(h, rule(*with_blocks(ident, {}, lines(h), '2026-01-01', 2), ident=ident))
    expected = [(policy, 'advice_only', ADVICE_ONLY, ADVICE_ONLY_FIX)]
    assert named(h) == expected
    rota = h.shift(h.workspace())['workspace']
    assert named(h, f"/api/workspaces/{rota['id']}/fix-list") == expected
    assert [n['effect'] for item in h.get('coordinator', '/api/home')['attention'] if item['key'] == 'rule_problems' for n in item['sample']] == ['advice_only']
    submitted = h.lifecycle(h.detail(rota)['workspace'], 'submit', 'coordinator')['workspace']  # never a block
    assert submitted['status'] == 'submitted'


def test_the_change_is_warned_about_and_goes_through(h):
    everyone, one = line(numbers=NUMBER), line(numbers=ADVICE, who=person(h.seed['people'][0]))
    current = approve(h, offer(h, [everyone, one]))
    lines = [{**everyone, 'numbers': NONE}, one]
    found = h.client('coordinator').post(f'/api/rules/catalogue/{RULE}/check', json={'catalogue_version': 2, 'lines': lines, 'on': True}).json()
    assert [w for w in found['warnings'] if w['kind'] in ('advice_only', 'no_number')] == [{'kind': 'advice_only', 'message': ADVICE_ONLY}]
    waiting = offer(h, lines, current)
    page = h.get('approver', '/api/rules/catalogue?version=2')
    check = next(e for e in page['entries'] if e['id'] == RULE)['proposed']['check']
    assert [w['kind'] for w in check['warnings']] == ['advice_only'] and page['rule_notices'] == []
    done = approve(h, waiting)
    assert named(h) == [(done['id'], 'advice_only', ADVICE_ONLY, ADVICE_ONLY_FIX)]
    approve(h, offer(h, [everyone, one], done))
    assert named(h) == []


@pytest.mark.parametrize('case', HEALTHY)
def test_a_healthy_stored_rule_is_named_nowhere(h, case):
    store(h, rule(*HEALTHY[case]))
    assert named(h) == []
    found = h.client('coordinator').post(f'/api/rules/catalogue/{RULE}/check', json={'catalogue_version': 2, 'lines': HEALTHY[case], 'on': True}).json()
    assert 'advice_only' not in [w['kind'] for w in found['warnings']]


# Before the day ------

SOON, SOON_WORDS = '2027-01-01', '1 Jan 2027'
CEASES = f'From {SOON_WORDS} this rule has no mandatory number, so it only recommends.'
NOTHING = f'From {SOON_WORDS} this rule has no number, so it limits nothing.'
LATER = {  # {case: (the lines, what the check says until that day, what the pages say of the stored rule until then)}
    'it begins later and only recommends': ([line(numbers=NONE, starts_on=SOON), line(numbers=ADVICE, who=ONE, starts_on=SOON)], ADVICE_ONLY, ['advice_only']),
    'it begins later without a number': ([line(numbers=NONE, starts_on=SOON)], NO_NUMBER, ['no_number']),
    'its number ends and advice is left': ([line(numbers=NUMBER, ends_on=SOON), line(numbers=NONE, starts_on=SOON), line(numbers=ADVICE, who=ONE, starts_on=SOON)], CEASES, []),
    'its number ends before its advice': ([line(numbers=NUMBER, who=ONE, ends_on=SOON), line(numbers=ADVICE, who=OTHER, ends_on='2027-02-01'), line(numbers=NONE)], CEASES, []),
    'its number ends and nothing is left': ([line(numbers=NUMBER, ends_on=SOON), line(numbers=NONE, who=ONE)], NOTHING, []),
}
KEEPS = {
    'it ends with its number': [line(numbers=NUMBER, ends_on=SOON)],
    'its exception ends with it': [line(numbers=NUMBER, ends_on=SOON), line(numbers=NONE, who=ONE, ends_on=SOON)],
    'another number takes over': [line(numbers=NUMBER, ends_on=SOON), line(numbers=NONE, who=ONE), line(numbers=NUMBER, starts_on=SOON)],
    'a number comes back after a gap': [line(numbers=NUMBER, ends_on=SOON), line(numbers=NONE, who=ONE), line(numbers=NUMBER, starts_on='2027-02-01')],
}


def told(value, day, ends_on=None):
    """What the check says to the editor and to the approver: the same."""
    editor, approver = ([w['message'] for w in check_warnings(None, None, value, date.fromisoformat(day), [], stored=stored, ends_on=ends_on)] for stored in (False, True))
    assert editor == approver
    return editor


@pytest.mark.parametrize('case', LATER)
def test_the_check_says_before_the_day_what_is_true_of_the_rule(case):
    """Of a rule that begins later it is true already. One that has a mandatory number until then is told the day."""
    lines, expected, pages = LATER[case]
    record, on_the_day = row(*lines), 'advice_only' if expected in (ADVICE_ONLY, CEASES) else 'no_number'
    for day in (DAY, '2026-12-31'):
        assert told(rule(*lines), day) == [expected]
        assert said(record, day) == pages  # nothing false of a number that still holds
    assert told(rule(*lines), SOON) == [ADVICE_ONLY if on_the_day == 'advice_only' else NO_NUMBER]
    assert said(record, SOON) == [on_the_day]


@pytest.mark.parametrize('case', KEEPS)
def test_a_rule_that_ends_or_keeps_a_number_hears_no_day(case):
    assert [told(rule(*KEEPS[case]), day) for day in (DAY, '2026-12-31')] == [[], []]


def test_no_day_is_said_after_the_rule_itself_has_ended():
    lines = LATER['its number ends and nothing is left'][0]
    assert told(rule(*lines), DAY, SOON) == [] and told(rule(*lines), DAY, '2027-01-02') == [NOTHING]


def test_the_end_that_the_app_writes_is_announced_by_its_own_notice():
    """A limit counted over one block, and an exception with a year of its own, added a month later."""
    block = {'block_quota': {'metric': 'duties', 'window_alignment': 'rolling'}}
    limit = with_blocks('workload_limit', {}, [line(numbers=NUMBER, settings=block)], '2026-01-10', 2)
    exception = with_blocks('workload_limit', {}, [line(numbers=NONE, settings=block, who=ONE)], '2026-02-10', 2)
    value = rule(*limit, *exception, ident='workload_limit')
    assert limit[0]['ends_on'] == '2027-01-10' and told(value, DAY) == []
    limit[0]['ends_on'] = SOON  # chosen by a person
    assert told(value, DAY) == [NOTHING]


@pytest.mark.parametrize('case', ['its number ends and advice is left', 'its number ends and nothing is left'])
def test_the_editor_and_the_approver_read_the_day_and_the_rule_is_accepted(h, case):
    lines, expected, _ = LATER[case]
    lines = [{**x, 'who': person(h.seed['people'][0])} if x.get('who') else x for x in lines]
    found = h.client('coordinator').post(f'/api/rules/catalogue/{RULE}/check', json={'catalogue_version': 2, 'lines': lines, 'on': True}).json()
    assert [w for w in found['warnings'] if 'ceases' in w['kind']] == [{'kind': 'number_ceases', 'message': expected}]
    waiting = offer(h, lines)
    entries = h.get('approver', '/api/rules/catalogue?version=2')['entries']
    assert [w['message'] for w in next(e for e in entries if e['id'] == RULE)['proposed']['check']['warnings'] if w['kind'] == 'number_ceases'] == [expected]
    approve(h, waiting)
    assert named(h) == []


# The rarer cases of the same issue ------

def test_a_rule_whose_lines_are_all_over_has_not_lost_its_number():
    """The line with the number ended a day before the one without."""
    ended = rule(line(numbers=NUMBER, ends_on='2026-10-01'), line(numbers=NONE, who=ONE, ends_on='2026-10-02'))
    assert [lacks_number(ended, day) for day in ('2026-09-30', '2026-10-01', '2026-10-02', DAY)] == [False, True, False, False]
    assert lacks_number(rule(line(numbers=NONE, ends_on='2026-10-02')), DAY)  # one that never had a number still has none


def test_a_change_of_a_rule_that_is_over_is_not_refused(h):
    over = [line(numbers=NUMBER, starts_on='2026-08-01', ends_on='2026-10-01'),
            line(numbers=NONE, who=person(h.seed['people'][0]), starts_on='2026-08-01', ends_on='2026-10-02')]
    current = {'id': store(h, rule(*over)), 'revision': 1}
    offer(h, [{**over[0], 'note': 'History'}, over[1]], current)


def test_ending_the_number_first_and_the_exception_later_is_still_refused(h):
    """It would leave days on which nobody has a number."""
    everyone, one = line(numbers=NUMBER), line(numbers=NONE, who=person(h.seed['people'][0]))
    current = approve(h, offer(h, [everyone, one]))
    today, later = DAY, str(date.fromisoformat(DAY) + timedelta(days=30))
    refused(offer(h, [{**everyone, 'ends_on': today}, {**one, 'ends_on': later}], current, status=422))
    refused(offer(h, [{**everyone, 'ends_on': today}, {**one, 'ends_on': today}], current, status=422))


@pytest.mark.parametrize('lines', ['no_limit', 'none_left'])
def test_a_declined_combined_rule_without_a_number_does_not_come_back_to_wait(h, before, rota_only, lines):  # noqa: F811
    """The family has no rule of the catalogue yet, so only the older rules say what would be taken away."""
    h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'})
    waiting = before(combined, h, [line(numbers=NONE)] if lines == 'no_limit' else [])
    declined = h.command('approver', 'policy.decline', {'reason': 'No number'}, waiting['id'], waiting['revision'])['record']
    refused(h.command('approver', 'policy.restore_proposal', {'reason': 'Undo'}, declined['id'], declined['revision'], status=422)['error'])


def test_a_declined_combined_rule_with_a_number_still_comes_back(h, rota_only):  # noqa: F811
    h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'})
    waiting = combined(h)
    declined = h.command('approver', 'policy.decline', {'reason': 'Later'}, waiting['id'], waiting['revision'])['record']
    back = h.command('approver', 'policy.restore_proposal', {'reason': 'Undo'}, declined['id'], declined['revision'])['record']
    assert back['status'] == 'proposed' and back['definition']['rule']['id'] == CAP
