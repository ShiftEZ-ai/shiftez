"""maintenance: Insights › Fairness asks the server once per URL however often the page is rebuilt (a live update, the check
after it opens from kept replies, a restyle) while its slow reads are on their way or answered; only a change that can
alter them, or a sign-out, asks again (the real compiled fairness.ts and api.ts in Node, fetch stubbed)."""
import json
import subprocess

import pytest

from .test_client_autoschedule_live import GLOBALS
from .test_client_empty_picker_next_steps import run
from .test_client_fairness_footer import FAIRNESS_FOOTER_DOM, _run_node

DIST = '/api/fairness/distribution?starts_on=2026-10-01&ends_on=2026-11-01&metric=duties'
AIMED = '/api/fairness/distribution?starts_on=2026-10-01&ends_on=2026-11-01&goal_id=g1&workspace_id=w1'
GOALS = '/api/fairness/goals?starts_on=2026-10-01&ends_on=2026-11-01'


@pytest.mark.parametrize(('action', 'expected'), [
    ('detach', []),
    ('reset', []),
    ('detach-and-reset', []),
    ('period', ['/api/fairness/goals?starts_on=2026-08-01&ends_on=2026-12-01&workspace_id=w1']),
    ('month', ['/api/fairness/goals?starts_on=2025-11-01&ends_on=2026-12-01&workspace_id=w2']),
    ('fallback', ['/api/fairness/goals?starts_on=2025-11-01&ends_on=2026-12-01']),
])
def test_only_the_live_fairness_draw_continues_from_a_held_rota_lookup(client_modules, action, expected):
    api, fairness = ((client_modules / name).as_uri() for name in ('api.js', 'fairness.js'))
    got = _run_node(FAIRNESS_FOOTER_DOM + f"""
const api=await import({json.dumps(api)}),fx=await import({json.dumps(fairness)}),action={json.dumps(action)};
""" + r"""
globalThis.Date=class extends Date{constructor(...args){super(...(args.length?args:['2026-10-15T12:00:00Z']));}};
const pane=document.createElement('div'),home=Promise.withResolvers(),sent=[];
document.body.append(pane);
const oct={id:'w1',name:'October',starts_on:'2026-10-01',ends_on:'2026-11-01',status:'published'};
const nov={...oct,id:'w2',name:'November',starts_on:oct.ends_on,ends_on:'2026-12-01'};
globalThis.fetch=async path=>{
  sent.push(path);
  if(path.startsWith('/api/table-views'))return json({views:[]});
  if(path.startsWith('/api/home/rotas')){
    await home.promise;
    if(action==='fallback')return new Response(null,{status:400});
    return json({workspaces:[path.includes('start=2026-11-01')?nov:oct]});
  }
  if(path.startsWith('/api/fairness/goals'))return json({workspace:action==='month'?nov:oct,goals:[],score_trend:[]});
  if(path.startsWith('/api/fairness/distribution'))return json({people:[],unit:'duties',metric:'duties',basis:'reference'});
  return json({rows:[],cols:[],cells:[]});
};
await fx.fairnessPage(ctx,pane,{});
await settle();
if(action.includes('detach'))pane.remove();
if(action.includes('reset'))api.clearSessionState();
if(action==='month')pane.querySelector('[aria-label="Next month"]').click();
if(action==='period'){
  const input=pane.querySelector('[name=Period]');
  input.value='last_3_months';input.dispatchEvent(new Event('change'));
}
const before=sent.length,busy=()=>pane.querySelector('[data-section=distribution]').getAttribute('aria-busy');
const held=busy(),homes=sent.filter(p=>p.startsWith('/api/home/rotas')).length;
const premature=sent.filter(p=>p.startsWith('/api/fairness/goals'));
home.resolve();await settle();
console.log(JSON.stringify({held,homes,premature,after:sent.slice(before),busy:busy(),
  ready:pane.querySelector('.fx-page').dataset.ready==='true',failures}));
process.exit(0);
""")
    assert got['held'] == 'true'
    assert got['homes'] == (2 if action == 'month' else 1)
    assert got['premature'] == []
    assert got['after'] == expected
    assert got['ready'] is bool(expected)
    assert got['busy'] == (None if expected else 'true')
    assert got['failures'] == []


def test_a_rebuilt_insights_page_shares_each_read_until_a_change_can_alter_it(client_modules):
    api, fairness = ((client_modules/name).as_uri() for name in ('api.js', 'fairness.js'))
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "const sent=[];let answer;const slow=new Promise(r=>{answer=r;});"
        "globalThis.fetch=async p=>{sent.push(p);await slow;return new Response(JSON.stringify({people:[]}),{status:200});};"
        f"const api=await import({json.dumps(api)}),f=await import({json.dumps(fairness)});"
        f"const D={json.dumps(DIST)},G={json.dumps(GOALS)};const n=()=>sent.length;"
        # Three rebuilds while the first reads are still on their way: one request per URL.
        "const first=[f.fairnessRead(D),f.fairnessRead(G),f.fairnessRead(D),f.fairnessRead(D),f.fairnessRead(G)];"
        "const inFlight=n();answer();await Promise.all(first);"
        # Answered: a rebuild reads nothing.
        "await f.fairnessRead(D);await f.fairnessRead(G);const answered=n();"
        # A draft's change (and its auto-schedule job) moves only the reads that follow the rota in focus.
        "api.forgetReads(new Set(['workspace','jobs']));await f.fairnessRead(D);await f.fairnessRead(G);const draft=n();"
        # A publication (or anything unnamed) asks again for all of them.
        "api.forgetReads(new Set(['publication','workspace']));await f.fairnessRead(D);await f.fairnessRead(G);const published=n();"
        "api.forgetReads(null);await f.fairnessRead(D);const unnamed=n();"
        # Sign-out forgets them (api.ts onSessionReset).
        "api.clearSessionState();await f.fairnessRead(D);const signedOut=n();"
        # The unscoped goals lookup shares its answer and follows the same invalidation.
        "const U='/api/fairness/goals';await f.fairnessRead(U);await f.fairnessRead(U);const unscoped=n();"
        "api.forgetReads(new Set(['workspace']));await f.fairnessRead(U);const unscopedChanged=n();"
        "console.log(JSON.stringify({inFlight,answered,draft,published,unnamed,signedOut,"
        "goals:sent.filter(p=>p===G).length,dist:sent.filter(p=>p===D).length,unscoped,unscopedChanged}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {'inFlight': 2, 'answered': 2, 'draft': 3, 'published': 5, 'unnamed': 6, 'signedOut': 7,
                   'goals': 3, 'dist': 4, 'unscoped': 8, 'unscopedChanged': 9}


def test_a_goals_own_figures_follow_the_draft_they_count_as_its_card_does(client_modules):
    api, fairness = ((client_modules/name).as_uri() for name in ('api.js', 'fairness.js'))
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};const sent=[];"
        "globalThis.fetch=async p=>{sent.push(p);return new Response(JSON.stringify({people:[]}),{status:200});};"
        f"const api=await import({json.dumps(api)}),f=await import({json.dumps(fairness)});const A={json.dumps(AIMED)},D={json.dumps(DIST)};"
        "for(const p of [A,A,D])await f.fairnessRead(p);const kept=sent.length;"
        "api.forgetReads(new Set(['workspace']));await f.fairnessRead(A);await f.fairnessRead(D);"
        "console.log(JSON.stringify({kept,aimed:sent.filter(p=>p===A).length,guide:sent.filter(p=>p===D).length}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {'kept': 2, 'aimed': 2, 'guide': 1}


def test_fairness_month_year_and_unit_pluralization(client_modules):
    fairness = (client_modules / 'fairness.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        f"const f=await import({json.dumps(fairness)});"
        "console.log(JSON.stringify({"
        "jan:f.monthYear('2027-01'),oct:f.monthYear('2026-10'),"
        "d0:f.countUnit(0,'duties'),d1:f.countUnit(1,'duties'),d2:f.countUnit(2,'duties'),"
        "ot1:f.countUnit(1,'overtime duties'),ot3:f.countUnit(3,'overtime duties'),"
        "lt1:f.countUnit(1,'lead turns'),h1:f.countUnit(1,'h'),"
        "sup1:f.countUnit(1,'trainee sessions supervised'),"
        "pair1:f.countUnit(1,'sessions together'),"
        "wish1:f.countUnit(1,'preference points'),"
        "}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {
        'jan': 'Jan 2027', 'oct': 'Oct 2026',
        'd0': '0 duties', 'd1': '1 duty', 'd2': '2 duties',
        'ot1': '1 overtime duty', 'ot3': '3 overtime duties',
        'lt1': '1 lead turn', 'h1': '1 h',
        'sup1': '1 trainee session supervised',
        'pair1': '1 session together',
        'wish1': '1 preference point',
    }


def test_one_counted_month_compares_people_inline_and_keeps_session_actions(client_modules):
    got = run(client_modules, r"""
const {personLines}=await mod('fairness.js');
const rows=[{person_id:'a',name:'Person A',value:2.5,months:{'2026-10':2.5}},
            {person_id:'b',name:'Person B',value:5,months:{'2026-10':5}},
            {person_id:'c',name:'Person C',value:0,months:{}}];
const opened=[],draw=(people,months)=>personLines(people,months,'h','Hours',p=>opened.push(p.person_id));
const chart=draw(rows,['2026-09','2026-10','2026-11']),one=draw(rows.slice(0,1),['2026-10']);
await Promise.resolve();
const entries=chart.querySelectorAll('button');
entries[1].dispatchEvent(new Event('focus'));
entries[1].click();
one.querySelector('button').click();
console.log(JSON.stringify({
  month:chart.querySelector('.fx-month')?.textContent,
  rows:chart.querySelectorAll('.fx-series').map(g=>[g.querySelector('.truncate')?.textContent,
    g.querySelector('.fx-val')?.textContent,g.querySelector('line')?.getAttribute('x2')]),
  highlighted:chart.querySelector('.fx-series.on')?.getAttribute('data-person'),
  action:entries[1].getAttribute('aria-label'),opened,one:one.textContent,charts:one.querySelectorAll('svg').length,
}));""")
    assert got == {
        'month': 'Oct 2026',
        'rows': [['Person A', '2.5', '50%'], ['Person B', '5', '100%'], ['Person C', '0', '0%']],
        'highlighted': 'b', 'action': 'Person B, 5: 5 h in Oct 2026. Show sessions', 'opened': ['b', 'a'],
        'one': 'Person A · Oct 2026 · 2.5 h', 'charts': 0,
    }


def test_two_counted_months_keep_person_lines_points_and_ticks(client_modules):
    got = run(client_modules, r"""
const {personLines}=await mod('fairness.js');
const chart=personLines([{person_id:'a',name:'Person A',value:3,months:{'2026-12':1,'2027-01':2}}],
  ['2026-12','2027-01'],'duties','Duties',()=>{});
const series=chart.querySelector('.fx-series');
console.log(JSON.stringify({
  points:series.querySelector('polyline').getAttribute('points').split(' ').length,
  titles:series.querySelectorAll('title').map(n=>n.textContent),
  ticks:chart.querySelectorAll('.fx-tick').slice(-2).map(n=>n.textContent),
}));""")
    assert got == {'points': 2, 'titles': ['Person A, Dec 2026: 1 duty', 'Person A, Jan 2027: 2 duties'],
                   'ticks': ['Dec', 'Jan 27']}


def test_balance_goal_labels_distinguish_scope_measure_period_without_ordinals(client_modules):
    """D-096: colliding Balance goals are named by their differing scope, measure, or period in plain wording, and
    truly identical duplicates fall back to version, added date, or short ID rather than bare (1)/(2) ordinals."""
    fairness = (client_modules / 'fairness.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        f"const f=await import({json.dumps(fairness)});"
        "const names={service_ids:{s1:'Clinic Alpha',s2:'Clinic Beta'},"
        "assignment_type_ids:{t1:'Day duty',t2:'Night duty'},"
        "location_ids:{l1:'North wing',l2:'South wing'},"
        "category_ids:{c1:'Group A',c2:'Group B'},"
        "date_set_ids:{ds1:'Public holidays',ds2:'Clinic closures'}};"
        "const lookup=(field,val)=>names[field]?.[val]||val;"
        "const labelsOf=list=>{const map=f.goalLabels(list,lookup,'UTC');return list.map(g=>map.get(g));};"
        "const optionsOf=list=>{const map=f.goalLabels(list,lookup,'UTC');return list.map(g=>f.goalOptionLabel(g,map.get(g),list));};"
        "const base={name:'Fair share',audience_label:'Everyone',metric:'duties',unit:'duties',aim:'equal_share',"
        "period:'month',period_start:'2026-10-01',period_end:'2026-11-01',share_by:'available_days',comparison:'within_group',strength:'medium'};"
        "const cases={"
        # Scope: audience, count_bucket (clinic/duty type/location/weekday), flat where/when fields, pairing.
        "audience:labelsOf([{...base,audience_label:'Group A'},{...base,audience_label:'Group B'}]),"
        "bucketClinic:labelsOf([{...base,count_bucket:[['0:service_ids','s1']]},{...base,count_bucket:[['0:service_ids','s2']]}]),"
        "bucketDuty:labelsOf([{...base,count_bucket:[['0:assignment_type_ids','t1']]},{...base,count_bucket:[['0:assignment_type_ids','t2']]}]),"
        "bucketLocationWeekday:labelsOf([{...base,count_bucket:[['0:location_ids','l1'],['1:weekday','0']]},"
        "{...base,count_bucket:[['0:location_ids','l2'],['1:weekday','4']]}]),"
        "whereScope:labelsOf([{...base,assignment_type_ids:['t1'],location_ids:['l1']},"
        "{...base,assignment_type_ids:['t2'],location_ids:['l1']}]),"
        "whereTree:labelsOf([{...base,where:{match:'all',conditions:[{field:'service_ids',op:'any',values:['s1']}]}},"
        "{...base,where:{match:'all',conditions:[{field:'service_ids',op:'any',values:['s2']}]}}]),"
        "whenWeekday:labelsOf([{...base,weekdays:['0']},{...base,weekdays:['4']}]),"
        "whenTime:labelsOf([{...base,start_time:'08:00',end_time:'16:00'},{...base,start_time:'16:00',end_time:'00:00'}]),"
        "pairing:labelsOf([{...base,metric:'pair_exposure',pairing:'present'},{...base,metric:'pair_exposure',pairing:'supervised'}]),"
        # Measure: metric + Compare-with dedup, unit, aim/target, share_by, comparison, distribution, strength.
        "metric:labelsOf([{...base,metric:'duties'},{...base,metric:'hours'},{...base,metric:'weekends'}]),"
        "metricOptions:optionsOf([{...base,metric:'duties'},{...base,metric:'hours'}]),"
        "unit:labelsOf([{...base,name:'Department workload',metric:'workload',unit:'duties'},"
        "{...base,name:'Department workload',metric:'workload',unit:'h'}]),"
        "aim:labelsOf([{...base,aim:'equal_share'},{...base,aim:'target',amount:4},{...base,aim:'max_min'}]),"
        "targetAmount:labelsOf([{...base,aim:'target',people:[{expected:4}]},{...base,aim:'target',people:[{expected:6}]}]),"
        "shareBy:labelsOf([{...base,share_by:'available_days'},{...base,share_by:'equal'}]),"
        "comparison:labelsOf([{...base,comparison:'within_group'},{...base,comparison:'pooled'}]),"
        "distribution:labelsOf([{...base,distribution:'people'},{...base,distribution:'period_spread',distribution_period:'week'},"
        "{...base,distribution:'period_spread',distribution_period:'rota'}]),"
        "strength:labelsOf([{...base,strength:'high'},{...base,strength:'low'}]),"
        # Period: cadence, rolling days, date windows (including repeated trailing word dedup).
        "periodCadence:labelsOf([{...base,period:'month'},{...base,period:'quarter'},{...base,period:'year'}]),"
        "rollingDays:labelsOf([{...base,period:'rolling',period_days:28},{...base,period:'rolling',period_days:90}]),"
        "history:labelsOf([{...base,period:'all_history'},{...base,period:'since'},"
        "{...base,period:'since',starts_on:'2026-09-01'},{...base,period:'since',period_label:'From onboarding'}]),"
        "nested:labelsOf([{name:base.name,rule:{period:'since',starts_on:'2026-09-01'}},"
        "{name:base.name,definition:{rule:{period:'custom',starts_on:'2026-12-01',ends_on:'2027-01-01'}}},"
        "{name:base.name,period:'since'},{name:base.name,period:'rolling',period_months:1}]),"
        "periodDates:labelsOf([{...base,name:'Weekly clinical target target',starts_on:'2026-10-04',ends_on:'2026-10-11'},"
        "{...base,name:'Weekly clinical target target',starts_on:'2026-10-11',ends_on:'2026-10-18'}]),"
        # Identical / versioned / provenance edge cases: never bare (1)/(2).
        "version:labelsOf([{...base,version:1},{...base,version:2}]),"
        "createdDate:labelsOf([{...base,created_at:'2026-10-01T08:00:00Z'},{...base,created_at:'2026-10-15T08:00:00Z'}]),"
        "createdTime:labelsOf([{...base,created_at:'2026-10-01T08:00:00Z'},{...base,created_at:'2026-10-01T14:30:00Z'}]),"
        "shortId:labelsOf([{...base,policy_id:'pol-1',goal_id:'g0',line:0},{...base,policy_id:'pol-1',goal_id:'g2',line:2}]),"
        "longId:labelsOf([{...base,policy_id:'pol-1',goal_id:'pol-1:a1b2c3d4e5f67890:apply:m'},"
        "{...base,policy_id:'pol-1',goal_id:'pol-1:9f8e7d6c5b4a3210:apply:m'}]),"
        "trueDuplicate:labelsOf([{...base},{...base}]),"
        "};"
        "const frozen=Object.freeze({...base,count_bucket:[['0:service_ids','s1']]});"
        "f.goalLabels([frozen,{...base,count_bucket:[['0:service_ids','s2']]}],lookup,'UTC');"
        "console.log(JSON.stringify(cases));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got['audience'] == ['Group A · Duties', 'Group B · Duties']
    assert got['bucketClinic'] == ['Fair share · Clinic Alpha', 'Fair share · Clinic Beta']
    assert got['bucketDuty'] == ['Fair share · Day duty', 'Fair share · Night duty']
    assert got['bucketLocationWeekday'] == ['Fair share · North wing · Monday', 'Fair share · South wing · Friday']
    assert got['whereScope'] == ['Fair share · Day duty', 'Fair share · Night duty']
    assert got['whereTree'] == ['Fair share · Clinic Alpha', 'Fair share · Clinic Beta']
    assert got['whenWeekday'] == ['Fair share · Monday', 'Fair share · Friday']
    assert got['whenTime'] == ['Fair share · 08:00–16:00', 'Fair share · 16:00–00:00']
    assert got['pairing'] == ['Fair share · On the same session', 'Fair share · Named supervisor']
    assert got['metric'] == ['Fair share · Duties', 'Fair share · Hours', 'Fair share · Weekends worked']
    assert got['metricOptions'] == ['Fair share · Duties', 'Fair share · Hours']
    assert got['unit'] == ['Department workload · Duties', 'Department workload · Hours']
    assert got['aim'] == ['Fair share · Equal share', 'Fair share · Target 4 duties', 'Fair share · Lift lowest share']
    assert got['targetAmount'] == ['Fair share · Target 4 duties', 'Fair share · Target 6 duties']
    assert got['shareBy'] == ['Fair share · Shared by days each person is available', 'Fair share · Shared equally']
    assert got['comparison'] == ['Fair share · Each group on its own', 'Fair share · Pool these groups together']
    assert got['distribution'] == ['Fair share · Across people', 'Fair share · Spread by week', 'Fair share · Spread across the rota']
    assert got['strength'] == ['Fair share · Advisory · high', 'Fair share · Advisory · low']
    assert got['periodCadence'] == ['Fair share · Calendar month', 'Fair share · Quarter', 'Fair share · Year']
    assert got['rollingDays'] == ['Fair share · Last 28 days', 'Fair share · Last 90 days']
    assert got['history'] == ['Fair share · All history', 'Fair share · Since 1 Oct 2026',
                              'Fair share · Since 1 Sep 2026', 'Fair share · From onboarding']
    assert got['nested'] == ['Fair share · Since 1 Sep 2026', 'Fair share · 1 Dec 2026 – 31 Dec 2026',
                             'Fair share · Since a date', 'Fair share · Last month']
    assert got['periodDates'] == [
        'Weekly clinical target · 4 Oct 2026 – 10 Oct 2026',
        'Weekly clinical target · 11 Oct 2026 – 17 Oct 2026',
    ]
    assert got['version'] == ['Fair share · Version 1', 'Fair share · Version 2']
    assert got['createdDate'] == ['Fair share · Added 1 Oct 2026', 'Fair share · Added 15 Oct 2026']
    assert got['createdTime'] == ['Fair share · Added 1 Oct 2026, 08:00', 'Fair share · Added 1 Oct 2026, 14:30']
    assert got['shortId'] == ['Fair share · ID g0', 'Fair share · ID g2']
    assert got['longId'] == ['Fair share · ID a1b2c3d4', 'Fair share · ID 9f8e7d6c']
    assert got['trueDuplicate'] == ['Fair share', 'Fair share']
    # No case ever falls back to bare (1)/(2) ordinals or raw "line N" text.
    for key, values in got.items():
        for label in values:
            assert not label.endswith('(1)') and not label.endswith('(2)'), (key, values)
            assert 'line 0' not in label.lower() and 'line 2' not in label.lower(), (key, values)
        if key != 'trueDuplicate':
            assert len(values) == len(set(values)), (key, values)
