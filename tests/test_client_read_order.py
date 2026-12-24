"""Planner client read ordering around the session editor.

These tests exercise the compiled TypeScript modules. They keep the network in
memory and make the ordering assertions at the request boundary.
"""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM
from tests.test_client_supervisor_options import SUPERVISION


def node(client_modules, script):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_rule_reads_wait_for_supervisor_settle_and_release_on_close_or_explicit_rules(client_modules):
    module = (client_modules / "planner_read_order.js").as_uri()
    script = f"""
const m=await import({json.dumps(module)});
const form={{isConnected:true}};
const order=m.beginPlannerSessionEditor(form,'w1',true);
const out=[m.plannerRulesAllowed('w1')];
order.supervisorSettled();out.push(m.plannerRulesAllowed('w1'));
order.supervisorStarted();out.push(m.plannerRulesAllowed('w1'));
m.allowPlannerRules('w1');out.push(m.plannerRulesAllowed('w1'));
m.closePlannerSessionEditor(form);out.push(m.plannerRulesAllowed('w1'));
const other={{isConnected:true}};m.beginPlannerSessionEditor(other,'w1',true);m.allowPlannerRules('w1');
out.push(m.plannerRulesAllowed('w1'));m.releasePlannerRules('w1');out.push(m.plannerRulesAllowed('w1'));
m.closePlannerSessionEditor(other);out.push(m.plannerRulesAllowed('w1'));
console.log(JSON.stringify(out));
"""
    assert node(client_modules, script) == [False, True, False, True, True, False, True]


def test_supervisor_options_starts_before_people_picker_finishes(client_modules):
    script = FORM_DOM + SUPERVISION + f"""
const {{shiftForm}}=await import({json.dumps((client_modules / 'forms.js').as_uri())});
globalThis.window=Object.assign(new EventTarget(),{{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0}});
let releasePeople;const peopleHold={{promise:new Promise(resolve=>releasePeople=resolve),send:value=>releasePeople(value)}};
globalThis.fetch=async(path,opts={{}})=>{{
  if(String(path).startsWith('/api/people-picker?'))return peopleHold.promise;
  if(path.startsWith('/api/time/resolve?'))return json({{instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'}});
  if(path==='/api/planner/supervisor-options'){{const q=JSON.parse(opts.body);options.push(q);return json(answer(q));}}
  return json({{}});
}};
const shift=session('duty',[{{...seat('p1','trainee'),supervisor_person_id:'s1'}},seat('s1'),seat('s2'),seat('s3')]);
shiftForm(ctx,{{workspace,shifts:[shift]}},shift);await settle();
const before={{options:options.length,peoplePending:true}};
peopleHold.send(json({{people:people.map(({{id,display_name:name}})=>({{id,name,ambiguous:false}})),sharing:false,has_more:false}}));
await settle();
console.log(JSON.stringify({{before,after:options.length,question:options[0]?.trainee_person_id}}));
"""
    assert node(client_modules, script) == {
        "before": {"options": 1, "peoplePending": True},
        "after": 1,
        "question": "p1",
    }


def test_supervisor_abort_and_stale_recheck_do_not_leave_rules_blocked(client_modules):
    module = (client_modules / "planner_read_order.js").as_uri()
    script = f"""
const m=await import({json.dumps(module)});
const form={{isConnected:true}};
const order=m.beginPlannerSessionEditor(form,'w1',false);
order.supervisorStarted();
const blocked=m.plannerRulesAllowed('w1');
order.supervisorSettled();
order.supervisorStarted();
order.close();
console.log(JSON.stringify({{blocked,closed:m.plannerRulesAllowed('w1')}}));
"""
    assert node(client_modules, script) == {"blocked": False, "closed": True}
