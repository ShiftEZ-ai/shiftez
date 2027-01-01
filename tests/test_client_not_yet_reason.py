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
const press=say=>{{b.click();states.push({{held:b.getAttribute('aria-disabled')==='true',disabled:!!b.disabled,clock:b.hasAttribute('data-held-why'),tip:b.dataset.tip,ran,
  said:body.querySelectorAll('.toast').map(t=>t.querySelector(':scope>span:not(.spinner)').textContent)}});}};
press();syncPropose(b,2,'1 line refused: change or remove it first.');press();syncPropose(b,2);press();syncPropose(b,0);press();
console.log(JSON.stringify(states));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    nothing, refused, open_, again = json.loads(out.stdout)
    none_yet, refusal = 'Nothing to propose yet: change a line first.', '1 line refused: change or remove it first.'
    assert nothing == {'held': True, 'disabled': False, 'clock': False, 'tip': none_yet, 'ran': 0, 'said': [none_yet]}
    assert refusal in refused.pop('said')
    assert refused == {'held': True, 'disabled': False, 'clock': False, 'tip': refusal, 'ran': 0}
    assert (open_['held'], open_['disabled'], open_['ran']) == (False, False, 1)
    assert open_['tip'] == 'Send 2 changes to an approver. Nothing changes until someone else approves.'
    assert (again['held'], again['tip'], again['ran']) == (True, none_yet, 1)


def test_a_held_control_wears_a_clock_only_while_it_waits_and_draws_words_only_with_a_way_out(client_modules):
    """A step that waits (`shown`) wears a clock and no words; one with a button that ends the wait is one contained note (an
    icon, the words, the button) and no clock; any other held control has neither mark. The words are always its tip and its
    description. Each change of reason leaves only its own mark, and a released control none, so a later note can be seen."""
    script = FAKE_DOM + SELECTORS + AFTER + f"""
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const snap=b=>{{const id=b.getAttribute('aria-describedby'),n=id&&body.querySelector('#'+id),has=c=>!!n?.classList.contains(c);
  return {{held:b.getAttribute('aria-disabled')==='true',clock:b.hasAttribute('data-held-why'),tip:b.dataset.tip||'',words:n?n.textContent:'',
    drawn:!!n&&!n.hidden&&!has('sr-only')&&!has('held'),icon:!!n?.querySelector('svg'),button:!!n?.querySelector('button')}};}};
const make=()=>{{const b=document.createElement('button');b.dataset.tip='Send it';body.append(b);return b;}},way=()=>[' ',dom.button('Retry',()=>{{}})];
const plain=make(),waits=make(),step=make(),row=make(),seen={{}};
dom.notYet(plain,'Nothing to send');seen.plain=snap(plain);
dom.notYet(waits,'Needs a check',true);seen.waits=snap(waits);
dom.notYet(waits,'Nothing to send');seen.waitsNoMore=snap(waits);
const check=why=>dom.addStepHold(step,'checking',{{why,shown:true}});
check('Waits 0:01');seen.checking=snap(step);check('Waits 0:02');seen.ticked=snap(step);
dom.addStepHold(step,'unconfirmed',{{why:'Not confirmed.',shown:true,more:way()}});seen.wayOut=snap(step);
dom.removeStepHold(step,'unconfirmed');seen.checkingAgain=snap(step);
dom.addStepHold(step,'redraw','Updating');dom.removeStepHold(step,'checking');seen.redraw=snap(step);
check('Waits 0:03');dom.removeStepHold(step,'redraw');dom.removeStepHold(step,'checking');seen.released=snap(step);
dom.disabledWhy(step,'Pick a date first.');seen.disabled=snap(step);
const same=dom.roleAction(row,false,true,'Only approvers change this',[],undefined,true)===row;seen.row=snap(row);
console.log(JSON.stringify({{seen,same,rowDisabled:!!row.disabled,empty:dom.reasonNote('').childNodes.length}}));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)

    def held(words, clock):
        return {'held': True, 'clock': clock, 'tip': words, 'words': words, 'drawn': False, 'icon': False, 'button': False}

    assert got['seen'] == {
        'plain': held('Nothing to send', False),
        'waits': held('Needs a check', True),
        'waitsNoMore': held('Nothing to send', False),
        'checking': held('Waits 0:01', True),
        'ticked': held('Waits 0:02', True),
        'wayOut': {'held': True, 'clock': False, 'tip': 'Not confirmed.', 'words': 'Not confirmed. Retry', 'drawn': True, 'icon': True, 'button': True},
        'checkingAgain': held('Waits 0:02', True),
        'redraw': held('Updating', False),
        'released': {'held': False, 'clock': False, 'tip': 'Send it', 'words': '', 'drawn': False, 'icon': False, 'button': False},
        'disabled': {'held': False, 'clock': False, 'tip': 'Send it', 'words': 'Pick a date first.', 'drawn': True, 'icon': True, 'button': False},
        'row': held('Only approvers change this', False),
    }
    assert got['same'] is True and got['rowDisabled'] is False  # held in place: the keyboard still reaches it
    assert got['empty'] == 0
