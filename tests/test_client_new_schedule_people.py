"""People rows of the new Schedule drawn as codes (schedule_grid.ts), in the real compiled client: a large department is
drawn in batches with its open places first, the live auto-schedule view finds every row, a search shows only the people
it finds, and a trainee's supervisor and a broken rule are said on the duty."""
import json
import subprocess

from .test_print_paper_layout_defects import PRINT_DOM, _run_node

SETUP = """
  const days=['2026-10-05','2026-10-06'],at=(d,h)=>`${d}T${String(h).padStart(2,'0')}:00:00Z`;
  const staff=Array.from({length:160},(_,i)=>{const n=String(i+1).padStart(3,'0');
    return {id:'p'+n,revision:1,active:true,display_name:`Staff ${n} Example`,short_code:'S'+n,tags:i===158?['Night team']:[]};});
  const on=(p,extra={})=>({person_id:p,start:at(days[0],8),end:at(days[0],12),participation:'staff',...extra});
  const shift=(id,day,participants)=>({id,assignment_type_id:'t',type_snapshot:{name:'Clinic',definition:{}},service_ids:['sv'],location_id:'l',start:at(day,8),end:at(day,12),participants});
  const shifts=[shift('s1',days[0],[on('p001'),on('p002',{participation:'trainee',supervisor_person_id:'p001'})]),
    shift('s2',days[1],[on('p002',{participation:'trainee',supervisor_person_id:'p001'})]),shift('s3',days[1],[])];
  const ctx={me:{identity_id:'i',person_id:null,organisation:{timezone:'UTC',week_start:0,input_revision:1,availability_revision:1},department:{}},permits:()=>false,
    catalogues:{people:staff,assignment_types:[{id:'t',name:'Clinic',short_code:'CL'}],services:[{id:'sv',name:'Service'}],locations:[{id:'l',name:'Room'}],categories:[],memberships:[],rotation_types:[]}};
  const data={workspace:{id:'w',revision:1,status:'draft',starts_on:days[0],ends_on:'2026-10-07',validation:{findings:[{code:'TIME_OVERLAP',severity:'error',person_id:'p002',shift_id:'s1'}],
    coverage:[{shift_id:'s3',required:2,available:0,gap:2}]}},shifts,wishes:[]};
  const hooks={name:pl.displayName,code:p=>p?.short_code||'',details(){},view(){},menu(){}};
  const order=load=>(a,b)=>load(b).hours-load(a).hours||(a<b?-1:1);
  Object.assign(pw.weekView,{totals:[{key:'duties',on:true},{key:'hours',on:true}],look:{heading(){},folded(){},table:{everyone:()=>true,leave:()=>false,day(){},chip(){},people:order}}});
  ppl.peopleView.rotations=false;
  const draw=(more={})=>{const root=sg.scheduleGrid(ctx,data,shifts,days,{rows:'person',columns:'day',group:'rank',subgroup:'none',cells:'codes',...more},0,hooks);
    return root.querySelector('.people-grid');};
  const rows=g=>g.querySelectorAll('.pg-row[data-row-person]').map(r=>r.dataset.rowPerson);
"""


def test_a_large_department_draws_in_batches_and_the_live_view_finds_every_row(client_modules):
    got = _run_node(client_modules, SETUP + """
      const g=draw(),first=rows(g).length,open=g.querySelectorAll('.pg-open-row').length,heading=g.querySelector('.wk-toggle').textContent;
      g.live.ready();const all=rows(g);
      // Somebody whose row had not been drawn has the one row, and the group's hours follow the run.
      const cells=g.live.cells('s3','p150',true).length;
      g.live.totals(g.querySelector('.pg-row[data-row-person="p150"]').querySelector('.pg-hours'),1,4);
      return {first,open,heading,all:all.length,unique:new Set(rows(g)).size,cells,top:all.slice(0,2),after:g.querySelector('.wk-toggle').textContent};""")
    assert 0 < got['first'] <= 40 and got['open'] == 1, got
    assert got['all'] == got['unique'] == 160 and got['cells'] == 1, got
    assert got['top'] == ['p002', 'p001'], got  # the view's own sort: most hours first
    assert '160 people' in got['heading'] and '12 h' in got['heading'] and '16 h' in got['after'], got


def test_daily_staffing_and_open_places_do_linear_work_before_the_first_batch(client_modules):
    """Count session start reads during the real draw, before the live view requests the remaining rows."""
    got = _run_node(client_modules, SETUP + """
      days.splice(0,days.length,...Array.from({length:14},(_,i)=>`2026-10-${String(5+i).padStart(2,'0')}`));
      data.workspace.ends_on='2026-10-19';
      let reads=0;
      shifts.length=0;
      const coverage=[],headers=[];
      for(let i=0;i<360;i++){
        const d=i%12,s=shift('d'+i,days[d],[]),start=s.start;
        Object.defineProperty(s,'start',{get(){reads++;return start;}});
        shifts.push(s);
        coverage.push({shift_id:s.id,required:1+d,available_eligible:0});
      }
      data.workspace.validation={findings:[],coverage};
      pw.weekView.look.table.day=(_,day,t)=>headers.push([day,t&&[t.have,t.need]]);
      const g=draw(),beforeReady=reads,first=rows(g).length;
      const open=g.querySelectorAll('.pg-open-row [data-day]').map(c=>[c.dataset.day,c.textContent]);
      g.live.ready();
      return {beforeReady,headers,open,first,all:rows(g).length};""")
    days = [f'2026-10-{d:02}' for d in range(5, 19)]
    needs = [30 * n for n in range(1, 13)] + [0, 0]
    assert got['headers'] == [[day, [0, n] if n else None] for day, n in zip(days, needs, strict=True)]
    assert got['open'] == [[day, f'+{n}' if n else ''] for day, n in zip(days, needs, strict=True)]
    assert 0 < got['first'] <= 40 and got['all'] == 160
    # Range check, duty units, open units and day grouping. A single per-day scan adds 14 more passes.
    assert got['beforeReady'] <= 4 * 360, got['beforeReady']


def test_open_places_follow_local_days_and_live_changes_even_during_search(client_modules):
    got = _run_node(client_modules, SETUP + """
      ctx.me.organisation.timezone='America/New_York';
      shifts[1].start=at(days[1],2); // Still Monday locally, alongside s1.
      shifts.push({...shift('context',days[0],[]),context:true},{...shift('closed',days[0],[]),closed:true});
      data.workspace.validation={findings:[],coverage:shifts.map((s,i)=>({
        shift_id:s.id,required:[4,1,3,9,9][i],available_eligible:s.participants.length}))};
      const headers=[];
      pw.weekView.look.table.day=(_,day,t)=>headers.push([day,t.have,t.need]);
      const g=draw({find:'S001'}),cells=()=>g.querySelectorAll('.pg-open-row [data-day]').map(c=>c.textContent);
      const initial=cells(),all=headers.splice(0);
      pw.weekView.onlyOpen=true;
      draw({find:'S001'}); // The filtered draw drops s2. The first grid can still receive its live changes.
      g.live.open('s1',0);const filled=cells();
      g.live.open('s2',3);g.live.open('s1',1);g.live.open('context',8);
      const target=g.querySelector('.pg-open-row .pg-open');
      target.getBoundingClientRect=()=>({width:0,height:0});
      globalThis.requestAnimationFrame=()=>1;
      N.prototype.focus=function(){document.activeElement=this;};
      for(const click of g.on.click)click({target});
      const listed=document.querySelectorAll('.popover li').map(li=>[li.querySelector('button').dataset.session,li.querySelector('b').textContent]);
      return {all,filtered:headers,people:rows(g),initial,filled,after:cells(),listed};""")
    assert got['all'] == [['2026-10-05', 3, 5], ['2026-10-06', 0, 3]]
    assert got['filtered'] == [['2026-10-05', 2, 4], ['2026-10-06', 0, 3]]
    assert got['people'] == ['p001']
    assert got['initial'] == ['+2', '+3'] and got['filled'] == ['', '+3']
    assert got['after'] == ['+4', '+3']
    assert got['listed'] == [['s1', '+1'], ['s2', '+3']]


def test_a_search_shows_only_the_people_it_finds(client_modules):
    got = _run_node(client_modules, SETUP + """
      const said=q=>rows(draw({find:q}));const none=draw({find:'zz'});
      // Grouped by clinic, somebody with no duty stands in a group of their own.
      const apart=draw({find:'S15',group:'service'});
      return {code:said(' s002 '),tag:said('night'),name:said('staff 001'),none:[rows(none).length,none.textContent.includes('No one matches'),none.querySelectorAll('.pg-open-row').length],
        apart:[rows(apart).length,apart.textContent.includes('No duties')],run:draw({find:'s001'}).live.cells('s3','p002',true).length};""")
    assert got['code'] == ['p002'] and got['tag'] == ['p159'] and got['name'] == ['p001'], got
    assert got['none'] == [0, True, 1], got
    assert got['apart'] == [10, True], got
    assert got['run'] == 0, got  # a run never adds a person the search leaves out


def test_a_duty_says_its_supervisor_and_what_must_be_fixed(client_modules):
    got = _run_node(client_modules, SETUP + """
      const g=draw(),chip=s=>g.querySelector(`.pg-chip[data-session="${s}"][data-person="p002"]`),said=s=>chip(s).getAttribute('aria-label');
      return {with:said('s1'),pair:chip('s1').querySelector('.pr').textContent,marks:chip('s1').querySelectorAll('.iss-mark').length,
        alone:[said('s2'),chip('s2').classList.contains('alone'),chip('s2').querySelectorAll('.iss-mark').length]};""")
    assert 'with Staff 001 Example' in got['with'] and 'Must fix' in got['with'], got
    assert got['pair'] == '↳ S001' and got['marks'] == 1, got
    assert 'without their supervisor' in got['alone'][0] and got['alone'][1:] == [True, 0], got


def test_a_name_in_two_compared_drafts_has_the_persons_own_card(client_modules):
    """A comparison has no hooks, so no duty's card: each name shows who the person is. A picture has no card at all."""
    modules = {k: (client_modules / f'{k}.js').as_uri() for k in ('dom', 'person_label', 'schedule_people')}
    script = PRINT_DOM + f'const M={json.dumps(modules)};' + """
      // The cards as they are registered: dom.ts keeps them by element.
      const cards=new Map(),set=WeakMap.prototype.set;
      WeakMap.prototype.set=function(k,v){if(v&&typeof v.build==='function')cards.set(k,v);return set.call(this,k,v);};
      const {legend}=await import(M.dom),{onPersonHover}=await import(M.person_label),{sessionPeople}=await import(M.schedule_people);
      onPersonHover((n,id,full)=>[id,full]);
      const s={id:'s1',start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z',type_snapshot:{name:'Clinic',definition:{}},participants:['p1','p2'].map(p=>({id:'s1-'+p,person_id:p}))};
      const full={p1:'Synthetic Person One',p2:'Synthetic Person Two'},b={ctx:{me:{person_id:null},catalogues:{}},data:{workspace:{id:'w',status:'draft'},shifts:[s]},sessions:[s],days:['2026-10-05'],zone:'UTC',
        legend:legend('Key'),name:id=>id.toUpperCase(),fullName:id=>full[id],tint:()=>'teal',open(){},
        marks:{by:new Map([['s1',{people:new Set(['p2']),only:false,moved:false}]]),here:'Only in this draft',there:'Only in Option B'}};
      const said=o=>sessionPeople(b,s,{teams:false,gaps:false,...o}).map(n=>{const c=cards.get(n);return c?[c.cls,...c.build()]:null;});
      console.log(JSON.stringify({read:said({}),still:said({still:true})}));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    got = json.loads(run.stdout)
    assert got['read'] == [['who-card', 'p1', 'Synthetic Person One'], ['who-card', 'p2', 'Synthetic Person Two']], got
    assert got['still'] == [None, None], got


def test_an_open_place_is_pressed_by_planners_and_read_by_staff(client_modules):
    """Both looks: the number is the same; only who chooses somebody for the place gets something to press."""
    got = _run_node(client_modules, SETUP + """
      N.prototype.contains=function(n){for(;n;n=n.parentElement)if(n===this)return true;return false;};
      pw.weekView.look=null;const cover={shift_id:'s1',required:4,scheduled:2,available_eligible:2,places_needed:4,places_filled:2,places_open:2,status:'gap'},plan={...data,shifts:[shifts[0]],
        workspace:{...data.workspace,status:'published',validation:{findings:[],coverage:[cover,{...cover,shift_id:'s3',required:2,scheduled:0,available_eligible:0,places_needed:2,places_filled:0}]}}};
      const marks=(root,cls)=>root.querySelectorAll(cls).filter(n=>!n.classList.contains('lg-mark')).map(n=>[n.tagName.toLowerCase(),n.getAttribute('aria-label')]);
      const week=checks=>marks(pw.weekGrid(ctx,plan,plan.shifts,{days,page:0,has_previous:false,has_next:false,unit:'week'},()=>{},
        {...hooks,checks,proposal:null,editable:false,fresh:true,selected:new Set(),onSelect(){},refresh:async()=>{},dnd:n=>n}),'.gap');
      const board=checks=>marks(dom.el('div',{},...spl.sessionPeople({ctx,data:plan,sessions:plan.shifts,days,today:days[0],zone:'UTC',weekStart:0,
        legend:dom.legend(),tint:()=>'',open(){},hooks:{...hooks,checks}},shifts[2])),'.wl-gap');
      return {week:[week(true),week(false)],board:[board(true),board(false)]};""")
    assert [[tag for tag, _ in marks] for look in got.values() for marks in look] == [['button'], ['span'], ['button'], ['span']], got
    assert got['board'][1][0][1] == '2 open places' and got['week'][1][0][1].startswith('2 open places on '), got


def test_paper_lists_everybody_as_the_screen_does_and_offers_nothing_to_press(client_modules):
    got = _run_node(client_modules, SETUP + """
      let look=pw.weekView.look;const none=[],empty=()=>sg.scheduleGrid(ctx,data,none,days,{rows:'person',columns:'day',group:'none',subgroup:'none',cells:'codes'},0,
        {...hooks,create:'New rota',onCreate(){},onAddRecurring(){},unfiltered:none});
      const said=r=>({people:r.querySelectorAll('.pg-row[data-row-person]').length,buttons:r.querySelectorAll('.empty-state button').length,words:r.textContent});
      pw.weekView.forPrint=true;const listed=said(empty());
      // A view that hides people with no duty has nobody to list.
      pw.weekView.look={...look,table:{...look.table,everyone:()=>false}};const paper=said(empty());
      pw.weekView.forPrint=false;const screen=said(empty());
      return {listed,paper,screen};""")
    assert got['listed']['people'] == 160 and 'New rota' not in got['listed']['words'], got['listed']
    assert got['paper']['buttons'] == 0 and 'No sessions' in got['paper']['words'], got['paper']
    assert 'Add sessions' not in got['paper']['words'], got['paper']
    assert got['screen']['buttons'] == 2 and 'New rota' in got['screen']['words'], got['screen']


def test_a_hidden_rank_stays_away_on_screen_and_on_paper(client_modules):
    got = _run_node(client_modules, SETUP + """
      ctx.catalogues.categories=[{id:'r1',name:'Senior'},{id:'r2',name:'Junior'}];
      ctx.catalogues.memberships=staff.map(p=>({person_id:p.id,category_id:p.id==='p001'?'r1':'r2',starts_on:'2020-01-01'}));
      const all=()=>{const g=draw();g.live?.ready();return {people:rows(g),groups:g.querySelectorAll('.pg-group').map(r=>r.dataset.group)};},open=all();
      pw.weekView.look.hides=n=>n==='Junior';const screen=all();
      pw.weekView.forPrint=true;const paper=all();pw.weekView.forPrint=false;
      return {open:[open.people.length,open.groups.sort()],screen,paper};""")
    assert got['open'] == [160, ['Junior', 'Senior']], got['open']
    for where in ('screen', 'paper'):  # p002 is on duty with p001, everybody else has none
        assert got[where] == {'people': ['p001'], 'groups': ['Senior']}, (where, got[where])
