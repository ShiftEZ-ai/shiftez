"""A person's own line that begins or ends inside a counted period: two numbers of one rule hold in it. The one that holds on the
last day of work counts all the work of the period, one before it its own days. Every screen sets the count against a number
that counts all of it, the broken one first, and never hides that the other number is broken.

The rows are the check's own (packages/domain/quotas.py); the screens are the real compiled client in Node."""
import json
import subprocess
from itertools import product

import pytest

from packages.domain.quotas import project_report
from packages.domain.rule_map import adjusted_rules
from packages.domain.validation import evaluate

from .test_client_autoschedule_live import FAKE_DOM, TOTALS_DOM, node
from .test_dated_person_quota import P, line, named, on, rota, rule
from .test_planner_totals import run
from .test_print_paper_layout_defects import PRINT_DOM
from .rota_strategies import RANK, uid

# measure: (what the rule counts, the total's key, what one eight-hour duty adds)
MEASURES = {'duties': ('duties', 1), 'scheduled_hours': ('hours', 8), 'session_units': ('session_units', 1)}
WORKED = [0, 2, 3, 4]  # Monday, Wednesday, Thursday, Friday of the first week
WEEK, MONTH, ROTA = range(7), range(-13, 17), range(28)  # the shown days; the month is June 2027
WINDOWS = {'week': (WEEK, {'window_alignment': 'calendar_week', 'starts_on': on(-35), 'ends_on': on(63)}),
           'month': (MONTH, {'window_alignment': 'calendar_month', 'starts_on': on(-35), 'ends_on': on(63)}),
           'whole rota': (ROTA, {'starts_on': on(0), 'ends_on': on(28)})}
OWN = {'first part': [(None, 3)], 'last part': [(3, None)], 'middle': [(2, 4)], 'two lines': [(None, 2), (4, None)],
       'whole': [(None, None)], 'after the work': [(5, None)], 'none': []}
SHOW = "i.cases.map(c=>{const m=t.indexQuotas(c.rows,c.days,c.rota)(c.person,c.key);return m?[m.row?m.row.amount:null,!!m.over||t.quotaOver(m.row),m.period!=='']:null;})"


def block(metric, window):
    return {'settings': {'block_quota': {'metric': metric, **WINDOWS[window][1]}}}


def rows_of(policies, worked=WORKED):
    data = {**rota(None, worked), 'policies': policies}
    report = evaluate(data)['quota_report']
    assert report['complete']
    return report


def case(report, metric, shown=WEEK, rows=None):
    read = ('policy_id', 'person_id', 'line', 'line_id', 'metric', 'comparison', 'amount', 'actual', 'status', 'starts_on', 'ends_on', 'scope')
    return {'rows': [{k: row[k] for k in read if k in row} for row in rows or report['rows'] if row['person_id'] == P], 'days': [on(d) for d in shown], 'person': P, 'key': MEASURES[metric][0],
            'rota': {'starts_on': on(0), 'ends_on': on(28)}}


def own_rule(metric, window, everyone, number, days, who=None):
    unit = MEASURES[metric][1]
    return rule(line('all', {'max': everyone * unit}, **block(metric, window)),
                *[line(f'own{n}', {'max': number * unit}, span, who or named(P), **block(metric, window)) for n, span in enumerate(days)])


def expected(metric, everyone, number, days, shown):
    """[the number the whole count stands against, over, another period], worked out from the days alone: the number of the last day
    of work counts all of it, one before it its own days. A broken number stands before the others; one that counts a part of the
    work is no number for the whole count, only its warning is shown."""
    spans = [set(range(shown[0] if a is None else a, shown[-1] + 1 if b is None else b)) for a, b in days]
    lines = [(span, number) for span in spans] + [(set(shown).difference(*spans), everyone)]
    rows = [(len(WORKED if WORKED[-1] in held else held & set(WORKED)), amount) for held, amount in lines if held & set(WORKED)]
    broken = [row for row in rows if row[0] > row[1]]
    count, amount = max(broken or rows, key=lambda row: (row[0], -row[1]))
    return [amount * MEASURES[metric][1], bool(broken), False] if count == len(WORKED) else [None, True, False]


@pytest.mark.parametrize('window', WINDOWS)
def test_the_whole_count_stands_against_a_number_that_counts_all_of_it(client_modules, window):
    shown, cases, want = WINDOWS[window][0], [], []
    for metric, (name, days), everyone, number in product(MEASURES, OWN.items(), (2, 5), (5, 1, 0)):
        cases.append(case(rows_of([own_rule(metric, window, everyone, number, days)]), metric, shown))
        want.append(((metric, name, everyone, number), expected(metric, everyone, number, days, shown)))
    got = [answer for n in range(0, len(cases), 12) for answer in run(client_modules, SHOW, {'cases': cases[n:n + 12]})]
    assert [(tag, answer) for (tag, _), answer in zip(want, got, strict=True)] == want
    assert {answer[1] for _, answer in want} == {True, False}


def test_a_line_for_a_rank_shares_a_period_too(client_modules):
    who = {'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [RANK]}]}
    report = rows_of([own_rule('duties', 'week', 2, 5, [(2, None)], who)])
    assert run(client_modules, SHOW, {'cases': [case(report, 'duties')]}) == [[5, False, False]]


def test_a_line_of_another_period_keeps_its_number(client_modules):
    """One rule: 2 a week for everyone, 5 for the person from Wednesday, and 9 a month for everyone."""
    policy = own_rule('duties', 'week', 2, 5, [(2, None)])
    policy['definition']['rule']['lines'] += rule(line('month', {'max': 9}, **block('duties', 'month')))['definition']['rule']['lines']
    report = rows_of([policy])
    assert run(client_modules, SHOW, {'cases': [case(report, 'duties'), case(report, 'duties', MONTH)]}) == [[5, False, False], [9, False, False]]


@pytest.mark.parametrize('number,shown', [(3, [3, True, False]), (1, [1, True, False])])
def test_a_second_rule_never_hides_a_broken_one(client_modules, number, shown):
    other = {**rule(line('other', {'max': 6}, **block('duties', 'week'))), 'id': 'f' * 8 + '-0000-4000-8000-' + '0' * 12, 'name': 'Another rule'}
    for order in (1, -1):
        report = rows_of([own_rule('duties', 'week', 2, number, [(2, None)]), other][::order])
        assert run(client_modules, SHOW, {'cases': [case(report, 'duties', rows=report['rows'][::order])]}) == [shown]


def rows_as(names, policy_ids, amounts, periods=((0, 7), (2, 7), (-13, 17))):
    """A week's row, the person's own from Wednesday and a month's, with what the week's row calls the own line."""
    scope = {'conditions': {'match': 'all', 'conditions': [{'field': 'outranked_by', 'op': 'none', 'values': names}]}}
    return [{'person_id': P, 'policy_id': policy, 'line': n, 'line_id': f'line-{n}', 'metric': 'duties', 'comparison': 'maximum', 'amount': amount,
             'actual': 0, 'status': 'met', 'starts_on': on(a), 'ends_on': on(b), 'scope': {'conditions': None} if n else scope}
            for n, (policy, amount, (a, b)) in enumerate(zip(policy_ids, amounts, periods, strict=True))]


ADJUSTED = [{'policy_id': 'rule', 'line_id': 'line-1', 'number': 'max', 'mode': 'set', 'amount': 6}]


@pytest.mark.parametrize('names,changes,shown', [
    (['rule:line-1'], [], None), (['rule:line-1#max#mandatory'], [], None),
    (['live-limit:line-1'], [], None),  # an own number of 0 in a rule approved after the rota began
    (['rule:made-for-this-rota'], ADJUSTED, None),  # "Allow for this rota" on the own line
    (['rule:somebody-elses'], [], [2, False, False]),
    (['rule:made-for-this-rota'], [{**ADJUSTED[0], 'line_id': 'line-2'}], [2, False, False]),  # another person's line and the month's
    (['rule:made-for-this-rota'], [{**ADJUSTED[0], 'policy_id': 'another'}], [2, False, False])])
def test_a_line_is_known_under_each_name_the_server_has_for_it(client_modules, names, changes, shown):
    given = case(None, 'duties', rows=rows_as(names, ['rule'] * 3, (2, 5, 9)))
    given['rota']['rule_adjustments'] = changes
    assert run(client_modules, SHOW, {'cases': [given]}) == [shown]


@pytest.mark.parametrize('own,change,shown', [
    (1, {'amount': 6}, [6, False, False]), (1, {'amount': 6, 'person_id': P}, [6, False, False]), (5, {'amount': 1, 'starts_on': on(3), 'ends_on': on(5)}, [1, True, False]),
    (2, {'amount': 1}, [1, True, False]), (5, {'line': 'all', 'amount': 3}, [5, False, False])],
    ids=['own line', 'for the person', 'two days', 'broken', "everyone's line"])
def test_a_line_changed_for_this_rota_shares_the_period_too(client_modules, own, change, shown):
    policy, change = own_rule('duties', 'week', 2, own, [(2, None)]), {'line': 'own0', **change}
    entry = {'id': 'c' * 8 + '-0000-4000-8000-' + '0' * 12, 'policy_id': policy['id'], 'line_id': uid(change.pop('line')), 'number': 'max', 'mode': 'set',
             'person_id': None, 'starts_on': on(0), 'ends_on': on(28), **change}
    given = case(rows_of([adjusted_rules(policy, [entry])]), 'duties')
    given['rota']['rule_adjustments'] = [entry]
    assert run(client_modules, SHOW, {'cases': [given]}) == [shown]


def test_a_persons_own_reading_leaves_the_conditions_out(client_modules):
    """The rows of one person's card name no conditions; the numbers of the shared week are known by the rule."""
    report = project_report(rows_of([own_rule('duties', 'week', 2, 5, [(2, None)])]), P)
    assert any('scope' not in row for row in report['rows'])
    assert run(client_modules, SHOW, {'cases': [case(report, 'duties')]}) == [[5, False, False]]


def test_the_person_card_counts_session_units_against_a_number_for_all_of_them(client_modules):
    """Four units in the week. The person's own three from Wednesday count all four, the two for everyone one. A rule for all of
    it: its maximum, not its minimum."""
    periods = []
    for policy in (own_rule('session_units', 'week', 2, 3, [(2, None)]),
                   rule(line('all', {'min': 0, 'max': 5}, **block('session_units', 'week')))):
        report = project_report(rows_of([policy]), P)
        periods.append({'starts_on': on(0), 'ends_on': on(7), 'quotas': report['rows']})
    got = node(client_modules, 'person_hours.js', f"console.log(JSON.stringify({json.dumps(periods)}.map(p=>m.unitQuota(p,{json.dumps(P)})?.amount??null)));")
    assert got == [3, 5]


# Every screen with totals: the Schedule, People, the bench under the grid, and a run going live -------------------------------------------------------------------------------------------

SCREENS = """
  const days=input.days,at=(d,h)=>`${d}T${String(h).padStart(2,'0')}:00:00Z`,person=input.person;
  const shifts=input.worked.map((d,n)=>({id:'s'+n,assignment_type_id:'t',type_snapshot:{name:'Clinic',definition:{}},service_ids:['sv'],location_id:'l',start:at(d,8),end:at(d,16),
    participants:[{id:'a'+n,person_id:person,start:at(d,8),end:at(d,16),participation:'staff'}]}));
  const ctx={me:{identity_id:'i',person_id:null,roles:[],organisation:{timezone:'UTC',week_start:1,input_revision:1,availability_revision:1},department:{}},permits:()=>false,
    catalogues:{people:[{id:person,revision:1,active:true,display_name:'Staff Example',short_code:'S1',tags:[]}],assignment_types:[{id:'t',name:'Clinic',short_code:'CL'}],
      services:[{id:'sv',name:'Service'}],locations:[{id:'l',name:'Room'}],categories:[],memberships:[],rotation_types:[]}};
  const hooks={name:label.displayName,code:p=>p?.short_code||'',details(){},view(){},menu(){},selected:new Set()};
  Object.assign(week.weekView,{totals:[{key:'duties',on:true},{key:'hours',on:true}],look:{heading(){},folded(){},table:{everyone:()=>true,leave:()=>false,day(){},chip(){},people:()=>()=>0}}});
  people.peopleView.rotations=false;
  const over=n=>n.classList.contains('over')||n.querySelectorAll('.over').length>0;
  const out=input.reports.map(rows=>{
    const data={workspace:{id:'w',revision:1,status:'draft',starts_on:input.rota.starts_on,ends_on:input.rota.ends_on,validation:{findings:[],coverage:[],quota_report:{rows}}},shifts,wishes:[]};
    const row=grid.scheduleGrid(ctx,data,shifts,days,{rows:'person',columns:'day',group:'none',subgroup:'none',cells:'codes'},0,hooks).querySelector(`.pg-row[data-row-person="${person}"]`).querySelector('.pg-hours');
    const totals=people.peopleTimeline(ctx,data,shifts.filter(s=>days.includes(s.start.slice(0,10))),hooks,false,days).querySelectorAll('[data-total]').filter(n=>['duties','hours'].includes(n.dataset.total));
    const load=bench.peopleBench({data,ctx,days,hooks,key:{mark(){}},dayOf:s=>s.start.slice(0,10),time:()=>'08:00',hour:()=>8,session(){},fill(){},grid:document.createElement('div')},0).querySelector('.wg-load');
    const text=n=>[...n.childNodes].map(c=>typeof c==='string'?c:c.textContent).join('').replace(/\\s+/g,' ').trim();
    const says=row.querySelectorAll('.wg-tot');
    return {schedule:[says.map(text).join(' · '),over(row)],tips:[says.map(n=>n.getAttribute('aria-label').replace('Staff Example, ','')).join(' · '),...totals.map(n=>n.getAttribute('title')||'')],people:totals.map(n=>[n.textContent.trim(),over(n)]),bench:[load.textContent.trim(),over(load),load.dataset.tip]};});
  console.log(JSON.stringify(out));
"""


def screens(client_modules, policies, *, worked=WORKED, shown=WEEK):
    names = {'label': 'person_label', 'week': 'planner_week', 'people': 'planner_people', 'grid': 'schedule_grid', 'bench': 'wb_bench'}
    script = PRINT_DOM + ''.join(f"\nconst {name}=await import({json.dumps((client_modules / f'{module}.js').as_uri())});" for name, module in names.items())
    given = {'days': [on(d) for d in shown], 'worked': [on(d) for d in worked], 'person': P, 'rota': {'starts_on': on(0), 'ends_on': on(28)},
             'reports': [rows_of([policy], worked)['rows'] for policy in policies]}
    done = subprocess.run(['node', '--input-type=module', '-e', script + '\nconst input=JSON.parse(process.argv[1]);' + SCREENS, json.dumps(given)],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr[-1500:]
    return json.loads(done.stdout)


def test_the_schedule_people_and_bench_show_the_persons_own_number(client_modules):
    """Four duties of eight hours. Two for everyone, of which only Monday's counts; from Wednesday the person's own five or three."""
    got = screens(client_modules, [own_rule(metric, 'week', 2, n, [(2, None)]) for metric in ('duties', 'scheduled_hours') for n in (5, 3)])
    assert [(x['schedule'], x['people'], x['bench'][:2]) for x in got] == [
        (['4 / 5 · 32', False], [['4 / 5', False], ['32 h', False]], ['4 / 5', False]),
        (['4 / 3 · 32', True], [['4 / 3', True], ['32 h', False]], ['4 / 3 over their limit', True]),
        (['4 · 32 / 40', False], [['4', False], ['32 / 40 h', False]], ['32 / 40 h', False]),
        (['4 · 32 / 24', True], [['4', False], ['32 / 24 h', True]], ['32 / 24 h over their limit', True])]


def beside(metric, everyone, own):
    """An advice for one person never replaces everyone's must: two numbers for the same days."""
    return [line('all', {'max': everyone}, **block(metric, 'week')), line('own', {'max': {'value': own, 'level': 'medium'}}, (None, None), named(P), **block(metric, 'week'))]


def test_a_total_names_no_number_that_held_only_before(client_modules):
    """Three duties a week until Thursday, of which two are worked, and two from then on, which count all four."""
    lines = [line(name, {'max': number}, span, named(P), **block('duties', 'week')) for name, number, span in (('first', 3, (None, 3)), ('then', 2, (3, None)))]
    [got] = screens(client_modules, [rule(*lines)])
    assert (got['schedule'], got['tips'][1], got['bench'][2]) == (['4 / 2 · 32', True], 'Duties: 4 of 2 · over target', '4 / 2 duties · 32 h on these days · over their limit')


def test_a_total_names_the_other_number_that_the_same_work_breaks(client_modules):
    """At most three duties a week for everyone, and the advice of two for one person beside it: both count all four."""
    got = []
    for metric, unit in (('duties', 1), ('scheduled_hours', 8)):
        got += screens(client_modules, [rule(*beside(metric, 3 * unit, 2 * unit))])
    assert [(x['schedule'], x['tips'], x['bench'][2]) for x in got] == [
        (['4 / 2 · 32', True], ['Duties: 4 of 2 · 2 over · also over 3 · Hours: 32 h', 'Duties: 4 of 2, also over 3 · over target', ''],
         '4 / 2 duties, also over 3 · 32 h on these days · over their limit'),
        (['4 · 32 / 16', True], ['Duties: 4 · Hours: 32 h of 16 · 16 h over · also over 24', '', 'Hours: 32 h of 16, also over 24 · over target'],
         '4 duties · 32 / 16 h, also over 24 on these days · over their limit')]


def test_a_broken_number_for_a_part_of_the_week_leaves_its_warning_and_no_number(client_modules):
    """One duty a week for everyone, five for the person from Thursday: Monday and Wednesday are two of one, and four of the
    week are no breach of either number."""
    [got] = screens(client_modules, [own_rule('duties', 'week', 1, 5, [(3, None)])])
    assert got['schedule'] == ['4 · 32', True] and got['people'] == [['4', True], ['32 h', False]] and got['bench'][1]


def test_an_accepted_number_gives_way_to_the_one_that_still_holds(client_modules):
    """Two numbers for one week: an exception for the lower one leaves the higher one, broken or not."""
    given = []
    for actual, status in ((54, 'above_maximum'), (30, 'met')):
        rows = [{**row, 'actual': actual} for row in rows_as([], ['rule'] * 2, (24, 40), ((0, 7), (0, 7)))]
        rows[0]['status'], rows[1]['status'] = 'excepted', status
        given += [case(None, 'duties', rows=rows), case(None, 'duties', rows=rows[::-1])]
    also = "i.cases.map(c=>t.indexQuotas(c.rows,c.days,c.rota)(c.person,c.key).also)"
    assert run(client_modules, SHOW, {'cases': given}) == [[40, True, False]] * 2 + [[40, False, False]] * 2
    assert run(client_modules, also, {'cases': given}) == [[]] * 4


def test_two_meeting_own_lines_mark_a_broken_part_without_a_whole_week_row(client_modules):
    """Issue #5037: everyone may do 2 duties a week; a person has two own lines meeting inside the week (1 until Tue,
    3 from Wed), so no row of the check spans the whole week. A breach in either part marks the bench, Schedule and
    People without setting the whole count against a part's number; healthy periods and other weeks stay clean."""
    meeting = rule(line('all', {'max': 2}, **block('duties', 'week')),
                   line('own1', {'max': 1}, (None, 2), named(P), **block('duties', 'week')),
                   line('own2', {'max': 3}, (2, None), named(P), **block('duties', 'week')))
    hours_meeting = rule(line('all', {'max': 16}, **block('scheduled_hours', 'week')),
                         line('own1', {'max': 8}, (None, 2), named(P), **block('scheduled_hours', 'week')),
                         line('own2', {'max': 24}, (2, None), named(P), **block('scheduled_hours', 'week')))

    # Exact #5037 case: 2 duties on Mon & Tue (2 of 1 -> over on first part).
    broken_first = screens(client_modules, [meeting, hours_meeting], worked=[0, 1])
    assert [(x['schedule'], x['people'], x['bench']) for x in broken_first] == [
        (['2 · 16', True], [['2', True], ['16 h', False]],
         ['2 · 16 h, duties over their limit', True, '2 duties · 16 h on these days · duties over their limit']),
        (['2 · 16', True], [['2', False], ['16 h', True]],
         ['2 · 16 h, hours over their limit', True, '2 duties · 16 h on these days · hours over their limit']),
    ]
    assert not any('/' in x['bench'][2] for x in broken_first)

    # Breach on the second part (4 of 3 on Wed–Sat).
    broken_second = screens(client_modules, [meeting], worked=[2, 3, 4, 5])[0]
    assert (broken_second['schedule'], broken_second['people'], broken_second['bench']) == (
        ['4 · 32', True], [['4', True], ['32 h', False]],
        ['4 · 32 h, duties over their limit', True, '4 duties · 32 h on these days · duties over their limit'])

    # Healthy across both meeting parts (1 of 1 on Mon, 2 of 3 on Wed & Thu): no mark, no part number.
    healthy = screens(client_modules, [meeting], worked=[0, 2, 3])[0]
    assert (healthy['schedule'], healthy['people'], healthy['bench']) == (
        ['3 · 24', False], [['3', False], ['24 h', False]],
        ['3 · 24 h', False, '3 duties · 24 h on these days'])

    # Breach in Week 1 does not bleed into Week 2 (exact own2=3 or healthy split Week 2).
    week2 = range(7, 14)
    next_week = screens(client_modules, [meeting], worked=[0, 1], shown=week2)[0]
    assert (next_week['schedule'], next_week['people'], next_week['bench']) == (
        ['0 / 3 · 0', False], [['0 / 3', False], ['—', False]],
        ['0 / 3', False, '0 / 3 duties · 0 h on these days'])

    split_both_weeks = rule(line('all', {'max': 2}, **block('duties', 'week')),
                            line('own1', {'max': 1}, (None, 2), named(P), **block('duties', 'week')),
                            line('own2', {'max': 3}, (2, 10), named(P), **block('duties', 'week')),
                            line('own3', {'max': 4}, (10, None), named(P), **block('duties', 'week')))
    split_report = rows_of([split_both_weeks], worked=[0, 1])
    assert run(client_modules, SHOW, {'cases': [
        case(split_report, 'duties', WEEK), case(split_report, 'duties', week2),
    ]}) == [[None, True, False], None]

    # A second healthy full-week rule never hides a broken meeting split, and shows when the split is healthy.
    other = {**rule(line('other', {'max': 6}, **block('duties', 'week'))), 'id': 'f' * 8 + '-0000-4000-8000-' + '0' * 12, 'name': 'Another rule'}
    for worked, want in (([0, 1], [None, True, False]), ([0, 2, 3], [6, False, False])):
        for order in (1, -1):
            report = rows_of([meeting, other][::order], worked=worked)
            assert run(client_modules, SHOW, {'cases': [case(report, 'duties', rows=report['rows'][::order])]}) == [want]

    # Month and whole-rota windows split by two meeting own lines behave identically.
    for window, split in (('month', 2), ('whole rota', 10)):
        shown = WINDOWS[window][0]
        p = rule(line('all', {'max': 2}, **block('duties', window)),
                 line('own1', {'max': 1}, (None, split), named(P), **block('duties', window)),
                 line('own2', {'max': 3}, (split, None), named(P), **block('duties', window)))
        assert run(client_modules, SHOW, {'cases': [
            case(rows_of([p], worked=[0, 1]), 'duties', shown),
            case(rows_of([p], worked=[0, split]), 'duties', shown),
        ]}) == [[None, True, False], None]


@pytest.mark.parametrize('number,over', [(5, False), (2, True)])
def test_the_live_hours_of_a_run_keep_the_mark_and_name_no_number(client_modules, number, over):
    """The hours cell as People draws it where a line counts only a part of the week (no target). One more duty moves the
    hours; the check's mark stays."""
    rows = [{**row, 'metric': 'scheduled_hours', 'status': 'above_maximum' if over else 'met'} for row in rows_as(['rule:line-1'], ['rule'] * 2, (40, number * 8), ((0, 7), (2, 7)))]
    given = case(None, 'scheduled_hours', rows=rows)
    options, totals = (json.dumps((client_modules / f'{name}.js').as_uri()) for name in ('generation_options', 'planner_totals'))
    got = node(client_modules, 'autoschedule_live.js', FAKE_DOM + TOTALS_DOM + f"""
      const v={json.dumps(given)},over={json.dumps(over)},settings=(await import({options})).animationSettings(undefined);
      const S={{s:{{start:v.days[1]+'T08:00:00Z',end:v.days[1]+'T16:00:00Z'}}}},f={{add(o){{o.first?.();o.write();o.last?.();o.play?.();}}}};
      const ctx={{shift:s=>S[s],day:s=>S[s].start.slice(0,10),duty:()=>({{code:'C',hue:'teal',name:'Clinic',time:''}}),name:p=>p,label:p=>p}};
      const mk=(tag,cls,data={{}})=>{{const n=document.createElement(tag);n.className=cls;Object.assign(n.dataset,data);return n;}};
      const grid=mk('div','people-grid'),row=mk('div','pg-row person-group',{{rowPerson:v.person}});for(const d of v.days)row.append(mk('div','pg-cell',{{day:d}}));
      const h=mk('div','pg-hours'+(over?' over':''),{{total:'hours',hours:'32',of:'',target:''}}),text=mk('span','');if(over)h.append(mk('svg','icon'));text.textContent='32 h';h.append(text);row.append(h);grid.append(row);
      grid.quotaOf=(await import({totals})).indexQuotas(v.rows,v.days,v.rota);const match=grid.quotaOf(v.person,'hours');
      m.play(m.peopleView(grid,ctx),[{{t:'fill',s:'s',p:v.person}}],settings,f,true);
      console.log(JSON.stringify([!!match?.over,match?.row??null,text.textContent,h.className.includes('over'),h.getAttribute('aria-label')]));""")
    assert got == [over, None, '40 h', over, 'Hours: 40 h' + (' · over target' if over else '')]


@pytest.mark.parametrize('number,also', [(5, ''), (4, ', also over 32')])
def test_the_live_hours_of_a_run_name_the_next_number_once_it_is_broken(client_modules, number, also):
    """32 hours against the advice of 16 for the person and everyone's number beside it; one more duty makes 40."""
    given = case(rows_of([rule(*beside('scheduled_hours', 8 * number, 16))]), 'scheduled_hours')
    totals = json.dumps((client_modules / 'planner_totals.js').as_uri())
    got = node(client_modules, 'autoschedule_live.js', FAKE_DOM + TOTALS_DOM + f"""
      const v={json.dumps(given)},match=(await import({totals})).indexQuotas(v.rows,v.days,v.rota)(v.person,'hours');
      const h=document.createElement('div');h.className='pg-hours over';Object.assign(h.dataset,{{total:'hours',hours:'32',of:'16',target:'16'}});h.append(document.createElement('span'));
      const said=[32,40].map(n=>{{m.paintHours(document.createElement('div'),h,n,match.row,match.period,match.also);return h.getAttribute('aria-label');}});
      console.log(JSON.stringify(said));""")
    assert got == ['Hours: 32 h of 16 · over target', f'Hours: 40 h of 16{also} · over target']


@pytest.mark.parametrize('overtime,some', [('include', False), ('only', True), ('exclude', True)])
def test_an_exported_target_says_when_it_is_of_some_duties_only(client_modules, overtime, some):
    """From the check's own row: overtime alone, or all but it, is marked in the file even where the number is the same."""
    limit = block('scheduled_hours', 'week')
    limit['settings']['block_quota']['overtime'] = overtime
    policy = rule(line('all', {'max': 40}, **limit))
    row = next(r for r in rows_of([policy])['rows'] if r['person_id'] == P)
    assert row['overtime'] == overtime
    target = run(client_modules, "t.pageTarget(i.row.person_id,i.row,'Own period')", {'row': row})
    assert target == {'person_id': P, 'have': row['actual'], 'amount': row['amount'], 'period': 'Own period', 'some': some}


def changing_maximum(name, amount, **whole):
    lines = [line(name + str(n), {'max': n}, span, named(P), **block('duties', 'week'))
             for n, span in [(amount, (None, 3)), (amount + 2, (3, None))]]
    if whole:
        lines.append(line(name + 'whole', whole, **block('duties', 'week')))
    return {**rule(*lines), 'id': uid(name), 'name': name}


def test_a_split_maximum_leaves_the_same_rules_whole_week_comparisons(client_modules):
    cases, expected = [], []
    for whole, comparison, amount, over in [
        ({'target': 4}, 'target', 4, False),
        ({'min': 3}, 'minimum', 3, False),
        ({'target': 3}, 'target', 3, True),
    ]:
        report = rows_of([changing_maximum('alpha', 3), changing_maximum('beta', 4, **whole)])
        rows = [r for r in report['rows'] if r['starts_on'] == on(0)]
        alpha = [r for r in rows if r['policy_id'] == uid('alpha')]
        beta = [r for r in rows if r['policy_id'] == uid('beta')]
        assert sorted((r['comparison'], r['actual'], r['amount']) for r in beta) == sorted([
            ('maximum', 2, 4), ('maximum', 4, 6), (comparison, 4, amount)])
        # Beta can be the initially rejected rule or a later fallback, with its maximum first or last.
        for order in (1, -1):
            for ordered in (alpha + beta[::order], beta[::order] + alpha):
                cases.append(case(None, 'duties', rows=ordered))
                expected.append([comparison, 4, amount, over])
    got = run(client_modules, """i.cases.map(c=>{
      const row=t.indexQuotas(c.rows,c.days,c.rota)(c.person,c.key)?.row;
      return row?[row.comparison,row.actual,row.amount,t.quotaOver(row)]:null;
    })""", {'cases': cases})
    assert got == expected


def test_two_changes_of_own_limit_need_a_whole_week_rule(client_modules):
    cases, expected = [], []
    for worked, without, with_whole in [
        ([], None, [[0, 7], False]),
        (WORKED, None, [[4, 7], False]),
        (list(range(6)), [None, True], [None, True]),  # Six duties break alpha's five.
    ]:
        report = rows_of([changing_maximum('alpha', 3), changing_maximum('beta', 4)], worked=worked)
        whole = rows_of([rule(line('whole', {'max': 7}, **block('duties', 'week')))], worked=worked)
        assert len(report['rows']) == 10
        if worked == WORKED:
            assert sorted((r['actual'], r['amount']) for r in report['rows'] if r['starts_on'] == on(0)) == [
                (2, 3), (2, 4), (4, 5), (4, 6)]
        for order in (1, -1):
            for extra, want in (([], without), (whole['rows'], with_whole)):
                cases.append(case(None, 'duties', rows=report['rows'][::order] + extra))
                expected.append(want)
    # Abort a cycle by counted work, independently of the machine's speed.
    got = run(client_modules, """i.cases.map(c=>{
      let reads=0;
      const rows=c.rows.map(r=>({...r,get person_id(){
        if(++reads>10*c.rows.length)throw Error('repeated quota scan');
        return r.person_id;
      }}));
      const m=t.indexQuotas(rows,c.days,c.rota)(c.person,c.key);
      return m?[m.row?[m.row.actual,m.row.amount]:null,!!m.over]:null;
    })""", {'cases': cases})
    assert got == expected
