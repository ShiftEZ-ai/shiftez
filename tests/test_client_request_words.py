"""Words of the Requests list, its wish points and its panel (requests.ts), and of the duty hint in the request form (forms.ts),
drawn by the compiled client in Node from replies shaped as the server sends them."""
import json

import pytest

from .test_client_empty_state_actions import run
from .test_client_read_recovery import run as run_form

PAGE = r"""
const dom=await import(DOM_URL),tv=await mod('table_view.js'),req=await mod('requests.js');
const leave={id:'annual',revision:1,source:'availability',type:'leave',kind:'recorded_leave',leave_type:'Annual leave',leave_type_name:'Annual',leave_type_id:'annual-type',
  stage:'approved',person_id:'p1',person_name:'Staff 01(test)',start:'2026-10-09T22:00:00+00:00',end:'2026-10-10T22:00:00+00:00',
  created_at:'2026-10-03T07:00:07+00:00',decided_at:'2026-10-03T07:00:07+00:00',impact:[],impact_count:0,
  schedule_impact:{count:0,published_count:0,draft_count:0,duties:[]}};
/** The page as one reader sees it: `items` are its rows, `detail` the record opened from the address. */
const page=async({role='staff',person='p1',phone=false,items=[],wishes=null,detail=null})=>{
  globalThis.fetch=async url=>new Response(JSON.stringify(String(url).includes('/api/requests/all?id=')?detail
    :String(url).includes('/api/requests/all')?{items,total:items.length,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{}},wishes}
    :{views:[],defaults:{},balances:[]}),{headers:{'Content-Type':'application/json'}});
  tv.clearTableViews();setPhoneMode(phone);document.body.replaceChildren();
  const main=dom.el('main',{id:'main'});document.body.append(main);
  await req.requestsPage({...ctx,me:{roles:[role],person_id:person,identity_id:'me',staff_swap_access:false,organisation:{timezone:'Etc/GMT-2',week_start:0}},
    permits:(...ks)=>ks.some(k=>dom.hasAccess([role],k)),refresh:async()=>{},navigate(){},
    catalogues:{people:[{id:'p1',display_name:'Staff 01(test)'}],leave_types:[{id:'annual-type',name:'Annual'}],duty_types:[],assignment_types:[],locations:[],categories:[],tags:[]}},
    main,{query:new URLSearchParams(detail?'open='+detail.item.id:''),setQuery(){},showDay(){}});
  await new Promise(done=>setTimeout(done,10));return main;};
"""


@pytest.mark.parametrize('phone', [False, True], ids=['table', 'phone card'])
def test_recorded_leave_says_its_type_once_and_nothing_about_duties(client_modules, phone):
    """LIVE-05: no "Leave" under "Annual" (its icon says it), no "Details: Annual", no "No duty affected" on a decided row."""
    got = run(client_modules, PAGE + f"const phone={json.dumps(phone)};" + r"""
const main=await page({role:'coordinator',phone,items:[leave]});
const row=main.querySelector(phone?'.dt-card':'.dt-open');
console.log(JSON.stringify({words:row.textContent.replace(/\s+/g,' '),under:row.querySelectorAll('small').map(n=>n.textContent)}));process.exit(0);""")
    assert got['words'].count('Annual') == 1 and 'Oct 2026' in got['words'], got
    assert 'Leave' not in got['under'] and 'No duty affected' not in got['words'], got


@pytest.mark.parametrize('phone', [False, True], ids=['table', 'phone card'])
@pytest.mark.parametrize('role,person', [('staff', 'p1'), ('staff', 'p2'), ('approver', None)], ids=['the trainee', 'the colleague', 'the approver'])
def test_a_swap_that_waits_for_approval_says_who_supervises(client_modules, role, person, phone):
    """In the list and when opened. Nobody asked the two whom they want, so each of them reads the name."""
    got = run(client_modules, PAGE + f"const role={json.dumps(role)},person={json.dumps(person)},phone={json.dumps(phone)};" + r"""
const duty=(assignment_id,start)=>({assignment_id,person_id:'p1',person:'Staff 01(test)',type:'Clinic duty',location:'Room',start,end:start,participation:'staff',overtime:false,segments:[]});
const item={id:'swap',revision:4,source:'swap',type:'swap',kind:'exchange',stage:'approval',status:'reviewing',effective_status:'reviewing',open_offer:false,
  person_id:'p1',person_name:'Staff 01(test)',proposer_id:'one',proposer_person_id:'p1',proposer_name:'Staff 01(test)',recipient_person_id:'p2',recipient_name:'Staff 02(test)',
  offered_assignment:duty('a','2026-10-06T06:00:00+00:00'),counteroffered_assignment:duty('b','2026-10-07T06:00:00+00:00'),reason:'',created_at:'2026-10-03T07:00:11+00:00',
  expires_at:'2026-10-05T07:00:11+00:00',supervision:[{person_id:'p1',person:'Staff 01(test)',supervisor_person_id:'p3',supervisor:'Staff 03(test)'}]};
const words=n=>n.textContent.replace(/\s+/g,' '),said=async supervision=>{const row={...item,supervision};
  const main=await page({role,person,phone,items:[row]}),list=words(main);
  await page({role,person,phone,items:[row],detail:{item:row,history:[{action:'swap.supervisor',at:'2026-10-03T07:00:11+00:00',actor:'Staff 09(test)',actor_person_id:null,reason:''}]}});
  return [list,words(document.querySelector('.request-panel')||document.body)];};
console.log(JSON.stringify({named:await said(item.supervision),none:await said([])}));process.exit(0);""")
    assert all('Staff 01(test) supervised by Staff 03(test)' in words for words in got['named']), got
    assert 'Supervisor changed' in got['named'][1]
    assert not any('supervised' in words for words in got['none']), got


@pytest.mark.parametrize('period,used,multiplier,words', [
    ('week', 0, 1, 'Wish points: 0 of 10 used in the week of 28 Sep 2026'),
    ('month', 4, 1.4, 'Wish points: 4 of 10 used in October 2026'),
    ('quarter', 10, 1, 'Wish points: 10 of 10 used in the quarter from Oct 2026')])
def test_the_wish_points_line_says_used_budget_period_and_catch_up(client_modules, period, used, multiplier, words):
    starts = '2026-09-28' if period == 'week' else '2026-10-01'
    wishes = {'budget_points': 10, 'period': period, 'start': starts, 'end': '2027-01-01', 'used': used, 'multiplier': multiplier}
    got = run(client_modules, PAGE + f"const wishes={json.dumps(wishes)};" + r"""
const main=await page({wishes,items:[leave]}),points=main.querySelector('.request-wishes'),meter=points.querySelector('meter');
console.log(JSON.stringify({label:points.getAttribute('aria-label'),value:String(meter.value||meter.getAttribute('value')||0),max:meter.getAttribute('max'),
  words:points.querySelector('.request-wish-words').textContent,badges:points.querySelectorAll('.badge').map(n=>n.textContent)}));process.exit(0);""")
    assert got == {'label': 'Wish points', 'value': str(used), 'max': '10', 'words': words,
                   'badges': ['Next wishes count ×1.4'] if multiplier > 1 else []}


@pytest.mark.parametrize('role,sent', [('staff', 'Private withdrawal wording'), ('approver', None)])
def test_a_withdrawn_reports_panel_shows_the_wording_only_to_whom_the_server_sends_it(client_modules, role, sent):
    """Only its reporter is sent it (test_audit_filters::test_legacy_absence_withdrawal_text_is_private…), marked as private."""
    got = run(client_modules, PAGE + f"const role={json.dumps(role)},decision_reason={json.dumps(sent)};" + r"""
const item={id:'report',revision:2,source:'request',type:'other',kind:'absence_report',leave_type_name:'Absence report',stage:'withdrawn',status:'withdrawn',
  person_id:'p1',person_name:'Staff 01(test)',start:'2026-10-04T06:00:00+00:00',end:'2026-10-04T10:00:00+00:00',decision_reason,can_decide:false,
  created_at:'2026-10-03T07:00:11+00:00',decided_at:'2026-10-03T07:00:11+00:00',details:{availability_kind:'actual_absence',absence_reason:'other'}};
await page({role,person:role==='staff'?'p1':null,items:[item],detail:{item,history:[{action:'created',at:'2026-10-03T07:00:11+00:00',actor:'Staff 01(test)',actor_person_id:'p1',reason:''}]}});
const facts=document.querySelector('.request-facts');
console.log(JSON.stringify({labels:facts.querySelectorAll('dt').map(n=>n.textContent),private:facts.querySelectorAll('dd').filter(n=>n.hasAttribute('data-private')).map(n=>n.textContent)}));process.exit(0);""")
    assert 'Dates' in got['labels'], got
    assert ('Decision reason' in got['labels']) == bool(sent) and (sent in got['private'] if sent else not any('wording' in p for p in got['private'])), got


@pytest.mark.parametrize('mine', [True, False], ids=['own', 'for a colleague'])
def test_the_duty_hint_names_whose_dates_they_are(client_modules, mine):
    """LIVE-46: a coordinator filing for a colleague reads about that colleague's duties, never "of yours"."""
    run_form(client_modules, f"const mine={json.dumps(mine)};" + r"""
const {availabilityFields}=await mod('forms.js');
let events=[];const start='2026-10-08T08:00:00+00:00',end='2026-10-08T16:00:00+00:00';
let now='2026-10-08T07:00:00+00:00';Date.now=()=>Date.parse(now);
globalThis.fetch=async path=>json(path.includes('/time/resolve')?{instant:decodeURIComponent(path).includes('08:00')?start:end}
  :path.includes('/calendar?')?{events}:{items:[]});
if(!mine){ctx.me.roles=['coordinator'];ctx.me.person_id='p9';}
ctx.catalogues.people=[{id:'p1',revision:1,active:true,display_name:'Staff 01(test)'},{id:'p9',revision:1,active:true,display_name:'Staff 09(test)'}];
const said=async()=>{main.replaceChildren();availabilityFields(ctx,main,true,{person_id:'p1',day:'2026-10-08',kinds:['meeting']});await tick(400);
  return main.querySelector('.request-clash').textContent;};
assert.equal(await said(),mine?'No duty of yours on these dates.':'Staff 01(test) has no duty on these dates.');
events=[{kind:'duty',id:'d1',person_id:'p1',label:'Duty A',location_name:'Room A',start,end}];
const one=mine?/^On these dates you have 1 duty\..*Duty A/:/^On these dates Staff 01\(test\) has 1 duty\..*Duty A/;
assert.match(await said(),one);
now='2026-10-08T12:00:00+00:00';assert.match(await said(),one);   // still running: its rest needs cover
// Over since 13:00: the form says what the approver's list says ("No duty affected"), not one more duty than it (#4574).
const early={...events[0],id:'d0',label:'Duty 0',end:'2026-10-08T13:00:00+00:00'};
now='2026-10-08T14:00:00+00:00';events=[early];
assert.equal(await said(),(mine?'Your':'Staff 01(test)’s')+' duty on these dates is already over: no cover is needed.');
events=[early,events[0]&&{...early,id:'d1',label:'Duty A',start:'2026-10-08T13:30:00+00:00',end}];
    assert.match(await said(),one);
""")


def test_the_duty_hint_shows_all_duties_and_focuses_the_first_new_row(client_modules):
    run_form(client_modules, r"""
const {availabilityFields}=await mod('forms.js');
const start='2026-10-08T08:00:00+00:00',end='2026-10-08T16:00:00+00:00';
const events=Array.from({length:5},(_,i)=>({kind:'duty',id:'d'+i,person_id:'p1',label:'Duty '+i,location_name:'Room A',start,end}));
globalThis.fetch=async path=>json(path.includes('/time/resolve')?{instant:decodeURIComponent(path).includes('08:00')?start:end}:{events,items:[]});
availabilityFields(ctx,main,true,{day:'2026-10-08',kinds:['meeting']});await tick(400);
const clash=main.querySelector('.request-clash'),more=clash.querySelector('button');
assert.equal(more.textContent,'Show all 5');more.click();
assert.equal(clash.querySelectorAll('.request-duty-list>li').length,5);
assert.equal(document.activeElement.textContent,'8 Oct 2026 08:00–16:00 · Duty 3 · Room A');
""")
