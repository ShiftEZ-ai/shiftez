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


def test_a_quota_of_other_work_never_reads_as_the_duties_shown(client_modules):
    """Two duties of four hours. A quota of every duty is set against them; one of some duties, or that the check counted otherwise,
    keeps the check's own pair, and the duties shown stand apart."""
    got = _run_node(client_modules, SETUP + """
      // A scope as the check writes one that limits nothing.
      const whole={person_ids:['p002'],category_id:null,service_ids:[],location_id:null,weekdays:[0,1,2,3,4,5,6],start_time:'00:00',end_time:'24:00',conditions:null};
      const row=(more)=>({policy_id:'q',person_id:'p002',metric:'scheduled_hours',comparison:'maximum',amount:6,actual:8,status:'above_maximum',starts_on:days[0],ends_on:'2026-10-07',assignment_type_ids:[],participation:[],overtime:'include',scope:whole,...more});
      const says=more=>{data.workspace.validation.quota_report={rows:[row(more)]};const b=draw().querySelector('.pg-row[data-row-person="p002"]').querySelectorAll('.wg-tot')[1];return [b.textContent.trim(),b.getAttribute('aria-label').split('Hours: ')[1],b.classList.contains('over')];};
      const only=field=>({scope:{...whole,conditions:{match:'all',conditions:[{field,op:'any',values:['x']}]}}});
      return {every:says({}),rank:says(only('category_ids')),clinic:says({...only('service_ids'),actual:4,status:'met'}),place:says({scope:{...whole,location_id:'l'},actual:4,status:'met'}),days:says({scope:{...whole,weekdays:[0]},actual:4,status:'met'}),morning:says({scope:{...whole,end_time:'12:00'},actual:4,status:'met'}),
        kind:says({participation:['lead'],actual:4,status:'met'}),same:says(only('service_ids')),extra:says({overtime:'only'}),ordinary:says({overtime:'exclude'}),unsaid:says({overtime:undefined}),outside:says({actual:12})};""")
    of_all, apart = ['8 / 6', '8 h of 6 · 2 h over', True], ['4 / 6', '4 h of 6 · 2 h left, Shown here: 8 h', False]
    assert got['every'] == got['rank'] == of_all, got
    assert got['clinic'] == got['place'] == got['kind'] == got['days'] == got['morning'] == apart, got
    # Overtime alone, or all but it: an equal number is no proof that it is of these duties.
    for some in ('same', 'extra', 'ordinary', 'unsaid'):
        assert got[some] == ['8 / 6', '8 h of 6 · 2 h over, Shown here: 8 h', True], (some, got)
    assert got['outside'] == ['12 / 6', '12 h of 6 · 6 h over, Shown here: 8 h', True], got


QUOTA = """
      const whole={person_ids:['p002'],category_id:null,service_ids:[],location_id:null,weekdays:[0,1,2,3,4,5,6],start_time:'00:00',end_time:'24:00',conditions:null};
      const quota=more=>({policy_id:'q',person_id:'p002',metric:'scheduled_hours',comparison:'maximum',amount:10,actual:8,status:'met',starts_on:days[0],ends_on:'2026-10-07',assignment_type_ids:[],participation:[],overtime:'include',scope:whole,...more});
      const hues=b=>b.querySelectorAll('.mix>i').map(x=>x.className),seen=b=>({says:b.textContent.trim(),name:b.getAttribute('aria-label').split('Hours: ')[1],over:b.classList.contains('over'),parts:hues(b).some(h=>h.startsWith('duty-'))});
"""


def test_a_draft_changed_since_its_check_keeps_the_checked_number_and_its_warning(client_modules):
    """The check found 12 hours of at most 10. The draft moved on and shows 8: nothing says yet that the limit holds again."""
    got = _run_node(client_modules, SETUP + QUOTA + """
      const check=data.workspace.validation;check.quota_report={rows:[quota({actual:12,status:'above_maximum'})]};check.stale_shift_ids=['s1'];
      const codes=draw().querySelector('.pg-row[data-row-person="p002"]').querySelectorAll('.wg-tot')[1];
      pw.weekView.look.load={form:'both',number:'of'};
      const people=ppl.peopleTimeline(ctx,data,shifts,hooks,false,days).querySelector('[data-row-person="p002"]').querySelector('[data-total="hours"]');
      return {codes:seen(codes),people:seen(people.querySelector('.wg-tot')),cell:people.classList.contains('over')};""")
    kept = {'says': '12 / 10', 'name': '12 h of 10 · 2 h over, Shown here: 8 h', 'over': True, 'parts': False}
    assert got == {'codes': kept, 'people': kept, 'cell': True}, got


def test_the_people_panel_sets_the_duties_shown_only_against_a_quota_of_the_same_work(client_modules):
    """Issue #6393. The panel under the grid, for the same two duties of four hours: a quota of some duties, or checked before the draft
    changed, keeps the check's own pair, warning and bar, as the Schedule's row does; one of every duty is set against what is shown."""
    names = {'dom': 'dom', 'person_label': 'pl', 'planner_week': 'pw', 'planner_people': 'ppl', 'schedule_grid': 'sg', 'wb_bench': 'bench'}
    script = PRINT_DOM + ''.join(f"\nconst {name}=await import({json.dumps((client_modules / f'{k}.js').as_uri())});" for k, name in names.items()) + SETUP + QUOTA + """
      const only={scope:{...whole,conditions:{match:'all',conditions:[{field:'service_ids',op:'any',values:['x']}]}}},count=more=>quota({metric:'duties',amount:3,actual:2,...more}),broken={status:'above_maximum'};
      const host={ctx,data,days,hooks:{...hooks,selected:new Set()},key:{mark(){}},dayOf:s=>s.start.slice(0,10),time:()=>'08:00',hour:()=>8,session(){},person(){},fill(){},grid:dom.el('div',{})};
      // By name, so that the row is among the first drawn.
      bench.benchView({on:'always',pos:'bottom',height:40,width:360,sort:'name',group:'none',show:'all',follow:false},{leave:false,wishes:false},()=>{});
      const says=(...rows)=>{data.workspace.validation.quota_report={rows};
        const n=bench.peopleBench(host,0).querySelector('[data-bench-person="p002"]').querySelector('.wg-load'),bar=n.querySelector('.pg-bar');
        const grid=draw().querySelector('.pg-row[data-row-person="p002"]').querySelector('.pg-hours').classList.contains('over');
        return {text:n.textContent.trim(),tip:n.dataset.tip,over:[n.classList.contains('over'),bar?bar.classList.contains('over'):null,grid],fill:bar?Number(Number(bar.querySelector('span').style.getPropertyValue('--fill')).toFixed(3)):null};};
      // Broken on the first day alone: no number of the check is of both days.
      const part={ends_on:days[1],actual:2,amount:1,...broken};
      console.log(JSON.stringify({hours:says(quota({})),duties:says(count({})),both:says(count({}),quota({})),
        changed:says(quota({actual:12,...broken})),changedDuties:says(count({actual:4,...broken})),eased:says(quota({amount:6,actual:4})),
        some:says(quota({...only,amount:6,actual:4})),someDuties:says(count({...only,amount:1,actual:1})),someBroken:says(quota({...only,amount:3,actual:4,...broken})),
        equal:says(quota({overtime:'only',amount:6,actual:8,...broken})),mixed:says(count({}),quota({...only,amount:3,actual:4,...broken})),mixedDuties:says(count({...only,amount:1,actual:2,...broken}),quota({})),
        mixedSame:says(count({}),quota({amount:6,...broken})),twice:says(count({amount:1,...broken}),quota({amount:6,...broken})),
        partHours:says(count({}),quota(part)),partDuties:says(count(part),quota({})),partBeside:says(count(part),quota({amount:6,...broken}))}));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    got = json.loads(run.stdout)
    calm, warned = [False] * 3, [True] * 3
    # Healthy, and of every duty: the count shown against its number.
    assert got['hours'] == {'text': '8 / 10 h', 'tip': '2 duties · 8 / 10 h on these days', 'over': calm, 'fill': .8}, got['hours']
    assert got['duties'] == {'text': '2 / 3', 'tip': '2 / 3 duties · 8 h on these days', 'over': calm, 'fill': .667}, got['duties']
    assert got['both'] == {'text': '2 / 3', 'tip': '2 / 3 duties · 8 / 10 h on these days', 'over': calm, 'fill': .667}, got['both']
    # Changed since its check: the warning stands until the limit is checked again, and none is made up.
    assert got['changed'] == {'text': '12 / 10 h checked, over their limit, shown here: 8 h', 'tip': '2 duties · 8 h on these days · checked: 12 / 10 h · over their limit', 'over': warned, 'fill': 1}, got['changed']
    assert got['changedDuties'] == {'text': '4 / 3 checked, over their limit, shown here: 2', 'tip': '2 duties · 8 h on these days · checked: 4 / 3 duties · over their limit', 'over': warned, 'fill': 1}, got['changedDuties']
    eased = {'text': '4 / 6 h checked, shown here: 8 h', 'tip': '2 duties · 8 h on these days · checked: 4 / 6 h', 'over': calm, 'fill': .667}
    # Of some duties only: nobody reads as over a limit they keep, and a broken one is said.
    assert got['eased'] == got['some'] == eased, got
    assert got['someDuties'] == {'text': '1 / 1 checked, shown here: 2', 'tip': '2 duties · 8 h on these days · checked: 1 / 1 duties', 'over': calm, 'fill': 1}, got['someDuties']
    assert got['someBroken'] == {'text': '4 / 3 h checked, over their limit, shown here: 8 h', 'tip': '2 duties · 8 h on these days · checked: 4 / 3 h · over their limit', 'over': warned, 'fill': 1}, got['someBroken']
    # An equal number is no proof that it is of these duties.
    assert got['equal']['text'] == '8 / 6 h checked, over their limit, shown here: 8 h' and got['equal']['over'] == warned, got['equal']
# One kept and one broken: the number, its words and its bar are the broken one's, whichever it is; the kept one is in the tip.
    assert got['mixed'] == {'text': '4 / 3 h checked, over their limit, shown here: 8 h', 'tip': '2 / 3 duties · 8 h on these days · checked: 4 / 3 h · over their limit', 'over': warned, 'fill': 1}, got['mixed']
    assert got['mixedDuties'] == {'text': '2 / 1 checked, over their limit, shown here: 2', 'tip': '2 duties · 8 / 10 h on these days · checked: 2 / 1 duties · over their limit', 'over': warned, 'fill': 1}, got['mixedDuties']
    assert got['mixedSame'] == {'text': '8 / 6 h over their limit', 'tip': '2 / 3 duties · 8 / 6 h on these days · over their limit', 'over': warned, 'fill': 1}, got['mixedSame']
    assert got['twice'] == {'text': '2 / 1 over their limit', 'tip': '2 / 1 duties · 8 / 6 h on these days · over their limit', 'over': warned, 'fill': 1}, got['twice']
    # Broken with no number of its own: the warning says of what, and never stands on the number that is kept.
    assert got['partHours'] == {'text': '2 · 8 h, hours over their limit', 'tip': '2 / 3 duties · 8 h on these days · hours over their limit', 'over': [True, None, True], 'fill': None}, got['partHours']
    assert got['partDuties'] == {'text': '2 · 8 h, duties over their limit', 'tip': '2 duties · 8 / 10 h on these days · duties over their limit', 'over': [True, None, True], 'fill': None}, got['partDuties']
    assert got['partBeside'] == {'text': '8 / 6 h over their limit, duties over their limit', 'tip': '2 duties · 8 / 6 h on these days · over their limit · duties over their limit', 'over': warned, 'fill': 1}, got['partBeside']


def test_a_run_going_live_never_lists_the_old_duties_as_the_parts_of_a_new_number(client_modules):
    """Two duties of four hours, then a run adds one: 12 hours are not those 8. So too where the number comes back with other duties."""
    got = _run_node(client_modules, SETUP + QUOTA + """
      const out={};pw.weekView.look.load={form:'both',number:'of'};
      for(const [name,rows] of [['none',[]],['every',[quota({})]],['some',[quota({overtime:'exclude'})]]]){
        data.workspace.validation.quota_report={rows};
        const g=draw(),cell=g.querySelector('.pg-row[data-row-person="p002"]').querySelector('.pg-hours'),hours=()=>seen(cell.querySelectorAll('.wg-tot')[1]),codes=[hours()];
        g.live.totals(cell,1,4);codes.push(hours());g.live.totals(cell,-1,-4);codes.push(hours());
        const counted=seen(cell.querySelectorAll('.wg-tot')[0]);
        const t=ppl.peopleTimeline(ctx,data,shifts,hooks,false,days).querySelector('.people-grid'),at=t.querySelector('[data-row-person="p002"]').querySelector('[data-total="hours"]'),one=()=>({...seen(at.querySelector('.wg-tot')),cell:at.classList.contains('over')}),people=[one()],listed=()=>hues(t.querySelector('[data-row-person="p002"]').querySelector('[data-total="duties"]').querySelector('.wg-tot')).some(h=>h.startsWith('duty-')),before=listed();
        t.moved('p002');t.hours(at,12);people.push(one());t.hours(at,8);people.push(one());
        out[name]={codes,people,duties:[before,listed(),counted.parts]};}
      return out;""")
    for kind in ('codes', 'people'):
        none, every, some = (got[k][kind] for k in ('none', 'every', 'some'))
        assert [x['says'] for x in none] == ['8', '12', '8'] and [x['parts'] for x in none] == [True, False, False], (kind, none)
        # Of every duty: the run's own count against it, judged as the check would.
        assert [(x['says'], x['over'], x['parts']) for x in every] == [('8 / 10', False, True), ('12 / 10', True, False), ('8 / 10', False, False)], (kind, every)
        # Of some duties: the checked pair stands, and the count shown moves beside it.
        assert [(x['says'], x['name'], x['over']) for x in some] == [('8 / 10', f'8 h of 10 · 2 h left, Shown here: {n} h', False) for n in (8, 12, 8)], (kind, some)
    # The count of duties lists none of the old ones either, in both layouts.
    assert all(x['duties'] == [True, False, False] for x in got.values()), got
    assert [x['cell'] for x in got['every']['people']] == [False, True, False], got


def test_an_equal_swap_in_a_live_run_drops_the_old_list_and_keeps_the_number(client_modules):
    """A duty of four hours for another of four, by the run's own code: first taken off, then put on. The hours and the count come back
    to what they were and the duties do not, so nothing lists the old ones; a checked number over its limit keeps its warning."""
    urls = {k: (client_modules / f'{k}.js').as_uri() for k in ('person_label', 'planner_week', 'planner_people', 'schedule_grid', 'autoschedule_live')}
    names = {'person_label': 'pl', 'planner_week': 'pw', 'planner_people': 'ppl', 'schedule_grid': 'sg', 'autoschedule_live': 'live'}
    script = PRINT_DOM + ''.join(f'\nconst {names[k]}=await import({json.dumps(url)});' for k, url in urls.items()) + SETUP + QUOTA + """
      ctx.catalogues.assignment_types.push({id:'u',name:'Ward',short_code:'WD'});pw.weekView.look.load={form:'both',number:'of'};
      shifts.push({...shift('s4',days[1],[on('p001',{start:at(days[1],8),end:at(days[1],12)})]),assignment_type_id:'u',type_snapshot:{name:'Ward',definition:{}}});
      const by=new Map(shifts.map(s=>[s.id,s])),run={shift:s=>by.get(s),day:s=>by.get(s).start.slice(0,10),duty:s=>({code:s,hue:'teal',name:s,time:''}),label:p=>p,name:p=>p},f={add:o=>{o.first?.();o.write();}},m={speed:1,reduced:true};
      const ops={shift:{t:'shift',p:'p002',from:'s2',to:'s4'},swap:{t:'swap',a:'p002',s1:'s2',b:'p001',s2:'s4'}},out={};
      for(const [kind,op] of Object.entries(ops))for(const [name,row] of [['every',quota({})],['over',quota({actual:12,status:'above_maximum'})]]){
        data.workspace.validation.quota_report={rows:[row]};
        const state=r=>r.querySelectorAll('.wg-tot').map(seen),mine=g=>g.querySelector('.pg-row[data-row-person="p002"]');
        const codes=draw(),people=ppl.peopleTimeline(ctx,data,shifts,hooks,false,days).querySelector('.people-grid'),before=[state(mine(codes)),state(mine(people))];
        live.rowsView(codes,run,codes.live).apply(op,'none',f,m);live.peopleView(people,run).apply(op,'none',f,m);
        out[kind+' '+name]={before,after:[state(mine(codes)),state(mine(people))]};}
      console.log(JSON.stringify(out));"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr[-1500:]
    for case, got in json.loads(done.stdout).items():
        hours = ('12 / 10', True) if case.endswith('over') else ('8 / 10', False)
        for before, after in zip(got['before'], got['after'], strict=True):
            assert [(x['says'], x['over']) for x in before] == [(x['says'], x['over']) for x in after] == [('2', False), hours], (case, got)
            assert before[0]['parts'] and not any(x['parts'] for x in after), (case, got)
            if case.endswith('every'):
                assert before[1]['parts'], (case, got)
