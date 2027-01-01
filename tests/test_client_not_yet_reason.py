"""D59 notYet: a control held again with a new reason (the rota check went from waiting to running) says the new words
everywhere at once: its tip, its description and the message a press shows, with one press listener, never two
messages. Real compiled dom.ts in Node with a small fake DOM."""
import json
import subprocess

from .test_client_menu_keep import SELECTORS
from .test_client_toast_save import FAKE_DOM

AFTER = r"""
globalThis.HTMLInputElement=class extends N{};
N.prototype.after=function(...ns){const p=this.parentElement;for(const n of ns){const a=p._adopt(n);p.kids.splice(p.kids.indexOf(this)+1,0,a);}};
"""


def test_a_held_control_held_again_says_only_its_new_reason(client_modules):
    script = FAKE_DOM + SELECTORS + AFTER + f"""
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const b=document.createElement('button');body.append(b);let ran=0;
dom.notYet(b,'Waiting to check');dom.notYet(b,'Checking the rota');
// The control's own action (Node's EventTarget has no capture phase: added after the hold, as the browser orders it).
b.addEventListener('click',()=>ran++);
const described=()=>(b.getAttribute('aria-describedby')||'').split(' ').map(id=>body.querySelector('#'+id)?.textContent).join(' ');
b.click();
const toasts=body.querySelectorAll('.toast').map(t=>t.textContent);
console.log(JSON.stringify({{held:b.getAttribute('aria-disabled'),tip:b.dataset.tip,described:described(),toasts,ran}}));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got == {'held': 'true', 'tip': 'Checking the rota', 'described': 'Checking the rota',
                   'toasts': ['Checking the rota'], 'ran': 0}


def test_a_held_propose_answers_a_press_and_runs_once_released(client_modules):
    """Propose in the top bar draws no reason of its own, so it is never disabled: a keyboard or a tap still gets the words."""
    script = FAKE_DOM + SELECTORS + AFTER + f"""
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const {{proposeButton,syncPropose}}=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});
let ran=0;const b=proposeButton(()=>{{}});body.append(b);const states=[];
// The button's own action, added after the hold (Node's EventTarget has no capture phase).
b.addEventListener('click',()=>ran++);
const press=say=>{{b.click();states.push({{held:b.getAttribute('aria-disabled')==='true',disabled:!!b.disabled,tip:b.dataset.tip,ran,
  said:body.querySelectorAll('.toast').map(t=>t.querySelector(':scope>span:not(.spinner)').textContent)}});}};
press();syncPropose(b,2,'1 line refused: change or remove it first.');press();syncPropose(b,2);press();syncPropose(b,0);press();
console.log(JSON.stringify(states));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    nothing, refused, open_, again = json.loads(out.stdout)
    none_yet, refusal = 'Nothing to propose yet: change a line first.', '1 line refused: change or remove it first.'
    assert nothing == {'held': True, 'disabled': False, 'tip': none_yet, 'ran': 0, 'said': [none_yet]}
    assert refusal in refused.pop('said')
    assert refused == {'held': True, 'disabled': False, 'tip': refusal, 'ran': 0}
    assert (open_['held'], open_['disabled'], open_['ran']) == (False, False, 1)
    assert open_['tip'] == 'Send 2 changes to an approver. Nothing changes until someone else approves.'
    assert (again['held'], again['tip'], again['ran']) == (True, none_yet, 1)


def test_a_held_step_draws_its_reason_only_with_a_way_out(client_modules):
    """A passive reason (Submit's "Needs a complete check") is never words in the bar: it is the tip, the description and
    the message of a press. One with a button that ends the wait is one contained note: an icon, the words, the button."""
    script = FAKE_DOM + SELECTORS + AFTER + f"""
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const snap=b=>{{const id=b.getAttribute('aria-describedby'),n=body.querySelector('#'+id);
  return {{tip:b.dataset.tip,words:n.textContent,drawn:!n.hidden&&!n.classList.contains('sr-only'),
    icon:!!n.querySelector('svg'),button:!!n.querySelector('button')}};}};
const make=()=>{{const b=document.createElement('button');body.append(b);return b;}},way=()=>[' ',dom.button('Retry',()=>{{}})];
const plain=make(),step=make(),acted=make(),row=make();
dom.notYet(plain,'Needs a complete check');dom.addStepHold(step,'checking',{{why:'Needs a complete check',shown:true}});
dom.addStepHold(acted,'unconfirmed',{{why:'Not confirmed.',more:way()}});
const drawn=snap(acted);dom.removeStepHold(acted,'unconfirmed');dom.addStepHold(acted,'checking',{{why:'Waits'}});
const held=dom.roleAction(row,false,true,'Only approvers change this',[],undefined,true);
console.log(JSON.stringify({{plain:snap(plain),step:snap(step),drawn,after:snap(acted),row:{{...snap(row),same:held===row,held:row.getAttribute('aria-disabled'),disabled:!!row.disabled}},
  empty:dom.reasonNote('').childNodes.length}}));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    quiet = {'tip': 'Needs a complete check', 'words': 'Needs a complete check', 'drawn': False, 'icon': False, 'button': False}
    assert got['plain'] == quiet and got['step'] == quiet
    assert got['drawn'] == {'tip': 'Not confirmed.', 'words': 'Not confirmed. Retry', 'drawn': True, 'icon': True, 'button': True}
    assert got['after'] == {'tip': 'Waits', 'words': 'Waits', 'drawn': False, 'icon': False, 'button': False}
    assert got['row'] == {'tip': 'Only approvers change this', 'words': 'Only approvers change this', 'drawn': False,
                          'icon': False, 'button': False, 'same': True, 'held': 'true', 'disabled': False}
    assert got['empty'] == 0
