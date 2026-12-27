"""Both Fair share editors keep a ranked fair turns rule exactly (issue 3851): the rule form's goal builder and the
rule catalogue's settings panel show the same ordered tiers, turn period and history, and save the same values."""
import json
import subprocess

import pytest

from packages.contracts.schemas import RANKED_TURNS, PolicyDefinition
from tests.test_client_hotfix_rule_forms import _run_node
from tests.test_client_shared_form_controls import HARNESS


def tier(*people):
    return {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': list(people)}]}


PEOPLE = ['00000000-0000-4000-8000-00000000000%d' % n for n in range(1, 4)]
SERVICE = '00000000-0000-4000-8000-0000000000aa'
RULE = {'metric': 'duties', 'service_ids': [SERVICE], 'aim': RANKED_TURNS, 'turn_period': 'week',
        'history_length': 28, 'history_unit': 'days', 'tiers': [tier(PEOPLE[0]), tier(PEOPLE[1]), tier(PEOPLE[2])]}
SETUP = r"""
const b=await import(MODULE('balance_goal.js')),c=await import(MODULE('conditions.js')),d=await import(MODULE('dom.js'));
d.setWeekStart(0,'UTC');
const fields=[{key:'person_ids',label:'People',group:'Who',choices:p.people.map((value,i)=>({value,label:'Person '+(i+1)}))}];
const named=(root,label)=>root.querySelectorAll('button').find(x=>x.getAttribute('aria-label')===label);
const labels=root=>[...root.querySelectorAll('button'),...root.querySelectorAll('div')].map(x=>x.getAttribute('aria-label')).filter(Boolean);
"""


def run(client_modules, body, payload):
    script = (HARNESS + 'const p=JSON.parse(process.argv[1]);const MODULE=f=>%s+f;' % json.dumps(client_modules.as_uri() + '/')
              + SETUP + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)],
                         capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def saved(rule):
    """The rule the server stores for what an editor sends."""
    return PolicyDefinition.model_validate({'severity': 'mandatory', 'rule': {'kind': 'balance_goal', **rule}}).model_dump(
        mode='json')['rule']


FORM = r"""
// The share filter asks for the date words (GET /api/conditions/catalogue).
globalThis.fetch=async()=>{const body={tokens:[]};return {ok:true,status:200,headers:new Map([['content-type','application/json']]),json:async()=>body,text:async()=>JSON.stringify(body)};};
const build=(rule,ranked)=>b.goalBuilder(rule,{types:[],services:[{value:p.service,label:'Clinic'}],partners:fields},
  d.select('Strength',[{value:'medium',label:'Medium'}],'medium').input,()=>({wrap:d.el('div'),read:()=>[]}),undefined,
  ranked?{fields,weekStart:0,today:'2026-10-14'}:undefined);
"""


def test_the_rule_form_round_trips_the_rule_and_moves_a_tier_by_name(client_modules):
    got = run(client_modules, FORM + r"""
const g=build(p.rule,true);document.body.append(g.root);
const before=g.read(),names=labels(g.root),text=g.root.textContent;
named(g.root,'Move tier 2 up').click();
const after=g.read(),said=g.root.querySelectorAll('p').map(x=>x.textContent).find(t=>/is now tier/.test(t));
const measure=root=>{const s=root.querySelectorAll('select').find(x=>x.querySelectorAll('option').some(o=>o.value==='pair_exposure'));
  return {label:s.parentNode.querySelector('label').textContent,words:Object.fromEntries(s.querySelectorAll('option').map(o=>[o.value,o.textContent]))};};
const strict=measure(g.root),weighted=measure(build({metric:'duties',aim:'equal_share'},true).root);
const offered=build({...p.rule,aim:'equal_share',tiers:[]},true).root.querySelectorAll('option').map(o=>o.value);
const off=build({metric:'duties',aim:'equal_share'},false).root.querySelectorAll('option').map(o=>o.value);
console.log(JSON.stringify({strict,weighted,before,after,names,text,said,ranked:g.ranked(),offered:offered.includes(b.RANKED_TURNS),off:off.includes(b.RANKED_TURNS)}));
""", {'rule': RULE, 'people': PEOPLE, 'service': SERVICE})
    assert saved({k: v for k, v in got['before'].items() if k != 'kind'}) == saved(RULE)
    assert saved({k: v for k, v in got['after'].items() if k != 'kind'}) == saved(
        {**RULE, 'tiers': [RULE['tiers'][1], RULE['tiers'][0], RULE['tiers'][2]]})
    assert {'Tier 1 eligibility', 'Tier 2 eligibility', 'Tier 3 eligibility', 'Move tier 2 up', 'Move tier 3 up'} <= set(got['names'])
    assert 'Move tier 1 up' not in got['names'] and got['said'] == 'Tier 2 is now tier 1.'
    assert 'Strict order · Fewest turns first within each tier' in got['text']
    assert 'Turn period · 12–18 October' in got['text'] and 'History · 14 September–11 October' in got['text']
    assert got['strict']['label'].startswith('Count turns by') and got['weighted']['label'].startswith('Count')
    assert (got['strict']['words']['pair_exposure'], got['strict']['words']['duties']) == ('Named supervisor', 'Service group')
    assert not got['weighted']['label'].startswith('Count turns by') and got['weighted']['words']['duties'] != 'Service group'
    assert got['ranked'] and got['offered'] and not got['off']  # offered only where this version may save it


CATALOGUE = r"""
const rc=await import(MODULE('rule_catalogue.js')),g=await import(MODULE('generated_tables.js'));
globalThis.fetch=async()=>{const body={definition_schema:p.schema};return {ok:true,status:200,headers:new Map([['content-type','application/json']]),json:async()=>body,text:async()=>JSON.stringify(body)};};
const ctx={permits:()=>true,me:{candidate_tier_writes:p.writes,supervision_writes:true,overtime_line_limit_writes:true,organisation:{week_start:0},catalogue_version:2},
  catalogues:{people:p.people.map((id,i)=>({id,display_name:'Person '+(i+1)})),services:[{id:p.service,name:'Clinic'}],assignment_types:[],categories:[],locations:[],tags:[],capabilities:[]}};
const entry=g.RULE_CATALOGUE_V2.find(e=>e.id==='fair_share'),anchor=d.button('Settings',()=>{});document.body.append(anchor);
let kept=null;
await rc.settingsPopover(ctx,entry,anchor,{balance_goal:p.rule},true,v=>{kept=v;});
const root=document.body,names=labels(root),text=root.textContent;
if(p.move)named(root,'Move tier 2 up').click();
let offered=null;
if(p.measure){
  const s=root.querySelectorAll('select').find(x=>x.querySelectorAll('option').some(o=>o.value==='pair_exposure'));
  offered=s.querySelectorAll('option').filter(o=>o.value&&!o.disabled).map(o=>o.value);
  // Another measure forced past the closed options, as an older browser or a script could.
  s.value=p.measure;s.dispatchEvent(new Event('change',{bubbles:true}));await new Promise(r=>setTimeout(r,20));
}
const keep=root.querySelectorAll('button').find(x=>/^Keep/.test(x.textContent));keep.click();
await new Promise(r=>setTimeout(r,20));
console.log(JSON.stringify({kept,names,text,offered}));process.exit(0);
"""


@pytest.mark.parametrize('move,writes', [(False, True), (True, True), (False, False)])
def test_the_catalogue_settings_round_trip_the_same_rule(client_modules, move, writes):
    schema = PolicyDefinition.model_json_schema()
    got = run(client_modules, CATALOGUE, {'rule': RULE, 'people': PEOPLE, 'service': SERVICE, 'schema': schema,
                                          'move': move, 'writes': writes})
    tiers = [RULE['tiers'][1], RULE['tiers'][0], RULE['tiers'][2]] if move else RULE['tiers']
    kept = {k: v for k, v in got['kept']['balance_goal'].items() if v is not None}
    assert saved(kept) == saved({**RULE, 'tiers': tiers})
    if writes:
        assert all(words in got['text'] for words in ('Count turns by', 'Named supervisor', 'Service group'))
        assert {'Tier 1 eligibility', 'Tier 3 eligibility', 'Move tier 2 up'} <= set(got['names'])
    else:
        assert 'Move tier 2 up' not in got['names'] and 'Read-only in this version' in got['text']


@pytest.mark.parametrize('measure', ['weekends', 'hours'])
def test_changing_the_measure_never_swaps_the_strict_order_for_an_advisory_aim(client_modules, measure):
    """Issue 3851: "Changing a measure must never silently substitute an advisory aim." The catalogue's measure picker
    closes what a strict order cannot count; a measure forced past that keeps the aim, and the server refuses the pair."""
    from pydantic import ValidationError
    got = run(client_modules, CATALOGUE, {'rule': RULE, 'people': PEOPLE, 'service': SERVICE, 'writes': True,
                                          'schema': PolicyDefinition.model_json_schema(), 'measure': measure})
    assert sorted(got['offered']) == ['duties', 'pair_exposure']
    kept = {k: v for k, v in got['kept']['balance_goal'].items() if v is not None}
    assert kept['aim'] == RANKED_TURNS and kept['tiers'] == RULE['tiers'] and kept['metric'] == measure
    with pytest.raises(ValidationError, match='Count ranked fair turns by'):
        saved(kept)


def test_leaving_the_strict_order_never_leaves_a_share_cap_mandatory_by_itself(client_modules):
    """The strict order is always mandatory and has no strength; a maximum share may be mandatory, but only when chosen."""
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
globalThis.fetch=path=>Promise.resolve(json(String(path).includes('/api/policies/capabilities')
  ?{rule_kinds:ALL_KINDS_JSON,always_mandatory_kinds:['minimum_cover','min_rest']}:{workspaces:[]}));
const f=await import(FORMS_URI);
const c={...ctx,me:{...ctx.me,candidate_tier_writes:true}};
await f.policyForm(c,'',{kind:'balance_goal',severity:'mandatory',starts_on:'2026-10-01',rule:{
  kind:'balance_goal',metric:'duties',aim:'equal_share',distribution:'share',share_bound:'maximum',target_share:0.5,period:'rota',
  within:{match:'all',conditions:[{field:'service_ids',op:'any',values:['svc-virtual']}]}}});
await settle();
const dlg=[...document.querySelectorAll('dialog')].at(-1),pick=name=>dlg.querySelectorAll('select').find(s=>s.attrs.name===name);
const now=()=>({severity:pick('Classification').value,severityFixed:!!pick('Classification').disabled});
const set=async(name,value)=>{pick(name).value=value;pick(name).dispatchEvent(new Event('change',{bubbles:true}));await settle();return now();};
const start=now(),ranked=await set('Aiming for','tiered_turns'),back=await set('Aiming for','equal_share');
await set('Share out','share');const cap=await set('Share bound','maximum');
console.log(JSON.stringify({start,ranked,back,cap,failures}));process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['start'] == {'severity': 'mandatory', 'severityFixed': False}
    assert got['ranked'] == {'severity': 'mandatory', 'severityFixed': True}
    assert got['back'] == {'severity': 'advisory', 'severityFixed': True}
    assert got['cap'] == {'severity': 'advisory', 'severityFixed': False}
