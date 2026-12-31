"""The new Schedule's open view (the real compiled wb_page.ts and wb_schedule.ts in Node): what a link names is seen on
the first opening and in another tab, a change made on the page is the open tab's at once, and hand-closed groups stay."""
import json
import subprocess

# A page and tabs without a browser: the page's state is a saved definition, and each tab holds one view.
SETUP = """
const {PageView}=await import(M.wb_page),V=await import(M.wb_view),{shutGroups}=await import(M.wb_schedule);
const full=x=>V.withDefaults(V.scheduleDefaults(),x);
function open(tabs,locked=''){
  const views=Object.fromEntries(Object.entries(tabs).map(([k,x])=>[k,full(x)])),heard=[];let on=Object.keys(tabs)[0],gone='',state={},id='',drawn=0;
  const store={get view(){return views[on];},get meta(){return {id:on,builtin:!on.startsWith('own'),gone:on===gone};},on:f=>{heard.push(f);},find:is=>Object.keys(views).find(k=>is(views[k]))||'',
    open(id){if(!views[id]||id===on)return;on=id;heard.forEach(f=>f('view'));},async reach(id){views[id]??=full({layout:'people',rows:'person',group:'rank'});this.open(id);},
    change(edit,o={}){const next=structuredClone(views[on]);edit(next);if(V.canonical(next)===V.canonical(views[on]))return true;if(locked===on&&!o.showing)return false;views[on]=next;heard.forEach(f=>f('view'));return true;}};
  const page=new PageView(store,{read:()=>structuredClone(state),show:(d,i)=>{state=structuredClone(d);id=i;},opened:i=>{id=i;}},()=>{drawn++;});
  return {page,store,views,state:edit=>{edit(state.planner);},at:()=>on,id:()=>id,forget(){id='';},drop(tab){gone=tab;},drawn:()=>drawn};}
const person=p=>{p.filters={person_ids:['p1']};p.search='';},ids=v=>v.filter?.conditions.map(c=>[c.field,...c.values].join(':'))||[];
"""


def run(client_modules, body):
    names = {k: (client_modules / f'{k}.js').as_uri() for k in ('wb_page', 'wb_view', 'wb_schedule')}
    out = subprocess.run(['node', '--input-type=module', '-e', f'const M={json.dumps(names)};{SETUP}{body}'],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_link_to_a_person_is_seen_on_the_first_opening_and_in_another_tab(client_modules):
    out = run(client_modules, """
      const hiding={status:['away'],hiddenGroups:['g'],weekdays:[0]},link={reveal:true};
      const first=open({week:hiding});first.page.settle(true,()=>first.state(person),link);
      const a=first.views.week;
      const other=open({week:{},people:{layout:'people',rows:'person',group:'rank',...hiding}});other.page.settle(true);
      other.state(p=>{p.mode='person';person(p);});other.page.settle(false,undefined,link);
      const b=other.views.people;
      const kept=open({week:{status:['away']}});kept.page.settle(true,()=>kept.state(person),{reveal:false});
      console.log(JSON.stringify({first:[ids(a),a.status,a.hiddenGroups,a.weekdays],tab:other.at(),other:[ids(b),b.status,b.hiddenGroups],left:ids(other.views.week),kept:kept.views.week.status}));""")
    assert out['first'] == [['person_ids:p1'], [], [], None]
    # Its layout's tab opens with the person; the tab left behind is as it was.
    assert (out['tab'], out['other'], out['left']) == ('people', [['person_ids:p1'], [], []], [])
    # A reload of the page's own address keeps what was chosen beside the person.
    assert out['kept'] == ['away']


def test_a_link_to_a_view_opens_it_and_changes_neither(client_modules):
    out = run(client_modules, """
      const x=open({week:{group:'location',search:'ward'}});x.page.settle(true);
      // The page is reset for the address before the view it names is known.
      x.state(p=>{p.group_by='service';p.search='';});await x.page.visit('shared',()=>{},null);
      console.log(JSON.stringify([x.at(),x.views.week.group,x.views.week.search,x.views.shared.group]));""")
    assert out == ['shared', 'location', 'ward', 'rank']


def test_a_dragged_width_is_the_open_tabs_at_once(client_modules):
    out = run(client_modules, """
      const x=open({week:{},month:{layout:'month',range:'month'}});x.page.settle(true);
      x.state(p=>{p.widths={date:240};});x.page.note();const drawn=x.drawn();x.store.open('month');x.page.settle();
      const l=open({week:{}},'week');l.page.settle(true);l.state(p=>{p.widths={date:240};});l.page.note();
      console.log(JSON.stringify([x.views.week.size.column,x.views.month.size.column,drawn,l.views.week.size.column,l.drawn()]));""")
    # A locked view is drawn again as it was.
    assert out == [240, None, 0, None, 1]


def test_a_closed_heading_inside_a_group_stays_closed(client_modules):
    out = run(client_modules, """
      const view=full({group:'service',then:'type',flipped:['Ward','Clinic › Night','Gone › Night']});
      const dims={groups:()=>[{key:'w',name:'Ward'},{key:'c',name:'Clinic'}],isOpen:g=>!view.flipped.includes(g.name)};
      console.log(JSON.stringify(shutGroups({view,dims},[])));""")
    assert out == ['Ward', 'Clinic › Night']


def test_the_list_starts_ungrouped_and_keeps_its_own_group_and_sorts(client_modules):
    out = run(client_modules, """
      const saved=v=>{const s=V.toSaved('schedule',v);return V.fromSaved('schedule',s.definition,s.extra);};
      const old=V.fromSaved('schedule',{planner:{mode:'list',group_by:'service',sort_by:'type'}});
      const turned=full({});V.setLayout(turned,'list');
      const mine=saved(full({layout:'list',group:'rank',then:'status',sort:[{key:'people',dir:'desc'},{key:'time',dir:'asc'}]}));
      console.log(JSON.stringify([old.group,old.sort,turned.group,mine.group,mine.then,mine.sort.map(s=>s.key)]));""")
    assert out == ['none', [], 'none', 'rank', 'status', ['people', 'time']]


def test_the_page_knows_which_of_two_equal_views_is_open(client_modules):
    """Its address, a copied link and the print settings are the open view's; a tab that came with the product has no id."""
    out = run(client_modules, """
      const x=open({week:{},ownA:{},ownB:{},ownMonth:{layout:'month',range:'month'}});x.page.settle(true);const known=[x.id()];
      for(const tab of ['ownA','ownB','ownMonth','ownA','week']){x.store.open(tab);x.page.settle();known.push(x.id());}
      // The page lets go of the id for a day or a layout it goes to: on the same view it is that view again.
      x.store.open('ownB');x.page.settle();x.forget();x.page.settle();known.push(x.id());
      x.drop('ownB');x.page.settle();known.push(x.id());  // deleted by somebody else
      console.log(JSON.stringify(known));""")
    assert out == ['', 'ownA', 'ownB', 'ownMonth', 'ownA', '', 'ownB', '']
