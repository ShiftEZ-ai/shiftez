"""A mandatory limit that the app ends after a year is named before and after its end, until somebody renews it or lets it end."""
from datetime import date, datetime, timedelta
import json
import subprocess
import uuid

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.rule_catalogue import with_blocks
from packages.domain.rule_lines import attention, limits_running_out, line_validity
from .test_block_limit_dates import WEEK, checked, dates, in_force, limit, today  # noqa: F401
from .test_rule_catalogue_api import approve, propose

START, END = '2026-01-10', '2027-01-10'


def stored(*lines, **row):
    rule = {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'on': row.pop('on', True), 'settings': {},
            'lines': with_blocks('workload_limit', {}, list(lines), START, 2)}
    return {'id': str(uuid.uuid4()), 'kind': 'catalogue', 'status': 'active', 'active': True, 'starts_on': START, 'ends_on': None,
            'definition': {'scope': {}, 'severity': 'mandatory', 'rule': rule, 'workspace_id': row.pop('workspace_id', None)}, **row}


def named(row, day):
    return limits_running_out(row, day, date.fromisoformat(day) + timedelta(days=32))


PERSON = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [str(uuid.uuid4())]}]}
SILENT = {
    'advice': [limit(starts_on=START) | {'numbers': {'max': {'value': 3, 'level': 'high'}}}], 'every week': [limit(**WEEK)],
    'every 14 days': [limit(period={'kind': 'fixed', 'days': 14})], 'an end somebody chose': [limit(starts_on=START, ends_on='2026-12-31')],
    'counting dates somebody chose': [limit(period={'kind': 'block', 'starts_on': START, 'ends_on': END})],
    'renewed': [limit(), limit(starts_on=END)], 'renewed with another number': [limit(), limit(12, starts_on=END)],
    'for good, from before its end': [limit(), limit(starts_on='2026-12-01', ends_on='2027-06-01')],
}


def test_only_a_mandatory_limit_the_app_ends_is_named_and_only_while_nothing_continues_it():
    assert [named(stored(limit()), day) for day in (START, '2026-12-09', '2026-12-10', '2027-01-09', END, '2029-01-01')] == [[], [], [0], [0], [0], [0]]
    assert {name: [named(stored(*lines), day) for day in ('2027-01-05', '2027-02-01')] for name, lines in SILENT.items()} == dict.fromkeys(SILENT, [[], []])
    for row in (stored(limit(), on=False), stored(limit(), ends_on='2026-12-31'), stored(limit(), workspace_id=str(uuid.uuid4()))):
        assert named(row, '2027-01-05') == []
    # For other people, or only from a later day: the limit is not continued, or not yet.
    assert named(stored(limit(), limit(starts_on=END, who=PERSON)), '2027-02-01') == [0]
    later = stored(limit(), limit(starts_on='2027-03-01'))
    assert [named(later, day) for day in ('2027-02-01', '2027-03-01')] == [[0], []]


def test_a_damaged_rule_is_not_judged_and_stops_no_page(h, today):  # noqa: F811
    today('2027-01-05')
    good, damaged = stored(limit()), []
    for change in ({'ends_on': 'not-a-date'}, {'numbers': {'max': 3}}, {'numbers': None}, {'settings': []}, {'starts_on': 5}):
        damaged.append({**good, 'definition': {**good['definition'], 'rule': {**good['definition']['rule'], 'lines': [{**good['definition']['rule']['lines'][0], **change}]}}})
    damaged += [{**good, 'definition': body} for body in (None, [], {}, {'rule': None}, {'rule': {'kind': 'catalogue', 'id': 'workload_limit', 'lines': [None]}})]
    assert [named(row, '2027-01-05') for row in damaged] == [[]] * len(damaged)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Policy(id=str(uuid.uuid4()), department_id=h.seed['department_id'], name='Damaged', kind='catalogue', status='active', active=True, owner='Synthetic',
                        source='Synthetic', created_by=h.seed['identities']['coordinator'], starts_on=date(2026, 1, 10), definition=damaged[-1]['definition']))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert [h.client('coordinator').get(url).status_code for url in ('/api/home', '/api/workspaces')] == [200, 200]


@pytest.mark.parametrize('start', ['2026-01-10', '2027-02-28', '2027-03-01', '2028-02-28', '2028-02-29', '2028-03-01'])
def test_renewed_it_is_the_same_limit_and_no_day_counts_twice_or_never(start):
    row = stored(limit(starts_on=start, weekdays=[0, 2], note='Synthetic note'))
    [line] = row['definition']['rule']['lines']
    end = date.fromisoformat(line['ends_on'])
    for day in (end - timedelta(days=3), end + timedelta(days=9), end + timedelta(days=364), end + timedelta(days=365)):
        [issue] = [one for one in attention([row], {}, day) if one['kind'] == 'ending']
        [renew, keep] = issue['fixes']
        assert (renew['kind'], renew['recommended'], keep['kind'], keep['recommended']) == ('renew', False, 'acknowledge', False)
        [op] = renew['ops']
        again = {**line, 'id': str(uuid.uuid4()), **op['renew']}
        gap = (day - end).days if (day - end).days >= 365 else 0
        assert again['starts_on'] == str(end + timedelta(days=gap)), 'from the day the old one ends; from today when that year would be over as well'
        assert with_blocks('workload_limit', {}, [{**again, 'ends_on': None}], START, 2)[0]['ends_on'] == again['ends_on']
        first, last = date.fromisoformat(start), date.fromisoformat(again['ends_on'])
        held = [sum(line_validity(row, one, first + timedelta(days=n))['effective'] == 'active' for one in (line, again)) for n in range((last - first).days)]
        assert (held.count(1), held.count(0), max(held)) == (730, gap, 1)
        renewed = {**row, 'definition': {**row['definition'], 'rule': {**row['definition']['rule'], 'lines': [line, again]}}}
        # The old line is settled; renewed a day before its own end, the new one is the next to be named.
        late = [1] if (day - end).days == 364 else []
        assert named(renewed, str(day)) == late == [n for one in attention([renewed], {}, day) if one['kind'] == 'ending' for n in one['lines']]


def test_another_end_keeps_its_words():
    """A line that repeats can be extended and advice may end; only a block cannot grow, so it goes on in a new line."""
    def fixes(line):
        [issue] = [one for one in attention([stored(line)], {}, date(2026, 12, 20)) if one['kind'] == 'ending']
        return [(fix['kind'], fix['recommended']) for fix in issue['fixes']]
    assert fixes(limit(ends_on='2026-12-31', starts_on=START, **{**WEEK})) == [('acknowledge', True), ('extend', False)]
    assert fixes(limit(ends_on='2026-12-31', starts_on=START)) == [('acknowledge', True), ('renew', False)]


def places(h, rotas):
    """What each place says of it: {place: [effect]}."""
    def effects(found):
        return sorted(one['effect'] for one in found or [])
    home = [one for item in h.get('coordinator', '/api/home')['attention'] if item['key'] == 'rule_problems' for one in item['sample']]
    listed = {row['id']: row.get('rule_notices') for row in h.get('coordinator', '/api/workspaces')['workspaces']}
    page = h.get('coordinator', '/api/rules/catalogue?version=2&include_hidden=true')
    return {'home': effects(home), 'rules': effects(page['rule_notices']), 'attention': [one['facts']['days'] for one in page['attention'] if one['kind'] == 'ending' and not one['acknowledged']],
            **{name: effects(h.get('coordinator', f'/api/workspaces/{ident}/fix-list').get('rule_notices')) for name, ident in rotas.items()},
            **{name + ' listed': effects(listed[ident]) for name, ident in rotas.items()}}


def said(effect, days, before=(), after=None):
    after = [effect] if after is None else after
    return {'home': [effect] if effect else [], 'rules': [effect] if effect else [], 'attention': [] if days is None else [days],
            'before': list(before), 'before listed': list(before), 'after': after, 'after listed': after}


@pytest.fixture
def wrong_year(h, today):  # noqa: F811
    """Both rows an earlier release saved for a limit added to a rule of 10 Jan 2026, whenever it was written: its year is the rule's."""
    rule = in_force(h)
    new = limit()
    rule = approve(h, propose(h, 'workload_limit', [*rule['definition']['rule']['lines'], new], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record'])
    assert dates(rule, new['id']) == (START, END)
    rotas = {'before': h.workspace(name='Before', start='2026-12-20', end='2027-01-10')['id'], 'after': h.workspace(name='After', start='2027-01-08', end='2027-01-24')['id']}
    return rule, new['id'], rotas


@pytest.mark.parametrize('day, effect, days', [('2026-11-20', 'runs_out', 50), ('2026-12-10', 'runs_out', 30), ('2027-01-10', 'ran_out', -1), ('2027-03-01', 'ran_out', -51)])
def test_every_place_names_it_and_a_rota_before_its_end_does_not(h, today, wrong_year, day, effect, days):  # noqa: F811
    rule, line, rotas = wrong_year
    today(day)
    # A rota that begins two days before the end is told on whatever day it is planned, and then Needs attention lists the limit as well.
    assert places(h, rotas) == said(effect if days <= 30 else None, days, after=[effect])
    [notice] = h.get('coordinator', f'/api/workspaces/{rotas["after"]}/fix-list')['rule_notices']
    assert (notice['rule_id'], notice['line'], notice['line_id'], notice['starts_on'], notice['ends_on'], notice['mandatory']) == (rule['id'], 1, line, START, END, True)


def test_it_is_named_until_it_is_let_go_renewed_or_retired(h, today, wrong_year):  # noqa: F811
    rule, line, rotas = wrong_year
    today('2027-03-01')
    issue = next(one for one in h.get('coordinator', '/api/rules/catalogue?version=2')['attention'] if one['kind'] == 'ending')
    settled = said(None, None, after=[])
    for kind, expected in (('rule.acknowledge', settled), ('rule.unacknowledge', said('ran_out', -51))):
        h.command('coordinator', kind, {'fingerprints': [issue['fingerprint']], 'note': 'Synthetic note'})
        assert places(h, rotas) == expected
    [op] = issue['fixes'][0]['ops']
    lines = rule['definition']['rule']['lines']
    again = {**lines[1], 'id': str(uuid.uuid4()), **op['renew']}
    renewed = propose(h, 'workload_limit', [*lines, again], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record']
    assert dates(renewed, again['id']) == (END, '2028-01-10') and places(h, rotas)['home'] == ['ran_out'], 'until somebody approves it'
    approve(h, renewed)
    assert places(h, rotas) == settled, 'also the rota with the days after its end'


def test_a_year_after_its_end_it_is_renewed_from_today_and_that_settles_a_rota_begun_before(h, today, wrong_year):  # noqa: F811
    rule, _, _ = wrong_year
    today('2028-03-01')
    rotas = {'before': h.workspace(name='Later', start='2027-01-01', end='2027-01-10')['id'], 'after': h.workspace(name='Now', start='2028-02-20', end='2028-03-20')['id']}
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    [op] = next(one for one in page['attention'] if one['kind'] == 'ending')['fixes'][0]['ops']
    assert op['renew'] == {'starts_on': '2028-03-01', 'ends_on': '2029-03-01'} and places(h, rotas)['after'] == ['ran_out']
    lines = rule['definition']['rule']['lines']
    approve(h, propose(h, 'workload_limit', [*lines, {**lines[1], 'id': str(uuid.uuid4()), **op['renew']}], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record'])
    assert places(h, rotas) == said(None, None, after=[])


def test_every_notice_leads_to_a_listed_limit(h, today, wrong_year):  # noqa: F811
    """A private draft is no rota the department plans, so far ahead nothing is listed for it; a published rota keeps its rules."""
    _, _, rotas = wrong_year
    today('2026-11-20')
    with transaction(h.app.state.engine, write=True) as db:
        for ident in rotas.values():
            db.get(m.Workspace, ident).archived_at = m.now()
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    mine = h.command('coordinator', 'workspace.create', {'name': 'Mine', 'starts_on': '2027-01-08', 'ends_on': '2027-01-24', 'visibility': 'private', 'purpose': 'sandbox'})['workspace']['id']

    def notices():
        page = h.get('coordinator', '/api/rules/catalogue?version=2')
        return ([one['effect'] for one in h.get('coordinator', f'/api/workspaces/{mine}/fix-list')['rule_notices']], [one['kind'] for one in page['attention'] if one['kind'] == 'ending'])
    assert notices() == ([], [])
    today('2026-12-10')
    assert notices() == (['runs_out'], ['ending'])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, rotas['after'])
        row.status, row.archived_at = 'published', None
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    published = next(row for row in h.get('coordinator', '/api/workspaces')['workspaces'] if row['id'] == rotas['after'])
    assert not published.get('rule_notices')


@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
def test_changes_of_a_published_rota_are_told_before_they_are_sent(h, today, wrong_year):  # noqa: F811
    """They are made on a working copy, which no list offers as a rota; what runs out on its days is said all the same."""
    _, _, rotas = wrong_year
    today('2026-11-20')
    with transaction(h.app.state.engine, write=True) as db:
        for ident in rotas.values():
            db.get(m.Workspace, ident).archived_at = m.now()
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    rota = h.workspace(name='Issued', start='2027-01-08', end='2027-01-24')
    pub = h.publish(h.shift(rota, start='2027-01-12T08:00:00+02:00', end='2027-01-12T12:00:00+02:00')['workspace'])['publication_id']

    def told():
        found = places(h, {})
        return found['attention'], found['home']
    assert told() == ([], [])
    copy = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Look at a replacement'}, pub)['workspace']['id']
    assert told() == ([50], [])  # Home begins 32 days ahead, for a draft too (test_every_place_names_it ...)
    assert [one['effect'] for one in h.get('coordinator', f'/api/workspaces/{copy}/fix-list')['rule_notices']] == ['runs_out']
    today('2026-12-10')
    assert told() == ([30], ['runs_out'])


def test_the_fix_list_kept_by_a_browser_is_read_again_on_the_day_it_runs_out(h, monkeypatch, today, wrong_year):  # noqa: F811
    _, _, rotas = wrong_year
    url, said_at = f'/api/workspaces/{rotas["after"]}/fix-list', {}
    today('2027-01-09')
    for moment in ('2027-01-09T21:55:00+00:00', '2027-01-09T21:58:00+00:00', '2027-01-09T22:05:00+00:00'):  # midnight in Etc/GMT-2 is 22:00 UTC
        monkeypatch.setattr(m, 'clock_now', lambda moment=moment: datetime.fromisoformat(moment))
        reply = h.client('coordinator').get(url, headers=said_at and {'if-none-match': said_at['etag']})
        assert reply.status_code in (200, 304), reply.text
        if reply.status_code == 200:
            said_at = {'etag': reply.headers['etag'], 'effect': [one['effect'] for one in reply.json()['rule_notices']]}
        assert (reply.status_code, said_at['effect']) == {'2027-01-09T21:55:00+00:00': (200, ['runs_out']), '2027-01-09T21:58:00+00:00': (304, ['runs_out']),
                                                          '2027-01-09T22:05:00+00:00': (200, ['ran_out'])}[moment]


def test_two_limits_of_one_rule_are_two(h, today, client_modules):  # noqa: F811
    rule = in_force(h)
    who = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]}
    approve(h, propose(h, 'workload_limit', [*rule['definition']['rule']['lines'], limit(), limit(9, who=who, starts_on='2026-01-20')], 200, rule['revision'],
                       policy_id=rule['id'], catalogue_version=2)['record'])

    def words(day):
        today(day)
        [item] = [one for one in h.get('coordinator', '/api/home')['attention'] if one['key'] == 'rule_problems']
        script = (f"const n=await import({json.dumps((client_modules / 'rule_notices.js').as_uri())});const l=JSON.parse(process.argv[1]);"
                  "console.log(JSON.stringify([n.ruleProblemWords(l),n.ruleProblemWords([...l,{...l[0],line_id:null,effect:'never',mandatory:true}])]));")
        run = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(item['sample'])], capture_output=True, text=True, check=True, timeout=60)
        return item['count'], *json.loads(run.stdout)
    assert words('2027-01-15') == (2, '1 mandatory limit has run out · 1 mandatory limit runs out', '1 rule protects no one · 1 mandatory limit has run out · 1 mandatory limit runs out')
    assert words('2027-02-01') == (2, '2 mandatory limits have run out', '1 rule protects no one · 2 mandatory limits have run out')


def test_a_limit_of_the_first_catalogue_with_a_block_start_of_its_own_is_renewed(h, today, client_modules):  # noqa: F811
    from .test_rule_lines import line
    counted = line(numbers={'max': {'value': 9, 'level': 'mandatory'}}, settings={'block_quota': {'metric': 'session_units'}}, starts_on=START)
    rule = approve(h, propose(h, 'other_counts_per_period', [counted])['record'])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        [one] = row.definition['rule']['lines']
        one = {**one, 'settings': {'block_quota': {**one['settings']['block_quota'], 'starts_on': '2026-01-11'}}}
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': [one]}}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    today('2027-01-15')

    def ending():
        return [issue for issue in h.get('coordinator', '/api/rules/catalogue?version=1')['attention'] if issue['kind'] == 'ending']
    [op] = ending()[0]['fixes'][0]['ops']
    script = (f"const c=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
              "console.log(JSON.stringify(c.renewedLine(...JSON.parse(process.argv[1]))));")
    again = json.loads(subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([one, op['renew']])], capture_output=True, text=True, check=True, timeout=60).stdout)
    renewed = approve(h, propose(h, 'other_counts_per_period', [one, again], 200, rule['revision'], policy_id=rule['id'])['record'])
    assert dates(renewed, again['id']) == (END, '2028-01-10') and ending() == []


def test_let_go_before_its_end_it_stays_settled_after_it(h, today, wrong_year):  # noqa: F811
    _, _, rotas = wrong_year
    today('2026-12-20')
    issue = next(one for one in h.get('coordinator', '/api/rules/catalogue?version=2')['attention'] if one['kind'] == 'ending')
    h.command('coordinator', 'rule.acknowledge', {'fingerprints': [issue['fingerprint']], 'note': ''})
    for day in ('2026-12-20', '2027-03-01'):
        today(day)
        assert places(h, rotas) == said(None, None, after=[])


def test_the_approver_is_told_which_line_the_app_ends(h, today):  # noqa: F811
    rule = in_force(h)
    new, chosen = limit(), limit(starts_on=START, ends_on='2026-08-01', who={'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]})
    propose(h, 'workload_limit', [*rule['definition']['rule']['lines'], new, chosen], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)
    entry = next(one for one in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if one['id'] == 'workload_limit')
    assert entry['proposed']['check']['block_years'] == [new['id']]


def test_a_rota_can_still_be_submitted(h, today, wrong_year):  # noqa: F811
    _, _, rotas = wrong_year
    today('2027-01-12')
    ident = rotas['after']
    for day in ('12', '14'):
        h.shift(h.detail(ident)['workspace'], start=f'2027-01-{day}T08:00:00+01:00', end=f'2027-01-{day}T12:00:00+01:00')
    h.command('coordinator', 'workspace.validate', {'reason': 'Synthetic check'}, ident, h.detail(ident)['workspace']['revision'])
    workspace = h.detail(ident)['workspace']
    assert not [one for one in workspace['validation']['findings'] if one['severity'] == 'error']
    h.command('coordinator', 'workspace.submit', {'reason': 'Synthetic reason'}, ident, workspace['revision'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, ident).status == 'submitted'


def test_a_new_mandatory_limit_with_an_end_that_has_passed_says_so_before_it_is_proposed(h, today):  # noqa: F811
    """Somebody may type such an end, as history: it is said, not refused. A line in force that has ended is no news."""
    rule = in_force(h)
    today('2026-11-20')
    over = {'starts_on': '2026-02-01', 'ends_on': '2026-07-01'}
    new, advice = limit(**over), limit(**over, who=PERSON) | {'numbers': {'max': {'value': 3, 'level': 'high'}}}
    advice['who'] = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]}
    lines = [*rule['definition']['rule']['lines'], new, advice]

    def ended(lines):
        return [(one['line_id'], one['message']) for one in checked(h, lines)['warnings'] if one['kind'] == 'already_ended']
    assert ended(lines) == [(new['id'], 'Already ended on 30 Jun 2026')]
    proposed = propose(h, 'workload_limit', lines, 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record']
    entry = next(one for one in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if one['id'] == 'workload_limit')
    assert [one['line_id'] for one in entry['proposed']['check']['warnings'] if one['kind'] == 'already_ended'] == [new['id']]
    live = approve(h, proposed)
    assert ended(live['definition']['rule']['lines']) == []
    # Its strength left blank, with no broader line to take one from, it is mandatory.
    narrower = {**limit(**over, who=PERSON), 'numbers': {'max': {'value': 3, 'level': None}}, 'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][1]]}]}}
    assert ended([narrower]) == ended([limit(), narrower]) == [(narrower['id'], 'Already ended on 30 Jun 2026')]
