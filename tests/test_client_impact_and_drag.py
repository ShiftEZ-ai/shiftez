"""Impact findings are grouped by code AND explanation; a template placed on a
timeline ends block by block as the server computes it; every way out of a bar drag removes all its listeners."""
import json
import re
import subprocess
from pathlib import Path

from .client_clock import CLOCK
from .test_client_dates_roles import run
from .test_client_toast_save import FAKE_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'


def run_with_listeners(client_modules, module, expression, payload):
    """As `run`, for a module that registers document listeners when it loads (timeline_drag's chip palette)."""
    script = (f"globalThis.document={{cookie:'',addEventListener(){{}}}};const m=await import({json.dumps((client_modules/module).as_uri())});"
              f"const input=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));")
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)],
                            capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


def test_one_code_with_different_explanations_stays_two_causes(client_modules):
    found = [{'code': 'COVER', 'message': 'Morning cover', 'rota': 'A'}, {'code': 'COVER', 'message': 'Night cover', 'rota': 'A'},
             {'code': 'COVER', 'message': 'Morning cover', 'rota': 'A'}, {'code': 'COVER', 'message': 'Morning cover', 'rota': 'B'}]
    plain = run(client_modules, 'configuration_impact.js', 'm.groupCauses(input).map(x=>[x.f.message,x.n])', found)
    assert plain == [['Morning cover', 3], ['Night cover', 1]]
    by_rota = run(client_modules, 'configuration_impact.js', 'm.groupCauses(input,f=>f.rota).map(x=>[x.f.rota,x.f.message,x.n])', found)
    assert by_rota == [['A', 'Morning cover', 2], ['A', 'Night cover', 1], ['B', 'Morning cover', 1]]


def test_a_mixed_unit_template_ends_where_the_server_ends_it(client_modules):
    # training.py _block_end: 2 months then 1 week from 1 Feb 2027 is 8 Apr 2027 (not 12 Apr from rounded weeks).
    drop = {'length': [9, 'weeks'], 'blocks': [[2, 'months'], [1, 'weeks']]}
    assert run_with_listeners(client_modules, 'timeline_drag.js', "m.dropEnd('2027-02-01',input)", drop) == '2027-04-08'
    assert run_with_listeners(client_modules, 'timeline_drag.js', "m.dropEnd('2027-01-31',input)", {'length': [1, 'months'], 'blocks': [[1, 'months'], [1, 'months']]}) == '2027-03-28'
    assert run_with_listeners(client_modules, 'timeline_drag.js', "m.dropEnd('2027-02-01',input)", {'length': [4, 'weeks']}) == '2027-03-01'


def test_every_way_out_of_a_bar_drag_removes_all_its_listeners():
    text = (SRC / 'timeline_drag.ts').read_text(encoding='utf-8')
    body = text[text.index('function pointerDrag('):text.index('function keyboard(')]
    stop = re.search(r"const stop=\(\)=>\{(.*?)\};", body, re.S).group(1)
    for listener in ("'pointermove',move", "'pointerup',up", "'keydown',esc,true"):
        assert f"removeEventListener({listener})" in stop, listener
    assert body.count('removeEventListener') == 3  # only in stop
    assert re.search(r"const up=\(u:PointerEvent\)=>\{stop\(\);", body) and re.search(r"const esc=.*?stop\(\);", body)


def run_drag(client_modules, case):
    script = FAKE_DOM + CLOCK + r"""
import assert from 'node:assert/strict';
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,matchMedia});globalThis.CSS={escape:id=>id};
const events=new EventTarget();
document.addEventListener=events.addEventListener.bind(events);
document.removeEventListener=events.removeEventListener.bind(events);
document.getElementById=id=>body.querySelector('#'+id);
const {enableDrag}=await import(process.argv[1]);
const root=new N('div'),row=new N('div'),bar=new N('button');
body.append(root);root.append(row);
row.className='tl-row';row.setAttribute('data-row','r');row.dataset.row='r';
bar.className='tl-bar';bar.setAttribute('data-bar','b');
bar.dataset={bar:'b',start:'2027-01-03',end:'2027-01-10'};bar.getBoundingClientRect=()=>({right:70});
function mount(){
  const lane=new N('div');lane.className='tl-lane';lane.getBoundingClientRect=()=>({left:0,width:560});
  row.replaceChildren(lane);lane.append(bar);document.elementFromPoint=()=>lane;
}
mount();
const pending=[],applied=[],day=Date.parse(bar.dataset.start)/86400000;
enableDrag(root,[day,day+56],'quarter',{movable:()=>true,
  preview:c=>new Promise((resolve,reject)=>pending.push({c,resolve,reject})),apply:async c=>{applied.push(c)}});
const down=Object.assign(new Event('pointerdown'),{button:0,clientX:10,clientY:10});
Object.defineProperty(down,'target',{value:bar});root.dispatchEvent(down);
const pointer=(x,type='pointermove')=>events.dispatchEvent(Object.assign(new Event(type),{clientX:x,clientY:10}));
const tip=()=>root.querySelector('.tl-drag-tip'),ghost=()=>root.querySelector('.tl-ghost');
const flush=()=>new Promise(r=>setImmediate(r));
const advance=async ms=>{clock+=ms;for(const [id,t] of timers)if(t.at<=clock){timers.delete(id);t.run();}await flush();};
const yes={ok:true,lines:[]},no={ok:false,lines:[{tone:'error',text:'Overlap'}]};
""" + case
    result = subprocess.run(['node', '--input-type=module', '-e', script, (client_modules / 'timeline_drag.js').as_uri()],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_drag_preserves_a_snapped_preview_and_debounces_from_the_last_move(client_modules):
    run_drag(client_modules, r"""
pointer(80);const label=ghost().firstChild,dates=tip().firstChild;
await advance(219);pointer(90);
assert.ok(ghost().firstChild===label && tip().firstChild===dates);
await advance(219);assert.equal(pending.length,0);
await advance(1);assert.equal(pending.length,1);
assert.equal(pending[0].c.start,'2027-01-10');
pending[0].resolve(yes);await flush();
pointer(100);await advance(220);
assert.doesNotMatch(tip().textContent,/Checking/);
pointer(100,'pointerup');await flush();
assert.equal(pending.length,1);assert.deepEqual(applied,[pending[0].c]);assert.equal(ghost(),null);
""")


def test_drag_ignores_old_answers_even_before_the_next_debounce_and_on_return(client_modules):
    run_drag(client_modules, r"""
pointer(80);await advance(220);
pointer(150);pending[0].resolve(no);await flush();
assert.match(tip().textContent,/Checking/);
await advance(220);pointer(80);await advance(220);
assert.deepEqual(pending.map(p=>p.c.start),['2027-01-10','2027-01-17','2027-01-10']);
pending[2].resolve(no);await flush();
pending[1].resolve(yes);await flush();
assert.match(tip().textContent,/Overlap/);
pointer(80,'pointerup');await flush();assert.deepEqual(applied,[]);
""")


def test_drag_remounts_and_keeps_a_failed_check_visible_and_blocking(client_modules):
    run_drag(client_modules, r"""
pointer(80);mount();pointer(90);
assert.ok(ghost() && tip());
await advance(220);pending[0].reject(new Error('Preview unavailable'));await flush();
pointer(100);await advance(220);
assert.match(tip().textContent,/Preview unavailable/);assert.ok(ghost().classList.contains('blocked'));
pointer(100,'pointerup');await flush();
assert.equal(pending.length,1);assert.deepEqual(applied,[]);
""")


def test_drag_back_before_debounce_cannot_apply_an_earlier_approval(client_modules):
    run_drag(client_modules, r"""
pointer(80);await advance(220);pending[0].resolve(yes);await flush();
pointer(150);pointer(80);pointer(80,'pointerup');await flush();
assert.deepEqual(applied,[]);assert.equal(pending.length,2);
assert.deepEqual(pending[1].c,pending[0].c);
pending[1].resolve(no);await advance(220);
assert.match(tip().textContent,/Overlap/);assert.deepEqual(applied,[]);assert.equal(pending.length,2);
""")


def test_short_milestone_labels_keep_the_24px_lane(client_modules):
    """A one-character milestone label 21 px from the next does not shorten its 24 px
    target's lane, so two openable milestones never share a lane with overlapping buttons (both densities)."""
    row = {'id': 'r', 'name': 'Rank', 'bars': [
        {'id': 'a', 'start': '2027-01-01', 'end': '2027-01-02', 'label': 'R', 'style': 'milestone', 'open': True},
        {'id': 'b', 'start': '2027-01-03', 'end': '2027-01-04', 'label': 'S', 'style': 'milestone', 'open': True}]}
    for compact in ('true', 'false'):
        # 30 days over 315 px: 10.5 px a day, so the two diamonds are 21 px apart.
        lanes = run_with_listeners(client_modules, 'timeline.js',
            f"(()=>{{const d=m.dayNumber('2027-01-01');return m.layoutRow(input,[d,d+30],315,{compact}).placed.map(p=>p.lane);}})()", row)
        assert lanes[0] != lanes[1], (compact, lanes)


def test_a_draft_edit_saves_on_one_press_without_running_the_preview():
    """D-077: Save in draftImpact (Add session, copy, swap, reconcile) sends the command at once. It never runs or waits
    for the optional preview, never refuses to ask for a second press, and sends a fingerprint only for the preview on
    screen for exactly these values. A refusal already shown is not sent again unchanged."""
    text = (SRC / 'draft_impact.ts').read_text(encoding='utf-8')
    save = text[text.rindex('  return async()=>{'):]
    assert 'calc(' not in save and 'await running' not in save and 'request(' not in save
    # Nothing refuses before the command is sent: a throw is allowed only in the reply's own handling (a server refusal
    # already said in the panel, e.g. Save without, ends silently so the form adds no second copy).
    assert 'throw new Error(' not in save[:save.index('await command(')]
    assert 'stillRefused(same(value))' in save
    assert re.search(r"seen=!running&&started===epoch&&!!fingerprint&&same\(value\)===captured", save)
    assert 'seen?fingerprint:undefined' in save
    for gone in ('press Save again', 'exact current values', 'before saving', 'before you save'):
        assert gone not in text, gone


def test_published_impact_notice_is_shared_for_grants_and_eligibilities(client_modules):
    one = {'person': 'Sample person', 'type': 'Cover duty', 'start': '2026-10-06T08:00:00+00:00'}
    cases = [
        ('Skill granted.', {'published_impact': {'count': 1, 'sessions': [one]}}, 'grant',
         {'hit': 1, 'text': 'Skill granted. 1 published duty affected. The coordinators are told.', 'tone': 'warning', 'hasPanel': True}),
        ('Skill granted.', {'published_impact': {'count': 2, 'sessions': [one, one]}}, 'grant',
         {'hit': 2, 'text': 'Skill granted. 2 published duties affected. The coordinators are told.', 'tone': 'warning', 'hasPanel': True}),
        ('Skill granted.', {'published_impact': {'sessions': [one]}}, 'grant',
         {'hit': 1, 'text': 'Skill granted. 1 published duty affected. The coordinators are told.', 'tone': 'warning', 'hasPanel': True}),
        ('Skill granted.', {'published_impact': {'count': 2, 'sessions': []}}, 'grant',
         {'hit': 2, 'text': 'Skill granted. 2 published duties affected. The coordinators are told.', 'tone': 'warning', 'hasPanel': False}),
        ('Skill granted.', {'published_impact': {'count': 0, 'sessions': []}}, 'grant',
         {'hit': 0, 'text': 'Skill granted.', 'tone': 'success', 'hasPanel': False}),
        ('Skill granted.', {}, 'grant',
         {'hit': 0, 'text': 'Skill granted.', 'tone': 'success', 'hasPanel': False}),
        ('Clinic ends 5 Oct 2026.', {'published_impact': {'count': 1, 'sessions': [one]}}, 'eligibility',
         {'hit': 1, 'text': 'Clinic ends 5 Oct 2026. 1 published duty now needs cover. The coordinators are told.', 'tone': 'warning', 'hasPanel': False}),
        ('Clinic ends 5 Oct 2026.', {'published_impact': {'count': 2, 'sessions': [one, one]}}, 'eligibility',
         {'hit': 2, 'text': 'Clinic ends 5 Oct 2026. 2 published duties now need cover. The coordinators are told.', 'tone': 'warning', 'hasPanel': False}),
    ]
    got = run(client_modules, 'configuration_impact.js',
              'input.map(([msg,res,kind])=>m.publishedImpactDetails(msg,res,kind))',
              [[msg, res, kind] for msg, res, kind, _ in cases])
    assert got == [expected for _, _, _, expected in cases]


def test_a_cut_configuration_impact_does_not_claim_a_schedule_link_for_hidden_rows(client_modules):
    script = FAKE_DOM + f"const m=await import({json.dumps((client_modules / 'configuration_impact.js').as_uri())});" + r"""
const rows=Array.from({length:2},(_,i)=>({type:'Duty '+i,start:'2026-10-0'+(i+1)+'T08:00:00Z'}));
const root=m.coverLines({published_impact:{count:5,sessions:rows}},'UTC');body.append(...root);
const rest=body.querySelector('.muted'),open=rest.querySelector('button');
open.click();
console.log(JSON.stringify({text:open.textContent,hash:location.hash}));
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'text': 'Open schedule (5)', 'hash': '#schedule'}


def test_grant_published_impact_notice_has_one_owner():
    files = {p.name: p.read_text(encoding='utf-8') for p in sorted(SRC.glob('*.ts')) if p.name != 'generated.ts'}
    panel_owners = [name for name, text in files.items() if "key:'affected-duties'" in text]
    action_owners = [name for name, text in files.items() if "'View affected duties'" in text]
    assert panel_owners == ['configuration_impact.ts'], panel_owners
    assert action_owners == ['configuration_impact.ts'], action_owners
    assert 'notifyPublishedImpact(' in files['people_page.ts']
    assert 'notifyPublishedImpact(' in files['forms.ts']
