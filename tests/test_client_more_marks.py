"""A "+N" is never quieter than what it hides: in every layout of the Schedule it carries the worst mark of the people
and sessions it stands for (a broken rule, a double booking the check has not named, an absence, an open place, a check
under way), and says it in words. Real compiled client."""
import json
import re
import subprocess

import pytest

from .test_print_paper_layout_defects import PRINT_DOM

WORDS = {'rule': 'Rest is 3 h short', 'clash': 'two places|already in', 'away': 'away|absent', 'waiting': 'checking', 'open': r'\d open places?'}
SCRIPT = """
  N.prototype.contains=function(n){for(;n;n=n.parentElement)if(n===this)return true;return false;};
  if(!('placeholder' in N.prototype))Object.defineProperty(N.prototype,'placeholder',{get(){return this.getAttribute('placeholder')||'';}});
  const day='2026-10-05',at=h=>`${day}T${String(8+h%10).padStart(2,'0')}:00:00Z`;
  // `n` sessions with `each` people on them; the trouble is on every one but the first person of a session with several.
  function scene(kind,{n=1,each=1,types=1,same=false,team=false}){
    const ids=Array.from({length:same?1:n*each},(_,i)=>'p'+i),staff=ids.map((x,i)=>({id:x,revision:1,active:true,display_name:`Staff Example${i}`,short_code:'S'+i,tags:[]}));
    const type=i=>types===1?0:i,shifts=Array.from({length:n},(_,i)=>({id:'s'+i,workspace_id:'w',assignment_type_id:'t'+type(i),type_snapshot:{name:'Duty '+type(i),short_code:'D'+type(i),definition:{}},service_ids:['sv'+type(i)],location_id:'l',start:at(i),end:at(i+1),
      participants:Array.from({length:each},(_,k)=>({id:`on-${i}-${k}`,person_id:same?'p0':ids[i*each+k],start:at(i),end:at(i+1),participation:team?(k?'trainee':'supervisor'):'staff',...(team&&k?{supervisor_person_id:ids[i*each]}:{})}))}));
    const bad=shifts.flatMap(s=>s.participants.filter((p,k)=>each===1||k).map(p=>[s,p.person_id])),conflict=code=>{for(const [s,person] of bad)(s.double_booking_conflicts||=[]).push({code,person_id:person,person_name:'Staff',shift_id:s.id,other_shift_id:'x',session_name:'Duty',other_session_name:'Clinic',label:'Leave',date:day,start:s.start,end:s.end,cancel_actions:[]});};
    if(kind==='clash')conflict('TIME_OVERLAP');if(kind==='away')conflict('UNAVAILABLE');
    const open=kind==='open'?1:0,coverage=shifts.map(s=>({shift_id:s.id,status:open?'uncovered':'covered',required:each+open,places_needed:each+open,places_filled:each,places_open:open,scheduled:each,available_eligible:each}));
    const data={workspace:{id:'w',name:'Draft',revision:2,status:'draft',starts_on:day,ends_on:'2026-10-07',validation:{coverage,findings:kind==='rule'?bad.map(([s,person])=>({code:'REST_SHORT',severity:'error',message:'Rest is 3 h short',person_id:person,shift_id:s.id})):[],
      ...(kind==='waiting'?{scope:'command_changes',stale_since:at(0),stale_shift_ids:shifts.map(s=>s.id)}:{})}},shifts,wishes:[],leave:[]};
    const ctx={me:{identity_id:'i',person_id:null,organisation:{timezone:'UTC',week_start:0,input_revision:1,availability_revision:1},department:{}},permits:()=>false,navigate(){},
      catalogues:{people:staff,assignment_types:shifts.slice(0,types===1?1:n).map(s=>({id:s.assignment_type_id,name:s.type_snapshot.name,short_code:s.type_snapshot.short_code,definition:{}})),services:shifts.slice(0,types===1?1:n).map(s=>({id:s.service_ids[0],name:'Clinic '+s.id})),
        locations:[{id:'l',name:'Room'}],categories:[],memberships:[],rotation_types:[],programmes:[],programme_memberships:[]}};
    const hooks={name:pl.displayName,code:p=>p?.short_code||'',details(){},view(){},menu:()=>[],refresh(){},selected:new Set(),editable:true,dnd:n=>n,checkEnded:()=>false};
    return {ctx,data,shifts,hooks,period:{unit:'week',days:[day],page:0,has_previous:false,has_next:false}};}
  const look=(s,more,given)=>{const host=dom.el('div',{}),view=Object.assign(wv.scheduleDefaults(),{bench:{on:'off'}},more),named=pl.displayName,dims=wd.dimensions({catalogues:s.ctx.catalogues,data:s.data,times:[],zone:'UTC',name:named,test:()=>true},view);
    lay.drawLayout(host,{ctx:s.ctx,data:s.data,sessions:s.shifts,days:[day],today:day,zone:'UTC',weekStart:0,view,dims,legend:dom.legend('Key'),name:named,open(){},go(){},change(){},hooks:s.hooks,...given});return host;};
  const week=(s,more={})=>{Object.assign(pw.weekView,more);return pw.weekGrid(s.ctx,s.data,s.shifts,s.period,()=>{},s.hooks);};
  const people=(s,more={},axes={})=>{Object.assign(pw.weekView,{look:{heading:()=>null,table:{everyone:()=>false,leave:()=>false,day(){},chip(){},people:()=>0}}},more);return sg.scheduleGrid(s.ctx,s.data,s.shifts,[day],{rows:'person',columns:'day',group:'rank',subgroup:'none',cells:'codes',...axes},0,s.hooks);};
"""
DRAWN = """
  const DRAW={
    week:k=>week(scene(k,{each:12})),
    weekTeam:k=>{pw.weekView.teamRows=2;return week(scene(k,{each:5,team:true}));},
    monthBands:k=>{const s=scene(k,{n:6});s.period.unit='month';return week(s);},
    people:k=>people(scene(k,{n:3,types:3,same:true}),{sameRows:true}),
    peopleToday:k=>{const s=scene(k,{n:3,types:3,same:true});pw.weekView.sameRows=true;return pp.peopleTimeline(s.ctx,s.data,s.shifts,s.hooks,false,[day]);},
    peopleSame:k=>people(scene(k,{n:2,same:true})),
    month:k=>look(scene(k,{n:20,types:20}),{layout:'month',range:'month'}),
    board:k=>look(scene(k,{n:64}),{layout:'board'}),
    matrix:k=>look(scene(k,{n:16}),{layout:'grid',rows:'type',columns:'day'}),
    matrixPeople:k=>look(scene(k,{n:16,same:true}),{layout:'grid',rows:'person',columns:'day'}),
    boardTeam:k=>look(scene(k,{each:9,team:true}),{layout:'board'}),
    boardSearch:k=>{pw.weekView.personView={people:['p0'],display:'person'};return look(scene(k,{each:4}),{layout:'board'});},
  };
  const out={};
  for(const layout of Object.keys(DRAW))for(const kind of input.kinds){const was={...pw.weekView};let root;
    try{root=dom.el('div',{});root.append(DRAW[layout](kind));}catch(e){out[layout+':'+kind]={error:String(e.stack||e).slice(0,500)};Object.assign(pw.weekView,was);continue;}
    for(const k of Object.keys(pw.weekView))if(!(k in was))delete pw.weekView[k];Object.assign(pw.weekView,was);
    const more=root.querySelectorAll('.pchip.more,.pg-more,.sg-more,.wl-rest,.tm-more,.pchip.others');
    out[layout+':'+kind]=more.map(n=>({text:n.textContent,said:n.getAttribute('aria-label')||'',must:n.querySelectorAll('.iss-mark.error').length,clock:n.querySelectorAll('.wk-pending').length,gap:n.querySelectorAll('.wl-gap,.ag-open').length}));}
  return out;
"""
# What each "+N" can hide there. A Week cell's double booking and clock are the session's own marks, which it always draws.
CASES = {'week': ('rule', 'away'), 'weekTeam': ('rule', 'away'), 'monthBands': tuple(WORDS), 'people': ('rule', 'clash', 'waiting'), 'peopleToday': ('rule', 'clash', 'waiting'),
         'peopleSame': ('rule', 'clash', 'waiting'), 'month': tuple(WORDS), 'board': tuple(WORDS), 'matrix': tuple(WORDS), 'matrixPeople': ('rule', 'clash', 'away', 'waiting'),
         'boardTeam': ('rule', 'clash', 'away'), 'boardSearch': ('rule', 'clash', 'away')}


def draw(client_modules, script=SCRIPT + DRAWN):
    names = {'dom': 'dom', 'pl': 'person_label', 'pw': 'planner_week', 'pp': 'planner_people', 'sg': 'schedule_grid', 'lay': 'schedule_layouts', 'wd': 'wb_dims', 'wv': 'wb_view'}
    imports = '\n'.join(f'const {name}=await import({json.dumps((client_modules / f"{file}.js").as_uri())});' for name, file in names.items())
    script = f'{PRINT_DOM}\n{imports}\nconst input=JSON.parse(process.argv[1]);const got=await(()=>{{{script}}})();console.log(JSON.stringify(got));process.exit(0);'
    run = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps({'kinds': ['none', *WORDS]})], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout)


@pytest.fixture(scope='module')
def drawn(client_modules):
    return draw(client_modules)


@pytest.mark.parametrize('layout,kind', [(layout, kind) for layout, kinds in CASES.items() for kind in kinds])
def test_more_carries_the_worst_of_what_it_hides(drawn, layout, kind):
    quiet, more = drawn[f'{layout}:none'], drawn[f'{layout}:{kind}']
    assert isinstance(quiet, list) and quiet and isinstance(more, list) and more, (quiet, more)
    assert not any(n['must'] or n['clock'] or n['gap'] for n in quiet), quiet
    for n in more:
        assert n[{'waiting': 'clock', 'open': 'gap'}.get(kind, 'must')], more
        assert re.search(WORDS[kind], n['said'], re.I), more


WEEK_STRIP = """
  const s=scene('none',{}),day6='2026-10-06',entry={source:'r',sessions:2,errors:0,warnings:0,issue:null,sessions_to_fix:0,places_needed:2,places_filled:2,places_open:0,people_on:2},
    said=async away=>{const root=look(s,{layout:'hours'},{week:{source:'r',days:Promise.resolve({sources:[{id:'r',kind:'published',name:'Rota',starts_on:day,ends_on:'2026-10-12'}],days:{[day6]:[{...entry,...(away?{away}:{})}]}})}});
      await new Promise(done=>setTimeout(done,0));  // the other days are filled in when they are read
      return root.querySelectorAll('.wl-dh').find(n=>n.getAttribute('data-day')===day6).getAttribute('aria-label');};
  return Promise.all([said(),said({people:1,sessions:1,to_fix:1,places_filled:1,people_on:1})]);
"""


def test_the_week_around_a_day_counts_nobody_who_is_away(client_modules):
    quiet, away = draw(client_modules, SCRIPT + WEEK_STRIP)
    assert '2 of 2 places filled' in quiet and 'to fix' not in quiet
    assert '1 of 2 places filled, 1 to fix' in away


CLINIC_DAY = """
  const s=scene('none',{n:4,each:2,types:4}),[two,open,shut,fine]=s.shifts,v=s.data.workspace.validation;
  // One clinic's day: a session with two things wrong, one with an open place, a closed one and a fine one.
  for(const x of s.shifts)x.location_id='l';
  two.double_booking_conflicts=[{code:'UNAVAILABLE',person_id:'p0',person_name:'Staff',shift_id:two.id,label:'Leave',date:day,start:two.start,end:two.end,cancel_actions:[]}];
  v.findings.push({code:'REST_SHORT',severity:'error',message:'Rest is 3 h short',person_id:'p1',shift_id:two.id});
  Object.assign(v.coverage[1],{status:'uncovered',required:4,places_needed:4,places_open:2});shut.cancelled=true;
  const month=(list,more)=>{const root=look({...s,shifts:list},{layout:'month',range:'month',group:'location',...more});
    return [...root.querySelectorAll('.wl-day:not(.wl-out) :is(.wl-line,.wl-mark)')].map(n=>({text:n.textContent,said:n.getAttribute('aria-label')||'',must:n.querySelectorAll('.iss-mark.error').length,
      count:n.querySelectorAll('.iss-n').map(x=>x.textContent).join(),gap:n.querySelectorAll('.wl-gap').map(x=>x.textContent).join(),away:n.querySelectorAll('.wl-count.away').length,bad:n.classList.contains('bad'),short:n.classList.contains('short')}));};
  return {lines:month(s.shifts,{}),marks:month(s.shifts,{monthShow:'marks'}),shut:month([shut,open],{})};
"""


def test_a_clinic_day_names_or_counts_everything_wrong(client_modules):
    """Month says the worst of a clinic's day in words; the rest is counted beside it and named in its tip."""
    got = draw(client_modules, SCRIPT + CLINIC_DAY)
    for line in (*got['lines'], *got['marks']):
        assert re.search(r'Example0 away.*Rest is 3 h short.*2 open.*1 closed', line['said']), got
        assert line['bad'], got
    [line], [mark] = got['lines'], got['marks']
    # The key's sign for somebody away stands before the name, which keeps its room; the word is in the tip.
    assert 'Example0' in line['text'] and line['away'] == 1 and line['count'] == '2' and line['gap'] == '3' and '1 closed' in line['text'], got
    assert mark['count'] == '4', got  # an absence, the place it leaves open, a broken rule, the other session's open places
    [line] = got['shut']  # a closed session never hides the open place beside it
    assert line['short'] and '2 open' in line['text'] and '1 closed' in line['text'] and '1 closed' in line['said'], got


def test_the_phones_month_keeps_the_clock_of_what_it_draws_whole(client_modules):
    """Two entries fill a cell with no "+N" to carry it: the clock stands below them, once."""
    script = SCRIPT + """
  const s=scene('waiting',{n:2});s.period.unit='month';const root=week(s);
  return root.querySelectorAll('.wk-cell').filter(n=>n.dataset.session).map(n=>({chips:n.querySelectorAll('.pchip').length,clocks:n.querySelectorAll('.wk-pending').map(c=>c.getAttribute('aria-label'))}));
"""
    assert [cell['clocks'] for cell in draw(client_modules, script)] == [['Checking: 2 sessions']]


def test_the_phones_month_marks_the_open_place_behind_a_session_whose_people_all_show(client_modules):
    """Two people fill the cell; the place nobody has stands behind "+1", with what the check says of it."""
    script = SCRIPT + """
  const said=must=>{const s=scene('open',{n:1,each:2});s.period.unit='month';if(must)s.data.workspace.validation.findings.push({code:'CAPABILITY_GAP',severity:'error',message:'Nobody with the skill',shift_id:'s0'});
    return week(s).querySelectorAll('.pchip.more').map(n=>[n.querySelectorAll('.iss-mark.error').length,n.querySelectorAll('.ag-open').map(x=>x.textContent).join(),n.getAttribute('aria-label')]);};
  return [said(true),said(false)];
"""
    [[must, words, name]], [[quiet, gap, label]] = draw(client_modules, script)
    assert (must, words, quiet, gap) == (1, '', 0, '1 open') and '1 open place' in name and 'Must fix' in name and '1 open place' in label
