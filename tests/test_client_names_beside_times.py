"""A name in Arabic letters beside a date, a time or another name is drawn on its own, so the line keeps its order. Where a
line cannot hold a name apart (a label, a printed sheet), a word stands between the names."""
import json
import subprocess

from packages.domain import reports
from tests.test_client_set_password import SET_PASSWORD_DOM

FIRST, SECOND, DUTY = 'أمينة (test)', 'سالم (test)', 'عيادة (test)'


def run(client_modules, body):
    script = SET_PASSWORD_DOM + f"const at=name=>import({json.dumps(client_modules.as_uri())}+'/'+name);" \
        f"const [FIRST,SECOND,DUTY]={json.dumps([FIRST, SECOND, DUTY])};globalThis.requestAnimationFrame??=run=>setTimeout(run);" + body + '\nprocess.exit(0);'
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_swaps_duties_stand_apart_from_their_dates(client_modules):
    got = run(client_modules, r"""
const {el}=await at('dom.js'),{requestDetailNode}=await at('requests.js');
const duty={type:DUTY,start:'2099-01-05T20:00:00Z',end:'2099-01-06T08:00:00Z'};
const drawn=row=>{const n=el('p',{},...[requestDetailNode({source:'swap',offered_assignment:duty,...row},'UTC',{catalogues:{}})].flat());
  return [n.textContent,n.querySelectorAll('bdi').map(b=>b.textContent)];};
console.log(JSON.stringify([drawn({kind:'swap',counteroffered_assignment:duty}),drawn({kind:'swap',reason:FIRST}),drawn({kind:'give'})]));""")
    both, open_return, given = got
    day = both[0].split(' for ')[0]
    assert day.startswith(DUTY + ' ') and '2099' in day
    assert both == [f'{day} for {day}', [DUTY, DUTY]]
    assert open_return == [f'{day} for a duty in return · {FIRST}', [DUTY, FIRST]]
    assert given == [f'{day} given away', [DUTY]]


def test_a_session_in_a_persons_reasons_keeps_its_hours(client_modules):
    got = run(client_modules, r"""
const {whyTab}=await at('planner_why.js');
const session={id:'s1',start:'2099-01-05T08:00:00Z',end:'2099-01-05T12:00:00Z',type_snapshot:{name:DUTY},participants:[{person_id:'p1'}]};
globalThis.fetch=async()=>json({source_fingerprint:'',sessions:[{shift_id:'s1',rows:[{group:'assigned',person_id:'p1',display_name:FIRST,findings:[]}]}]});
const ctx={me:{organisation:{timezone:'UTC'}},catalogues:{people:[{id:'p1',display_name:FIRST}]}};
const hooks={redraw(){},code:()=>'',editable:()=>true,remove(){},assign(){},open(){}};
const tab=whyTab(ctx,{workspace:{id:'w1',revision:1},shifts:[session]},session,[session],{mode:'person',person:'p1'},hooks);
document.body.append(tab);
for(let i=0;i<20&&!tab.querySelector('.why-session');i++)await new Promise(r=>setTimeout(r,10));
const shown=tab.querySelector('.why-session'),remove=tab.querySelectorAll('button').find(b=>b.textContent==='Remove');
console.log(JSON.stringify([shown.textContent,shown.querySelectorAll('bdi').map(n=>n.textContent),remove.getAttribute('aria-label')]));""")
    shown, apart, label = got
    assert shown.endswith(f' · {DUTY} 08:00–12:00') and apart == [DUTY]
    assert label == f'Remove {FIRST}, {shown}'


def test_a_word_stands_between_names_where_none_can_be_drawn_apart(client_modules, monkeypatch):
    order = run(client_modules, r"""await at('forms.js');const {ruleSentence}=await at('rule_view.js');
console.log(JSON.stringify(ruleSentence({kind:'shift_succession',mode:'forward',type_order:['a','b']},undefined,(kind,id)=>id==='a'?FIRST:SECOND)));""")
    assert order == f'Forward rotation: {FIRST}, then {SECOND}.'
    monkeypatch.setattr(reports, 'supervisor_label', lambda snapshot, p: FIRST)
    monkeypatch.setattr(reports, 'person_label', lambda snapshot, person_id: SECOND)
    monkeypatch.setattr(reports, 'team_order', lambda participants, roster: [
        {'depth': 0, 'p': {'person_id': 'p2', 'supervisor_person_id': 'p1', 'rank': ''}, 'missing': False}])
    [(text, _)] = reports.supervision_teams({}, [])
    assert text == f'Supervisor: {FIRST} with {SECOND}'
