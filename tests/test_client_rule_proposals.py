"""Changes made on Rules and on a person's Quotas & offers, from the screen to the record, without a browser: the compiled
client in Node draws what the API answered, a person's presses make it send a command, and the API takes that command."""
import json

import pytest

from .test_browser_rule_catalogue import flag
from .test_client_reach_list_repaint import CLONE
from .test_client_read_recovery import run
from .test_rule_catalogue_api import approve, line, propose
from .test_scheduling_facts_api import decide, workload

SCREEN = CLONE + r"""
import {writeFileSync} from 'node:fs';
ctx.me.catalogue_version=2;ctx.me.supervision_writes=true;dom.setWeekStart(0,'Etc/GMT-2');
const sent=[],toasts=()=>document.querySelectorAll('.toast');
let refuse=null;
globalThis.fetch=async(path,options={})=>{
  if(options.method==='POST'){const body=JSON.parse(options.body);sent.push({path,body});
    if(path.endsWith('/check'))return json(given.check||{duplicates:[],overlaps:[],warnings:[],issues:[],lines:[],line_replaces:{}});
    return refuse?new Response(JSON.stringify({error:refuse}),{status:403,headers:{'content-type':'application/json'}}):json({record:{},fact:{}});}
  for(const [part,answer] of Object.entries(given.reads||{}))if(path.includes(part))return json(answer);
  return json({workspaces:[],views:[],settings:{}});};
const press=async(root,words)=>{const found=root.querySelectorAll('button').filter(b=>(b.getAttribute('aria-label')||b.textContent)===words);
  assert.equal(found.length,1,words+': '+root.querySelectorAll('button').map(b=>b.getAttribute('aria-label')||b.textContent).join(' | '));
  assert.ok(!found[0].disabled&&found[0].getAttribute('aria-disabled')!=='true',words+' is off');found[0].click();await settle();};
const fill=(root,label,value)=>{const field=root.querySelectorAll('input,textarea,select').find(n=>(n.getAttribute('aria-label')||n.getAttribute('name')||'')===label);
  assert.ok(field,label+': '+root.querySelectorAll('input,textarea,select').map(n=>n.getAttribute('aria-label')||n.getAttribute('name')).join(' | '));
  field.value=value;for(const type of ['input','change'])field.dispatchEvent(new Event(type,{bubbles:true}));return field;};
const dialog=()=>document.querySelectorAll('dialog').at(-1);
const submit=async words=>{const d=dialog(),b=d.querySelectorAll('button').find(b=>b.textContent===words);
  assert.ok(b&&!b.disabled,words+': '+d.textContent);d.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();};
// A command leaves once its body is hashed (api.ts bodyId), which another thread does in its own time: wait for it.
const commands=async()=>{
  const found=()=>sent.filter(s=>s.path==='/api/commands').map(s=>s.body),end=performance.now()+15000;
  while(!found().length){assert.ok(performance.now()<end,'No command was sent: '+document.body.textContent);await new Promise(r=>setImmediate(r));}
  await settle();return found();};
"""


@pytest.fixture
def screen(client_modules, tmp_path):
    """Run one case in Node; what it hands to `done()` comes back."""
    def show(case, role, **given):
        answer, asked = tmp_path / 'answer.json', tmp_path / 'given.json'
        asked.write_text(json.dumps(given))  # a whole Rules list does not fit a command line
        run(client_modules, f"const given=JSON.parse((await import('node:fs')).readFileSync({json.dumps(str(asked))},'utf8'));ctx.me.roles=[{json.dumps(role)}];"
            f"const done=value=>writeFileSync({json.dumps(str(answer))},JSON.stringify(value));" + SCREEN + case)
        return json.loads(answer.read_text())
    return show


FACTS = r"""
const {personFacts}=await mod('person_facts.js');
await personFacts(ctx,given.person,main,()=>{});
"""


def test_a_personal_target_keeps_the_goals_scope_period_and_strength(screen, h):
    """The form asks only for the amount; the record names the goal and carries no scope or period of its own."""
    flag(h, legacy=False)
    goal = h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'target', 'amount': 10}, severity='advisory')
    person = h.seed['people'][1]
    read = f'/api/people/{person}/scheduling-facts'
    command = screen(FACTS + r"""
await press(main,'Add a personal target');await submit('Continue');
const form=dialog();
assert.match(form.textContent,/Scope, period and strength come from the approved Fair-share goal\./);
assert.equal(form.querySelectorAll('.cond-root').length,0);assert.ok(!form.querySelectorAll('label').some(l=>l.textContent==='Measure'));
fill(form,'Target','7');fill(form,'Reason','Personal share this term');await submit('Propose');
done(await commands());
""", 'coordinator', person={'id': person}, reads={'/scheduling-facts': h.get('coordinator', read)})
    [command] = command
    decide(h, h.command('coordinator', command['kind'], command['payload'])['fact'])
    [target] = h.get('auditor', read)['active']
    assert target['kind'] == 'target' and target['data']['goal_ref']['policy_id'] == goal['id']
    assert target['data']['line']['numbers']['target'] == {'value': 7, 'level': 'medium'}
    assert target['data']['line'].get('where') is None and target['data']['line'].get('period') is None


def test_a_refused_approval_of_a_personal_quota_says_why(screen, h):
    """The proposer's other sign-in may open Approve; the API refuses it, the screen says so, and the quota still waits."""
    flag(h, legacy=False)
    person = h.seed['people'][0]
    waiting = h.command('coordinator', 'person.workload.propose', workload(h))['fact']
    read = f'/api/people/{person}/scheduling-facts'
    said = screen(FACTS + r"""
const approve=main.querySelectorAll('button').find(b=>/^Approve /.test(b.getAttribute('aria-label')||''));
assert.ok(approve,main.textContent);approve.click();await settle();
refuse={code:'SELF_APPROVAL',message:'Another person must approve this.'};
fill(dialog(),'Reason','Another login of the same person');await press(dialog(),'Approve');
const said=await commands(),shown=document.querySelectorAll('.toast.error').map(t=>t.textContent);
done({commands:said,shown,open:!!document.querySelector('dialog')});
""", 'approver', person={'id': person}, reads={'/scheduling-facts': h.get('approver', read)})
    [command] = said['commands']
    assert (command['kind'], command['target_id'], command['expected_revision']) == (
        'person.workload.activate', waiting['id'], waiting['revision'])
    [shown] = said['shown']
    assert 'Another person must approve this.' in shown and said['open']


LINE = r"""
const {ruleCataloguePage}=await mod('rule_catalogue.js');
const page=async parts=>{main.replaceChildren();await ruleCataloguePage(ctx,main,{parts,openTag(){},navigate(){}});await settle();};
const panel=()=>document.querySelector('.rc-line-panel'),settings=()=>document.querySelector('.rc-settings');
const own=label=>{const row=settings().querySelectorAll('.rc-line-setting').find(r=>r.textContent.includes(label));assert.ok(row,settings().textContent);return row;};
const proposeOne=async why=>{await press(panel(),'Keep change');await press(panel(),'Close panel');await press(document,'Propose 1 change');
  fill(dialog(),'Reason',why);await submit('Propose');};
"""


def rule_reads(h, entry, line_id=None, role='coordinator'):
    query = '&line_id=' + line_id if line_id else ''
    return {f'/catalogue/{entry}/detail': h.get(role, f'/api/rules/catalogue/{entry}/detail?version=2{query}'),
            '/api/policies/capabilities': h.get(role, '/api/policies/capabilities')}


def entry(h, name):
    return next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2&include_hidden=true')['entries'] if e['id'] == name)


def test_a_lead_priority_for_preferred_people_is_proposed(screen, h):
    flag(h, legacy=False)
    first = line(numbers={'priority': {'value': 1, 'level': 'medium'}})
    approve(h, propose(h, 'preferences', [first], catalogue_version=2)['record'])
    [command] = screen(LINE + r"""
await page(['preferences',given.line]);
fill(panel(),'Lead priority','8');await proposeOne('Prefer a qualified lead');
done(await commands());
""", 'coordinator', line=first['id'], reads=rule_reads(h, 'preferences', first['id']))
    h.command('coordinator', command['kind'], command['payload'])
    [saved] = entry(h, 'preferences')['proposed']['definition']['rule']['lines']
    assert saved['id'] == first['id'] and saved['numbers']['lead_priority'] == {'value': 8, 'level': 'medium'}
    assert saved['numbers']['priority'] == {'value': 1, 'level': 'medium'}


def test_a_strict_weekly_round_group_is_proposed_approved_and_shown_again(screen, h, monkeypatch):
    from packages.contracts import schemas
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', True)
    flag(h, legacy=False)
    first = line(numbers={'session_priority': {'value': 10, 'level': 'mandatory'}})
    approve(h, propose(h, 'allocation_order', [first], catalogue_version=2)['record'])
    label = 'Strict weekly round group'
    [command] = screen(LINE + r"""
await page(['allocation_order',given.line]);
await press(panel(),'Edit…');await press(own(given.label),'Own value');
fill(settings(),given.label,'2');await press(settings(),'Keep');assert.ok(!settings());
await proposeOne('Share first places across the week');
done(await commands());
""", 'coordinator', line=first['id'], label=label, reads=rule_reads(h, 'allocation_order', first['id']))
    approve(h, h.command('coordinator', command['kind'], command['payload'])['record'])
    assert entry(h, 'allocation_order')['rule']['definition']['rule']['lines'][0]['settings'] == {
        'allocation_preference': {'strict_weekly_group': 2}}
    shown = screen(LINE + r"""
await page(['allocation_order',given.line]);await press(panel(),'Edit…');
done(own(given.label).querySelector('input[type=number]').value);
""", 'coordinator', line=first['id'], label=label, reads=rule_reads(h, 'allocation_order', first['id']))
    assert str(shown) == '2'


def test_spread_settings_offer_each_session_and_calendar_week(screen, h):
    """What the scope then means is proven in test_calendar_week_spread_proposal_with_tags_evaluates_and_generates."""
    flag(h, legacy=False)
    approve(h, propose(h, 'spread_evenly', [line(numbers={'max': {'value': 1, 'level': 'mandatory'}})], catalogue_version=2,
                       settings={'spread_evenly': {'within': 'session'}})['record'])
    checked = screen(LINE + r"""
await page(['spread_evenly']);await press(main,'Settings');
const within=settings().querySelectorAll('select').find(s=>s.querySelectorAll('option').some(o=>o.textContent==='Each session and calendar week'));
assert.ok(within,settings().textContent);assert.equal(within.value,'session');
change(within,within.querySelectorAll('option').find(o=>o.textContent==='Each session and calendar week').value);
await press(settings(),'Keep');await tick(300);assert.ok(!settings());
done(sent.filter(s=>s.path.endsWith('/spread_evenly/check')).at(-1).body);
""", 'coordinator', reads=rule_reads(h, 'spread_evenly'))
    assert checked['settings']['spread_evenly']['within'] == 'calendar_week'
    reply = h.client('coordinator').post('/api/rules/catalogue/spread_evenly/check', json=checked)
    assert reply.status_code == 200 and not reply.json()['issues'], reply.text


def test_the_rules_list_counts_the_same_rules_on_its_view_button_and_in_its_footer(screen, h):
    """RU-03: a rule waiting for approval is listed, not in force; the footer says how many are."""
    flag(h, legacy=False)
    approve(h, propose(h, 'duty_spacing', [line(numbers={'min': {'value': 11, 'level': 'mandatory'}})], catalogue_version=2)['record'])
    propose(h, 'workload_limit', [line(numbers={'max': {'value': 5, 'level': 'mandatory'}}, measure='duties',
                                       period={'kind': 'calendar_week'})], catalogue_version=2)
    got = screen(LINE + r"""
await page([]);
const count=main.querySelector('.dt-count').textContent,total=main.querySelector('.footer-total').textContent;
main.querySelector('button.dt-saved').click();await settle();
done({count,total,views:document.querySelectorAll('[role=menuitemradio]').map(b=>b.textContent)});
""", 'coordinator', reads={'/api/rules/catalogue?': h.get('coordinator', '/api/rules/catalogue?version=2&include_hidden=true')})
    # The department's own Fair share is in force too: three listed, two in force.
    assert got['count'] == '3 rules' and got['total'].startswith('2 in force · '), got
    [everything] = [words for words in got['views'] if words.startswith('All rules')]
    assert everything.endswith('3'), got


def test_declining_the_simplification_keeps_the_rules_and_a_history_record(screen, h):
    flag(h, legacy=False)
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    h.policy({'kind': 'min_rest', 'hours': 11})
    rules = lambda: sorted((p['id'], p['revision'], p['definition']['rule']['kind']) for p in h.get('admin', '/api/policies?status=active')['policies'])
    before = rules()
    plan = h.get('coordinator', '/api/rules/catalogue/migration?version=2&proof=true')
    record = h.command('coordinator', 'rule.migrate_to_catalogue', {
        'version': 2, 'plan_hash': plan['plan_hash'], 'reason': 'Synthetic complete proposal'})['record']
    many = '/api/rules/catalogue/conversions'
    got = screen(r"""
const {simplifyPanel}=await mod('rule_simplify.js');let drawn=0;
simplifyPanel(ctx,async()=>{drawn++;});await settle();
await press(document.querySelector('.rs-panel'),'Decline');fill(dialog(),'Reason','Keep the current representation');await submit('Decline');
const sends=await commands();
done({commands:sends,said:toasts().map(t=>t.textContent).join(),drawn});
""", 'approver', reads={many + '/': h.get('approver', f"{many}/{record['id']}"), many: h.get('approver', many + '?include_history=true')})
    [command] = got['commands']
    assert 'Declined' in got['said'] and got['drawn'] == 1
    h.command('approver', command['kind'], command['payload'], command['target_id'], command['expected_revision'])
    assert rules() == before and h.get('auditor', many)['records'] == []
    [history] = h.get('auditor', many + '?include_history=true')['records']
    assert history['id'] == record['id'] and history['status'] == 'declined'
