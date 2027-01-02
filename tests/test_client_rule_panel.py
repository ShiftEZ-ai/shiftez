"""The planner's rule-map answers and decoration, run as the real compiled client in Node."""
import json
from pathlib import Path
import subprocess
import pytest

from tests.test_client_read_recovery import run

ROOT = Path(__file__).resolve().parents[1]


def version(revision):
    return {'workspace': {'id': 'w1', 'revision': revision, 'validation': {'evaluated_at': f't{revision}'}}, 'current_fingerprint': f'f{revision}'}


def test_mount_and_selection_replacement_share_one_rule_sweep(client_modules):
    run(client_modules, r"""
const rules=await mod('planner_rules.js'), observers=new Map(), frames=new Map();
let frameId=0;
globalThis.requestAnimationFrame=fn=>{frames.set(frameId,fn);return frameId++;};
globalThis.cancelAnimationFrame=id=>frames.delete(id);
const paint=()=>{const work=[...frames.values()];frames.clear();for(const fn of work)fn();};
globalThis.MutationObserver=class {
  constructor(fn){this.fn=fn;}
  observe(node){this.node=node;observers.set(node,this.fn);}
  disconnect(){observers.delete(this.node);}
};
const data={workspace:{id:'w1',revision:1,status:'draft'},shifts:[],current_fingerprint:'f1'};
const div=()=>document.createElement('div'), host=div(), col=div();
main.append(host);host.append(col);
const mount=()=>rules.mountRules(ctx,data,host,col,{refresh:async()=>{}});
const pin=i=>{
  const node=div();
  node.setAttribute('data-rk',JSON.stringify({kind:'person',person:'p'+i}));
  node.setAttribute('data-rk-pin','1');
  return node;
};
const places=Array.from({length:2000},(_,i)=>pin(i)), bar=div();
col.append(...places,bar);
const query=col.querySelectorAll.bind(col), visits=[];
col.querySelectorAll=selector=>{
  const nodes=query(selector);
  if(selector==='[data-rk]')visits.push(nodes.length);
  return nodes;
};
mount();paint();
assert.deepEqual(visits.splice(0),[2000]);
// Week keeps the other places and replaces the selection bar just after mount.
const a=pin(0), b=pin(1);
places[0].replaceWith(a);places[1].replaceWith(b);
mount();bar.replaceWith(div());observers.get(col)();paint();
assert.deepEqual(visits.splice(0),[2000]);
for(const n of [a,b]){assert.ok(n.classList.contains('rk-pinnable'));assert.equal(n.tabIndex,0);}
const later=pin(2);
places[2].replaceWith(later);observers.get(col)();paint();
assert.deepEqual(visits.splice(0),[2000]);
assert.ok(later.classList.contains('rk-pinnable'));
// A remount on the same column supersedes a pending observer frame. Its cached map still
// marks the focused place immediately, before the frame, and the mark stays unique.
const marker={kind:'exception',text:'Changed',people:['p0'],services:[],locations:[],types:[],sessions:[]};
globalThis.fetch=async()=>json({rules:[],markers:[marker],shifts:[],days:[]});
await rules.loadRuleMap(data);
a.focus();observers.get(col)();mount();await settle();
assert.deepEqual(visits.splice(0),[2000]);
assert.equal(a.querySelectorAll('.rk-mark').length,1);
paint();
assert.deepEqual(visits,[2000]);
assert.equal(a.querySelectorAll('.rk-mark').length,1);
assert.equal(document.activeElement,a);
""")


def test_an_older_rule_map_answer_never_draws_over_the_newer_rota_version(client_modules):
    # A live refresh asks again for version 2 while version 1's request is still out; 2 answers first, then 1 fails.
    script = f"""const m=await import({json.dumps((client_modules/'planner_rules.js').as_uri())});
const [v1,v2]=JSON.parse(process.argv[1]),pin={{}},key=m.keyOf;
console.log(JSON.stringify({{
  older:m.answerApplies(pin,pin,v2,key(v1)), newer:m.answerApplies(pin,pin,v2,key(v2)),
  otherPin:m.answerApplies({{}},pin,v2,key(v2)), closed:m.answerApplies(null,pin,v2,key(v2)), noRota:m.answerApplies(pin,pin,null,key(v2))}}));"""
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([version(1), version(2)])],
                            capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(result.stdout) == {'older': False, 'newer': True, 'otherPin': False, 'closed': False, 'noRota': False}


def test_a_number_shows_what_a_revised_mandatory_rule_now_binds(client_modules):
    # The rule map's binding_value: null, or the number already shown, keeps one number; a stricter live value shows both.
    script = f"""const m=await import({json.dumps((client_modules/'planner_rules.js').as_uri())});
const n={{field:'maximum',value:5,unit:'duties',stricter:'lower'}};
console.log(JSON.stringify({{same:m.numBoth(n,null), stricter:m.numBoth(n,2), noNumber:m.numBoth(null,2),
  sameNote:m.bindsNote(n,null), stricterNote:m.bindsNote(n,2), zero:m.numBoth(n,0),
  alreadyShown:m.numBoth(n,5), alreadyShownNote:m.bindsNote(n,5)}}));"""
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(result.stdout) == {
        'same': '5 duties', 'stricter': 'captured 5, now binds 2 duties', 'noNumber': '',
        'sameNote': '', 'stricterNote': 'Captured 5, now binds 2 duties.', 'zero': 'captured 5, now binds 0 duties',
        'alreadyShown': '5 duties', 'alreadyShownNote': ''}


def test_a_rule_with_overlapping_lines_is_its_own_row_said_once_with_each_number(client_modules):
    # The server sends one conflict per overlapping pair of lines: three lines of one rest rule are three pairs. The panel
    # keeps them as that rule's row (each line's sentence and number once, and why the strictest binds), never as notices;
    # two different rules that can't both hold stay conflicts of their own.
    pair = lambda n, a, b, rules=('rest', 'rest'): {'conflict_id': f'c{n}', 'sentence': 'Rest between duties has overlapping lines that apply together.',
                                                    'line_ids': [a, b], 'rule_ids': list(rules), 'line_refs': [int(a[1:]), int(b[1:])], 'reach': {'sessions_count': 1}}
    conflicts = [pair(1, 'l1', 'l2'), pair(2, 'l1', 'l3'), pair(3, 'l2', 'l3'), pair(4, 'l7', 'l9', ('duties', 'clinic')),
                 {**pair(5, 'l5', 'l6', ('staffing', 'staffing')), 'kind': 'cannot_be_met'}]  # nor of these does "the strictest binds" hold
    sentence = lambda text, line: {'text': text, 'source_line_ids': [line]}
    told = {'rule_id': 'rest', 'sentences': [sentence('Everyone: at least 11 hours of rest between duties', 'l1'),
                                             sentence('Practitioners: at least 8 hours of rest between duties.', 'l2'),
                                             sentence('One person: at least 12 hours of rest between duties', 'l3'),
                                             sentence('Someone else: at least 10 hours of rest between duties', 'l4')]}
    script = f"""const m=await import({json.dumps((client_modules/'planner_rules.js').as_uri())});
const [cs,told]=JSON.parse(process.argv[1]),laps=m.ownOverlaps(cs);
console.log(JSON.stringify({{rules:[...laps.keys()],lines:[...laps.get('rest').entries()],words:m.overlapWords(told,laps.get('rest')),
  why:m.OVERLAP_WHY,other:m.overlapWords(told,laps.get('duties')),silent:m.overlapWords({{...told,sentences:[]}},laps.get('rest'))}}));"""
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([conflicts, told])],
                            capture_output=True, text=True, check=True, timeout=15)
    out = json.loads(result.stdout)
    assert out['rules'] == ['rest']  # one rule, however many pairs; the two-rule conflict is not an overlap
    assert out['lines'] == [['l1', 1], ['l2', 2], ['l3', 3]]
    words = out['words']
    assert words['text'] == ('Everyone: at least 11 hours of rest between duties. Practitioners: at least 8 hours of rest '
                             'between duties. One person: at least 12 hours of rest between duties.')
    assert words['why'] == out['why'] == 'Where these lines overlap, all of them apply, so the strictest binds.'
    assert words['lines'] == 'Lines #1, #2 and #3 overlap.'
    assert '#' not in words['text'] + words['why']  # a folded row never numbers lines
    assert out['other'] is None and out['silent'] is None


def test_a_selected_person_displays_server_binding_value_and_reason_without_client_resolution(client_modules):
    # The client renders the server's resolved per-person binding sentence and reason directly, without comparing
    # numbers or resolving rules itself, mentions overlap at most once, and keeps line numbers out of the collapsed row.
    told = {
        'rule_id': 'rest',
        'sentences': [
            {'text': 'Everyone: at least 11 hours of rest between duties', 'source_line_ids': ['l1']},
            {'text': 'Practitioners: at least 8 hours of rest between duties', 'source_line_ids': ['l2']},
            {'text': 'Dr A: at least 12 hours of rest between duties', 'source_line_ids': ['l3']},
        ],
        'person_bindings': {
            'p-a': {
                'sentence': 'Dr A: at least 12 hours of rest between duties (11 November 2026–12 November 2026, every day).',
                'number': 'at least 12 hours of rest between duties',
                'reason': 'All 3 overlapping lines apply, so the strictest binds.',
                'winning_line_id': 'l3',
                'line_ids': ['l1', 'l2', 'l3'],
                'line_refs': [1, 2, 3],
            },
            'p-b': {
                'sentence': 'Everyone: at least 11 hours of rest between duties (11 November 2026–12 November 2026, every day).',
                'number': 'at least 11 hours of rest between duties',
                'reason': 'Both overlapping lines apply, so the strictest binds.',
                'winning_line_id': 'l1',
                'line_ids': ['l1', 'l2'],
                'line_refs': [1, 2],
            },
            # Sentinel proving zero client-side resolution: client echoes the server's binding verbatim.
            'p-sentinel': {
                'sentence': 'Server sentinel binding: at least 99 hours of rest between duties',
                'number': 'at least 99 hours of rest between duties',
                'reason': 'Server decided this overlap.',
                'winning_line_id': 'l2',
                'line_ids': ['l1', 'l2'],
                'line_refs': [1, 2],
            },
        },
    }
    script = f"""const m=await import({json.dumps((client_modules/'planner_rules.js').as_uri())});
const told=JSON.parse(process.argv[1]);
console.log(JSON.stringify({{
  a:m.personBindingWords(told,'p-a'),
  b:m.personBindingWords(told,'p-b'),
  c:m.personBindingWords(told,'p-c'),
  none:m.personBindingWords(told,undefined),
  sentinel:m.personBindingWords(told,'p-sentinel'),
}}));"""
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(told)],
                            capture_output=True, text=True, check=True, timeout=15)
    out = json.loads(result.stdout)
    assert out['a'] == {
        'text': 'Dr A: at least 12 hours of rest between duties (11 November 2026–12 November 2026, every day).',
        'why': 'All 3 overlapping lines apply, so the strictest binds.',
        'number': 'at least 12 hours of rest between duties',
        'lines': 'Lines #1, #2 and #3 apply here.',
        'winning_line_id': 'l3',
    }
    assert out['b'] == {
        'text': 'Everyone: at least 11 hours of rest between duties (11 November 2026–12 November 2026, every day).',
        'why': 'Both overlapping lines apply, so the strictest binds.',
        'number': 'at least 11 hours of rest between duties',
        'lines': 'Lines #1 and #2 apply here.',
        'winning_line_id': 'l1',
    }
    for key in ('a', 'b'):
        combined = (out[key]['text'] + ' ' + out[key]['why'] + ' ' + out[key]['lines']).lower()
        assert combined.count('overlap') == 1
        assert '#' not in out[key]['text'] + out[key]['why']
    assert out['sentinel']['text'] == 'Server sentinel binding: at least 99 hours of rest between duties.'
    assert out['sentinel']['why'] == 'Server decided this overlap.'
    assert out['c'] is None and out['none'] is None
