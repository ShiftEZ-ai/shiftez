"""People › Totals: the saved list (PlannerViewSettings.totals) and, from the real compiled client in Node, what each
total counts and which person quota in the server's quota report it shows against (planner_totals.ts)."""
import json
import subprocess

import pytest
from pydantic import ValidationError

from packages.contracts import schemas as s

TYPE = '0b7e1a52-3c4d-4e5f-8a9b-0c1d2e3f4a5b'


def test_totals_are_optional_known_each_once_and_bounded():
    assert 'totals' not in s.PlannerViewSettings.model_validate({'mode': 'person'}).model_dump(mode='json')
    kept = s.PlannerViewSettings.model_validate({'mode': 'person', 'totals': [
        {'key': 'duties'}, {'key': 'hours', 'on': False}, {'key': 'time:N'}, {'key': 'type:' + TYPE}]})
    assert kept.model_dump(mode='json')['totals'] == [{'key': 'duties', 'on': True}, {'key': 'hours', 'on': False},
                                                      {'key': 'time:N', 'on': True}, {'key': 'type:' + TYPE, 'on': True}]
    for bad in ([{'key': 'hours'}, {'key': 'hours', 'on': False}],  # each once
                [{'key': 'minutes'}], [{'key': 'time:night'}], [{'key': 'type:t1'}], [{'key': 'hours', 'on': 'yes'}],
                [{'key': 'hours', 'colour': 'teal'}],
                [{'key': f'type:{TYPE[:-4]}{n:04x}'} for n in range(s.PLANNER_TOTALS_LIMIT + 1)]):
        with pytest.raises(ValidationError):
            s.PlannerViewSettings.model_validate({'mode': 'person', 'totals': bad})


def run(client_modules, body, data=None):
    script = (f"const t=await import({json.dumps((client_modules/'planner_totals.js').as_uri())});"
              f"const g=await import({json.dumps((client_modules/'generated.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              f"console.log(JSON.stringify(({body})));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data or {})],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


SRC = "{times:g.TIMES_OF_DAY_DEFAULTS,types:[{id:'t1',name:'Ward round'}]}"


def duty(day, start, end, typ='t1', cancelled=False):
    a, b = f'{day}T{start}:00Z', f'{day}T{end}:00Z'
    return {'shift': {'id': day + start, 'start': a, 'end': b, 'assignment_type_id': typ, 'cancelled': cancelled},
            'p': {'start': a, 'end': b}}


# Fri 2 Oct and Sat 3 Oct are the default weekend; Sun 4 Oct is not. Two duties on the Saturday count one weekend day.
DUTIES = [duty('2026-10-02', '08:00', '12:00'), duty('2026-10-03', '08:00', '12:00', 't2'),
          duty('2026-10-03', '22:00', '23:30'), duty('2026-10-04', '13:00', '17:00'),
          duty('2026-10-05', '08:00', '20:00', cancelled=True)]


def test_saved_list_names_and_choices(client_modules):
    got = run(client_modules, f"""({{none:t.totalsOf(null),empty:t.totalsOf([]),kept:t.totalsOf([{{key:'duties'}},{{key:'hours',on:false}}]),
      names:['hours','session_units','weekend_days','time:N','time:Z','type:t1','type:gone'].map(k=>t.totalName(k,{SRC})),
      choices:t.totalChoices({SRC}).map(c=>[c.value,c.label,c.group])}})""")
    assert got['none'] == got['empty'] == [{'key': 'hours', 'on': True}]  # Hours alone, as before
    assert got['kept'] == [{'key': 'duties', 'on': True}, {'key': 'hours', 'on': False}]
    assert got['names'] == ['Hours', 'Session units', 'Weekend days', 'Night', '', 'Ward round', '']  # gone: kept, not drawn
    assert got['choices'] == [['hours', 'Hours', 'Measures'], ['duties', 'Duties', 'Measures'],
                              ['session_units', 'Session units', 'Measures'],
                              ['weekend_days', 'Weekend days', 'Measures'], ['time:M', 'Morning', 'Times of day'],
                              ['time:A', 'Afternoon', 'Times of day'], ['time:E', 'Evening', 'Times of day'],
                              ['time:N', 'Night', 'Times of day'], ['type:t1', 'Ward round', 'Duty types']]


def test_counts_skip_cancelled_duties(client_modules):
    got = run(client_modules, "Object.fromEntries(['hours','duties','weekend_days','time:M','time:A','time:N','type:t1','type:t2']"
              ".map(k=>[k,t.totalCount(k,i.duties,'UTC',g.TIMES_OF_DAY_DEFAULTS)]))", {'duties': DUTIES})
    assert got == {'hours': 13.5, 'duties': 4, 'weekend_days': 2, 'time:M': 2, 'time:A': 1, 'time:N': 1, 'type:t1': 3, 'type:t2': 1}


def quota(**over):
    return {'person_id': 'p1', 'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 40, 'actual': 12,
            'starts_on': '2026-10-01', 'ends_on': '2026-10-08', 'status': 'within', **over}


DAYS = [f'2026-10-0{d}' for d in range(1, 8)]


def test_a_total_shows_the_quota_of_its_measure_over_the_view_days(client_modules):
    rows = [quota(person_id='p2', amount=1), quota(starts_on='2026-09-24', amount=2), quota(ends_on='2026-10-15', amount=3),
            quota(comparison='minimum', amount=4), quota(amount=5), quota(metric='duties', amount=6, actual=7, status='above_maximum'),
            quota(metric='duties', assignment_type_ids=['t1'], amount=8, status='above_target'),
            quota(metric='duties', assignment_type_ids=['t1', 't2'], amount=9), quota(metric='workload_credit', amount=10)]
    got = run(client_modules, """(()=>{const lookup=t.indexQuotas(i.rows,i.days,i.rows[2]);
      return Object.fromEntries(['hours','duties','type:t1','type:t2','weekend_days','time:M']
      .map(k=>{const q=lookup('p1',k)?.row;return [k,q?[q.amount,t.quotaOver(q)]:null];}));})()""",
              {'rows': rows, 'days': DAYS})
    # Hours: this person, exactly these days, a maximum before a minimum. Two-type and other metrics measure no total.
    assert got == {'hours': [5, False], 'duties': [6, True], 'type:t1': [8, True], 'type:t2': None,
                   'weekend_days': None, 'time:M': None}
    assert run(client_modules, "t.indexQuotas(i.rows,i.days,i.rows[0])('p1','hours')?.row.amount",
               {'rows': [quota(comparison='minimum', amount=4)], 'days': DAYS}) == 4
    assert run(client_modules, "t.indexQuotas(i.rows,[],i.rows[0])('p1','hours')??null", {'rows': rows}) is None


def test_rota_quota_fills_only_contained_views_and_rows_are_indexed_once(client_modules):
    month = quota(ends_on='2026-11-01', actual=70, amount=100)
    rows = [quota(ends_on='2026-10-29'), month, {**month, 'person_id': 'p2', 'amount': 80}]
    got = run(client_modules, """(()=>{
      let reads=0;
      const rows=i.rows.map(row=>({...row,get person_id(){reads++;return row.person_id;}}));
      const lookup=t.indexQuotas(rows,i.days,i.month),built=reads;
      const selected=['p1','p2','absent'].map(p=>lookup(p,'hours')?.row.amount);
      const repeatReads=reads-built;
      const match=days=>t.indexQuotas(rows,days,i.month)('p1','hours')?.period;
      return {selected,repeatReads,period:lookup('p1','hours').period,actual:lookup('p1','hours').row.actual,
        windows:[['2026-09-30','2026-10-01'],['2026-10-31'],['2026-10-31','2026-11-01']].map(match)};
    })()""", {'rows': rows, 'days': DAYS, 'month': month})
    assert got == {'selected': [100, 80, None], 'repeatReads': 0, 'period': '1–31 Oct 2026', 'actual': 70,
                   'windows': [None, '1–31 Oct 2026', None]}


def test_cell_words(client_modules):
    assert run(client_modules, "[t.totalText('hours',12.4),t.totalText('hours',12.6,40),t.totalText('duties',3),"
               "t.totalText('duties',3,4),t.totalText('type:t1',2.5,3)]") == ['12 h', '13 / 40 h', '3', '3 / 4', '2.5 / 3']


def test_a_live_count_is_over_as_the_server_check_would_say(client_modules):
    """The live auto-schedule view judges hours the server has not checked yet (quotas.py: above the amount by more than
    1e-9): crossing a maximum or target either way, equal is not over, a minimum is never over, and an excepted or
    unresolved quota keeps its status. With no count, the server's own status."""
    rows = {'max': quota(), 'target': quota(comparison='target'), 'min': quota(comparison='minimum'),
            'excepted': quota(status='excepted'), 'unresolved': quota(status='unresolved'),
            'above': quota(actual=41, status='above_maximum')}
    got = run(client_modules, """Object.fromEntries(Object.entries(i.rows).map(([k,q])=>[k,
      [t.quotaOver(q),t.quotaOver(q,39),t.quotaOver(q,40),t.quotaOver(q,40.0000000005),t.quotaOver(q,40.01),t.quotaOver(q,52)]]))""",
              {'rows': rows})
    assert got == {'max': [False, False, False, False, True, True], 'target': [False, False, False, False, True, True],
                   'min': [False] * 6, 'excepted': [False] * 6, 'unresolved': [False] * 6,
                   'above': [True, False, False, False, True, True]}
    assert run(client_modules, "[t.quotaOver(undefined),t.quotaOver(undefined,99)]") == [False, False]  # no target


def test_a_totals_accessible_name(client_modules):
    assert run(client_modules, "[t.totalLabel('Hours','hours',12.4),t.totalLabel('Hours','hours',41.6,40,true),"
               "t.totalLabel('Hours','hours',40,40,false),t.totalLabel('Duties','duties',3,4)]") == [
        'Hours: 12 h', 'Hours: 42 h of 40 · over target', 'Hours: 40 h of 40', 'Duties: 3 of 4']


def test_partial_window_breach_marks_over_without_a_target_and_ignores_healthy_or_outside_parts(client_modules):
    rota = {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}
    part1 = quota(metric='duties', starts_on='2026-10-01', ends_on='2026-10-03', amount=1, actual=2, status='above_maximum')
    part2 = quota(metric='duties', starts_on='2026-10-03', ends_on='2026-10-08', amount=3, actual=0, status='met')
    healthy1 = {**part1, 'actual': 1, 'status': 'met'}
    next_week_breach = {**part1, 'starts_on': '2026-10-08', 'ends_on': '2026-10-10'}
    month_breach = quota(metric='duties', starts_on='2026-10-01', ends_on='2026-11-01', amount=4, actual=5, status='above_maximum')
    exact_healthy = quota(metric='duties', starts_on='2026-10-01', ends_on='2026-10-08', amount=6, actual=2, status='met')
    typed_breach = {**part1, 'assignment_type_ids': ['t1']}
    ignored_parts = [
        {**part1, 'comparison': 'minimum', 'status': 'below_minimum'},
        {**part1, 'status': 'excepted'},
        {**part1, 'status': 'unresolved'},
        {**part1, 'metric': 'workload_credit'},
        {**part1, 'starts_on': '2026-10-03', 'ends_on': '2026-10-03'},  # empty range
    ]
    above_target = {**part1, 'comparison': 'target', 'status': 'above_target'}
    expr = """i.cases.map(([rows,key])=>{
      const m=t.indexQuotas(rows,i.days,i.rota)('p1',key);
      return m?[m.row?m.row.amount:null,!!m.over,m.period]:null;
    })"""
    cases = [
        ([part1, part2], 'duties'),
        ([healthy1, part2], 'duties'),
        ([next_week_breach], 'duties'),
        ([month_breach], 'duties'),
        ([exact_healthy, part1], 'duties'),
        ([part1, exact_healthy], 'duties'),
        ([above_target], 'duties'),
        (ignored_parts, 'duties'),
        ([typed_breach], 'type:t1'),
        ([typed_breach], 'duties'),
    ]
    assert run(client_modules, expr, {'cases': cases, 'days': DAYS, 'rota': rota}) == [
        [None, True, ''],
        None,
        None,
        [4, False, '1–31 Oct 2026'],  # rota quota stays paired with its period, not hijacked as a view-part breach
        [None, True, ''],
        [None, True, ''],
        [None, True, ''],
        None,
        [None, True, ''],
        None,
    ]


def test_split_quota_fallback_scales_with_report_rows(client_modules):
    rows = [quota(policy_id='split', line_id=str(n), actual=0, amount=n, scope={'person_ids': ['p1']}) for n in (3, 5)]
    rows += [quota(policy_id='other', amount=8, actual=0, comparison='target')]
    got = run(client_modules, """(()=>{
      let reads=0;
      const rows=Array.from({length:200},(_,n)=>i.rows.map(r=>({...r,
        get person_id(){reads++;return 'p'+n;},scope:r.scope?{person_ids:['p'+n]}:{}}))).flat();
      const lookup=t.indexQuotas(rows,i.days,rows[0]),indexReads=reads;
      const amounts=Array.from({length:200},(_,n)=>lookup('p'+n,'hours')?.row?.amount);
      return [rows.length,indexReads,reads-indexReads,amounts];
    })()""", {'rows': rows, 'days': DAYS})
    count, index_reads, lookup_reads, amounts = got
    assert amounts == [8] * 200
    assert lookup_reads == 0
    assert index_reads <= 10 * count


def test_split_fallback_keeps_policy_order_measure_and_unsettled_limits(client_modules):
    common = quota(metric='duties', assignment_type_ids=['t1'], actual=4)
    split = [dict(common, actual=actual, policy_id='split', line_id=str(n), amount=n, scope={'person_ids': ['p1']})
             for n, actual in [(3, 2), (5, 4)]]
    targets = [dict(common, policy_id='targets', amount=n, comparison='target', status=status)
               for n, status in [(8, 'met'), (6, 'met'), (9, 'excepted'), (10, 'unresolved'), (11, 'met')]]
    minimum = dict(common, policy_id='floor', amount=2, comparison='minimum')
    other = dict(common, assignment_type_ids=['t2'], policy_id='other', amount=10)
    rota = dict(common, policy_id='month', amount=20, ends_on='2026-11-01')
    got = run(client_modules, """i.orders.map(order=>{
      const lookup=t.indexQuotas([...i.rows,...order],i.days,i.rota);
      return ['type:t1','type:t2'].map(key=>{
        const m=lookup('p1',key);
        return m?[m.row.amount,m.period,m.also]:null;
      });
    })""", {'rows': [*split, other, rota], 'orders': [targets + [minimum], [minimum] + targets, []], 'days': DAYS, 'rota': rota})
    assert got == [[[8, '', [11]], [10, '', []]], [[2, '', None], [10, '', []]], [None, [10, '', []]]]
