"""New weekend rules and preferences start from the department's weekend, and the limits a screen states are the contract's."""
from itertools import combinations
import json
from pathlib import Path
import re
import subprocess

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.weekends import weekend_shape
from tests.test_bulk_wish_dev_merge import apply_checked, preview
from tests.test_client_shared_form_controls import HARNESS
from tests.test_fairness_archived_reports import PERIOD, session
from tests.test_staff_wishes import department_settings, wish

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
DEFAULT = {'weekend_start': s.WEEKEND_START_DEFAULT, 'weekend_days': s.WEEKEND_DAYS_DEFAULT}


def run_node(client_modules, body, payload=None):
    script = (HARNESS + f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
              f"const rc=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
              f"const g=await import({json.dumps((client_modules / 'generated_tables.js').as_uri())});"
              f"const p=JSON.parse(process.argv[1]);console.log(JSON.stringify({body}));process.exit(0);")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(('days', 'minimum', 'expected'), [
    ([5, 6], 1, (5, 2)), ([4, 5], 1, (4, 2)), ([0, 6], 1, (6, 2)), ([4, 5, 6], 1, (4, 3)),
    ([4], 1, (4, 1)), ([4], 2, (4, 2)),
    ([], 1, tuple(DEFAULT.values())), (None, 1, tuple(DEFAULT.values())), ([2, 5], 1, tuple(DEFAULT.values())),
    ([0, 1, 2, 3], 1, tuple(DEFAULT.values())),
])
def test_a_departments_weekend_days_become_one_rule_shape(days, minimum, expected):
    assert tuple(weekend_shape(days, minimum).values()) == expected


def test_the_client_reads_every_weekend_as_the_server_does(client_modules):
    cases = [[list(days), minimum] for size in range(7) for days in combinations(range(7), size) for minimum in (1, 2)]
    got = run_node(client_modules, 'p.map(([days,minimum])=>d.departmentWeekend(minimum,days))', cases)
    assert got == [weekend_shape(days, minimum) for days, minimum in cases]


def test_a_new_catalogue_rule_starts_from_the_department_weekend_and_a_saved_one_stays(client_modules):
    entry = {'line_settings': {'max_consecutive_weekends': ['weekend_start', 'weekend_days', 'overtime_only']}, 'default_settings': {}}
    saved = {**entry, 'rule': {'definition': {'rule': {'settings': {}}}}}
    waiting = {**entry, 'proposed': {'id': 'first', 'definition': {'rule': {'settings': {}}}}}
    other = {'line_settings': {'max_hours': ['window']}, 'default_settings': {'max_hours': {'window': 'week'}}}
    got = run_node(client_modules, '(()=>{const read=()=>p.map(e=>rc.settingsOf(e)),usual=read();d.setWeekend([5,6]);return [usual,read()];})()',
                   [entry, saved, waiting, other])
    assert got[0] == [{}, {}, {}, other['default_settings']]
    assert got[1] == [{'max_consecutive_weekends': {'weekend_start': 5, 'weekend_days': 2}}, {}, {}, other['default_settings']]


COUNTS = r"""(()=>{d.setWeekend(p.days);const entry=g.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
  return p.lines.map(({line,rule,then})=>{const read=[],root=rc.countFields(entry,line,true,read,undefined,null,undefined,rule||{}),
    measure=root.querySelectorAll('select')[0],seen=[];
    for(const m of then){measure.value=m;for(const r of read)r();seen.push(line.settings||{});}return seen;});})()"""


def test_a_workload_line_that_starts_counting_weekends_takes_the_departments(client_modules):
    line = {'id': 'l1', 'numbers': {'max': {'value': 2}}, 'measure': 'duties', 'period': {'kind': 'calendar_month'}}
    counting = {**line, 'measure': 'weekends'}
    named = {'block_quota': {'weekend_start': 6, 'weekend_days': 1}}
    lines = [{'line': line, 'then': ['duties', 'weekends', 'weekends', 'duties']},
             {'line': {**line, 'settings': {'block_quota': {'overtime': 'exclude'}}}, 'then': ['weekends', 'duties']},
             {'line': {**line, 'settings': named}, 'then': ['weekends', 'duties']},
             {'line': line, 'rule': named, 'then': ['weekends']},
             {'line': counting, 'then': ['weekends', 'duties', 'weekends']}]
    own, kept = {'weekend_start': 5, 'weekend_days': 2}, {'overtime': 'exclude'}
    assert run_node(client_modules, COUNTS, {'days': [5, 6], 'lines': lines}) == [
        [{}, {'block_quota': own}, {'block_quota': own}, {}],
        [{'block_quota': {**kept, **own}}, {'block_quota': kept}],
        [named, named], [{}], [{}, {}, {}]]
    assert run_node(client_modules, COUNTS, {'days': [4, 5], 'lines': lines[:1]}) == [[{}, {}, {}, {}]]  # the contract's own


SETTINGS = r"""(await (async()=>{d.setWeekend([5,6]);
  globalThis.fetch=async()=>Response.json({definition_schema:p.schema});
  const entry=g.RULE_CATALOGUE_V2.find(e=>e.id==='fair_share'),out=[];
  const ctx={permits:()=>true,me:{organisation:{week_start:0}},catalogues:{people:[],services:[],assignment_types:[],categories:[],locations:[],tags:[],capabilities:[]}};
  for(const {current,line,rule,metric} of p.opened){
    const anchor=d.button('Settings',()=>{});document.body.append(anchor);let kept=null;
    await rc.settingsPopover(ctx,entry,anchor,current,true,v=>{kept=v;},0,undefined,undefined,!!line,rule||{});
    const pop=document.body.querySelectorAll('.rc-settings').at(-1),select=pop.querySelectorAll('select').find(x=>x.querySelectorAll('option').some(o=>o.value==='pair_exposure'));
    if(metric){if(line)select.closest('.rc-line-setting').querySelectorAll('[role=radio]').at(-1).click();
      select.value=metric;select.dispatchEvent(new Event('change',{bubbles:true}));await new Promise(r=>setTimeout(r,20));}
    pop.querySelectorAll('button').find(x=>x.textContent==='Keep').click();await new Promise(r=>setTimeout(r,20));
    const {weekend_start,weekend_days}=kept.balance_goal||{};out.push([weekend_start??null,weekend_days??null]);}
  return out;})())"""


def test_a_fair_share_that_starts_counting_weekends_takes_the_departments(client_modules):
    duties, weekends = {'balance_goal': {'metric': 'duties'}}, {'balance_goal': {'metric': 'weekends'}}
    named = {'balance_goal': {'metric': 'duties', 'weekend_start': 6, 'weekend_days': 1}}
    opened = [{'current': duties, 'metric': 'weekends'}, {'current': duties}, {'current': named, 'metric': 'weekends'},
              {'current': weekends}, {'current': {}, 'line': True, 'rule': duties, 'metric': 'weekends'},
              {'current': {}, 'line': True, 'rule': weekends}, {'current': {}, 'line': True, 'rule': named, 'metric': 'weekends'}]
    got = run_node(client_modules, SETTINGS, {'schema': s.PolicyDefinition.model_json_schema(), 'opened': opened})
    # A rule saved without a weekend keeps the contract's, which is what it already means.
    assert got == [[5, 2], [None, None], [6, 1], [s.WEEKEND_START_DEFAULT, None], [5, 2], [None, None], [None, None]]


@pytest.mark.parametrize(('given', 'expected'), [({}, (5, 2)), ({'weekend_start': 6, 'weekend_days': 3}, (6, 3))])
def test_a_weekend_preference_without_a_weekend_means_the_departments(h, given, expected):
    saturday_sunday(h)
    made = wish(h, '2026-10-01', 'whole_weekends', last='2026-10-31', **given)['wish']
    assert weekend_of(made) == expected


def saturday_sunday(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).weekend_days = [5, 6]


def weekend_of(row):
    return row['weekend_start'], row['weekend_days']


def update(h, row, **changed):
    fields = {key: row[key] for key in ('person_id', 'first_day', 'last_day', 'kind', 'points')} | changed
    return h.command('staff', 'wish.update', fields, row['id'], row['revision'])


def test_an_update_that_names_no_weekend_keeps_the_preferences_own(h):
    saved = wish(h, '2026-10-01', 'whole_weekends', last='2026-10-31')['wish']
    saturday_sunday(h)
    changed = update(h, saved, points=2)
    assert (changed['wish']['points'], weekend_of(changed['wish'])) == (2, (4, 2))
    # Undo of a row from before weekends were stored sends null, and null stays.
    undone = update(h, changed['wish'], weekend_start=None, weekend_days=None)['wish']
    assert weekend_of(undone) == (None, None)
    assert weekend_of(update(h, undone, points=1)['wish']) == (None, None)


def test_a_preference_changed_to_a_weekend_kind_takes_the_departments_weekend(h):
    saturday_sunday(h)
    saved = wish(h, '2026-10-01')['wish']
    assert weekend_of(saved) == (None, None)
    changed = update(h, saved, kind='whole_weekends')['wish']
    assert weekend_of(changed) == (5, 2)
    assert weekend_of(update(h, changed, kind='prefer_off')['wish']) == (None, None)


def test_a_whole_weekend_says_its_two_days_where_the_departments_weekend_is_one(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).weekend_days = [6]
    fields = {'person_id': h.seed['people'][0], 'first_day': '2026-10-01', 'last_day': '2026-10-31', 'kind': 'whole_weekends', 'points': 1}
    refused = h.command('staff', 'wish.create', fields, status=422)
    assert refused['error']['code'] == 'WEEKEND_NEEDED'
    named = {'weekend_start': 5, 'weekend_days': 2}
    saved = h.command('staff', 'wish.create', {**fields, **named})['wish']
    assert weekend_of(update(h, saved, points=2)['wish']) == (5, 2)
    runs = wish(h, '2026-11-01', 'max_weekends_in_row', last='2026-11-30', limit=1)['wish']
    assert weekend_of(runs) == (6, 1)
    changed = {key: runs[key] for key in ('person_id', 'first_day', 'last_day', 'points')} | {'kind': 'whole_weekends'}
    refused = h.command('staff', 'wish.update', changed, runs['id'], runs['revision'], status=422)
    assert refused['error']['code'] == 'WEEKEND_NEEDED'
    assert weekend_of(update(h, runs, kind='whole_weekends', **named)['wish']) == (5, 2)


def test_every_weekend_count_without_a_rule_uses_the_departments_weekend(h):
    """Friday 9, Sunday 11 and Sunday 18 October: one weekend of Friday and Saturday, two of Saturday and Sunday."""
    person = h.seed['people'][0]
    rota = h.workspace('October', '2026-10-01', '2026-11-01')
    for day in (9, 11, 18):
        rota = session(h, rota, day, [person])
    h.publish(rota)

    def counts():
        shown = h.get('coordinator', '/api/fairness/distribution?metric=weekends&' + PERIOD)['people']
        properties = h.client('coordinator').post('/api/people/properties', json={
            'person_ids': [person], 'keys': ['person.workload:weekends'], 'period': {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}})
        month = next(row for row in h.get('coordinator', f'/api/people/{person}/workload?on=2026-10-06')['periods'] if row['key'] == 'this_month')
        return [next(row['value'] for row in shown if row['person_id'] == person),
                h.get('coordinator', f'/api/fairness/sessions?person_id={person}&metric=weekends&' + PERIOD)['metric_value'],
                properties.json()[person]['person.workload:weekends'], *(row['value'] for row in month['weekends'])]

    assert counts() == [1, 1, 1, 1]
    current = department_settings(h)
    h.command('admin', 'department.settings', {**current, 'weekend_days': [5, 6]}, h.seed['department_id'],
              h.get('admin', '/api/me')['organisation']['revision'])
    assert counts() == [2, 2, 2, 2]


@pytest.mark.parametrize(('before', 'after', 'expected'), [
    ('whole_weekends', 'prefer_off', (None, None)), ('prefer_off', 'whole_weekends', (5, 2))])
def test_bulk_changes_a_preference_to_or_from_a_weekend_kind(h, before, after, expected):
    saturday_sunday(h)
    saved = wish(h, '2026-10-01', before)['wish']
    body = {'item_kind': 'wish.update', 'changes': [{'field': 'kind', 'how': 'set', 'value': after}],
            'reason': 'Synthetic change of kind',
            'items': [{'target_id': saved['id'], 'expected_revision': saved['revision']}]}
    check = preview(h, 'staff', body)
    assert check['counts']['ready'] == 1, check
    apply_checked(h, 'staff', body, check)
    rows = {row['id']: row for row in h.get('staff', '/api/wishes?start=2026-10-01&end=2026-11-01')['wishes']}
    assert (rows[saved['id']]['kind'], weekend_of(rows[saved['id']])) == (after, expected)


def test_screens_state_the_contracts_limits_and_never_their_own_numbers():
    texts = {name: (SRC / name).read_text(encoding='utf-8') for name in (
        'accounts.ts', 'date_sets.ts', 'staff_import.ts', 'fairness.ts', 'feedback.ts', 'person_profile.ts',
        'schedule_export.ts', 'app.ts', 'forms.ts', 'balance_goal.ts', 'agenda.ts')}
    copies = re.compile(r"12 characters|minLength:12\b|limit:1_000_000|limit:1024\*1024|\b1 MB\b|first 500 sessions|after 180 days"
                        r"|25,000 rows|up to 100 sessions|1,000 data rows|up to 366 days|weekend_start:4\b|weekend_start\?\?4\b"
                        r"|TURNAROUND_HOURS=12\b")
    found = [f'{name}: {match.group(0)}' for name, text in texts.items() for match in copies.finditer(text)]
    assert not found, f'Read these from the generated contract: {found}'
