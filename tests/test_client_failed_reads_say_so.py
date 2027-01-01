"""#4676: a read that failed never looks like "nothing there"."""
import pytest

from tests.test_client_read_recovery import run as run_dom
from tests.test_client_unlinked_empty_state import cut


def test_the_leave_type_list_says_why_it_is_empty(client_modules):
    run_dom(client_modules, r"""
const forms=await mod('forms.js'),findings=await mod('findings.js');
const types=[{id:'t1',name:'Annual leave'},{id:'t2',name:'Study leave'}];let answer=()=>json({leave_types:types});
globalThis.fetch=async()=>answer();
const options=p=>p.input.querySelectorAll('option').map(o=>o.textContent);
// Not read: said, with Retry, and never "none yet".
findings.setLeaveTypes([]);findings.setLeaveTypesUnread(new Error('No answer'));
const unread=forms.leaveTypePicker();main.append(unread.wrap);
assert.match(unread.wrap.textContent,/Couldn’t load leave types/);assert.doesNotMatch(unread.wrap.textContent,/No leave types yet/);
await retry(unread.wrap,'leave types');await until(()=>options(unread).length===3);
assert.deepEqual(options(unread),['Choose…','Annual leave','Study leave']);assert.doesNotMatch(unread.wrap.textContent,/Couldn’t load/);
// Read, and none: the next step (#1379).
findings.setLeaveTypes([]);
const none=forms.leaveTypePicker();
assert.match(none.wrap.textContent,/No leave types yet\. An admin adds them in Configuration › Leave types\./);
""")


def test_the_rota_coordinators_are_unknown_not_none_after_a_failed_read(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    blocked = cut(source, r'\n(let rotaCoordinatorIds = null;.*?const mergeBlocked = [^;]*;)')
    run_dom(client_modules, r"""
const drafts=await mod('drafts.js'),{NO_ROTA_COORDINATORS}=await mod('scheduling_groups.js');let calls=0;
globalThis.fetch=async()=>{calls++;return calls===1?fail():json({definition:{coordinator_identity_ids:[]}});};
const onSessionReset=()=>{};
""" + blocked + r"""
await assert.rejects(drafts.rotaCoordinators());
assert.doesNotMatch(mergeBlocked(),/No Rota Coordinators yet/);assert.equal(noCoordinators(),false);
rotaCoordinatorIds=await drafts.rotaCoordinators();  // asked again, not remembered as none
assert.equal(calls,2);assert.match(mergeBlocked(),/No Rota Coordinators yet/);
""")


def test_a_date_set_entry_says_its_dates_were_not_loaded(client_modules):
    run_dom(client_modules, r"""
const sets=await mod('date_sets.js');
const row={id:'s1',entries:[{id:'e1',name:'Fictional day',first_day:'2026-11-01',last_day:'2026-11-01',repeat:'once'}]};
for(const [answer,words] of [[()=>fail(),/Couldn’t load the next dates/],[()=>json([]),/No date in the next two years/]]){
  globalThis.fetch=async()=>answer();
  const part=sets.dateSetEntries({...row,id:'s'+words}).wrap;main.replaceChildren(part);
  await until(()=>!/Working out/.test(part.textContent));
  assert.match(part.textContent,words);
}
""")


def test_a_filter_says_when_relative_values_or_a_date_could_not_be_looked_up(client_modules):
    run_dom(client_modules, r"""
const {conditionBuilder}=await mod('conditions.js');let catalogue=0,down=true;
globalThis.fetch=async url=>{url=String(url);
  if(url.includes('/api/conditions/catalogue')){catalogue++;return down?fail():json({tokens:[]});}
  if(url.includes('/parse-date'))return fail();
  return json({results:[]});};
const field=[{key:'starts_on',label:'From',kind:'date',choices:[]}];
const open=async()=>{const b=conditionBuilder(field,{match:'all',conditions:[{field:'starts_on',op:'is',values:[]}]},{context:'table'});
  main.replaceChildren(b.root);await settle();
  main.querySelector('.cond-value').click();await until(()=>document.querySelector('.picker'));return document.querySelector('.picker');};
let list=await open();
assert.match(list.textContent,/Couldn’t load relative values such as Today/);
const search=list.querySelector('input');search.value='the week after next';search.dispatchEvent(new Event('input',{bubbles:true}));
for(const ms of [150,200,250,300])await tick(ms);
await until(()=>/Could not search/.test(list.textContent));
assert.doesNotMatch(list.textContent,/Nothing matches/);
// Opened again, they are asked for again.
const before=catalogue;down=false;list.remove();list=await open();
assert.ok(catalogue>before);assert.doesNotMatch(list.textContent,/Couldn’t load relative values/);
""")


@pytest.mark.parametrize('status', [403, 404])
def test_an_import_that_is_refused_is_not_asked_for_again(client_modules, status):
    run_dom(client_modules, r"""
const {scoreCheckPage}=await mod('score_check.js');let reads=0,answer='ok';
const source={id:'f1',file_name:'fictional.xlsx',format:'xlsx',group:'A',period_start:'2026-10-01',period_end:'2026-10-31',people_count:1,status:'reading',unclear_cells:0,error:null};
const batch=status=>({id:'i1',revision:1,groups:['A'],time:null,profile_id:null,sources:[{...source,...status}]});
globalThis.fetch=async url=>{if(String(url).includes('/providers'))return json({profiles:[]});reads++;
  return answer==='down'?fail(500):answer==='refused'?fail(STATUS):json(batch(answer==='failed'?{status:'failed',error:'SCORE_READING_INTERRUPTED'}:{}));};
const target=document.createElement('div');main.replaceChildren(target);
await scoreCheckPage(target,{step:'upload',query:new URLSearchParams('import=i1'),zone:'UTC',canEdit:true,canRead:true,canAddMissing:true,go(){},leave(){},setLeave(){},choices:()=>[],openIssues(){},submit(){},autoSchedule(){},rerun(){}});
const polls=()=>[...timers.values()].filter(t=>t.ms===2000).length;
assert.equal(polls(),1);
answer='down';await tick(2000);await until(()=>/Couldn’t load your files/.test(target.textContent));
assert.match(target.textContent,/fictional\.xlsx/);assert.equal(polls(),1);  // what was read stays, and it goes on asking
answer='refused';await tick(2000);await until(()=>!/fictional\.xlsx/.test(target.textContent));
assert.equal(polls(),0);assert.ok(target.querySelector('.read-failed')||target.textContent.trim());
""".replace('STATUS', str(status)))


def test_a_file_that_could_not_be_read_says_so_in_words(client_modules):
    run_dom(client_modules, r"""
const {scoreCheckPage}=await mod('score_check.js');
const source={id:'f1',file_name:'fictional.xlsx',format:'xlsx',group:'A',period_start:'2026-10-01',period_end:'2026-10-31',people_count:1,status:'failed',unclear_cells:0,error:'SCORE_READING_INTERRUPTED'};
globalThis.fetch=async url=>String(url).includes('/providers')?json({profiles:[]}):json({id:'i1',revision:1,groups:['A'],time:null,profile_id:null,sources:[source]});
const target=document.createElement('div');main.replaceChildren(target);
await scoreCheckPage(target,{step:'upload',query:new URLSearchParams('import=i1'),zone:'UTC',canEdit:true,canRead:true,canAddMissing:true,go(){},leave(){},setLeave(){},choices:()=>[],openIssues(){},submit(){},autoSchedule(){},rerun(){}});
assert.match(target.textContent,/Not readableInterrupted\. Remove it and add it again\./);
assert.doesNotMatch(target.textContent+[...target.querySelectorAll('[data-tip]')].map(n=>n.getAttribute('data-tip')).join(),/SCORE_READING/);
""")


def test_a_count_that_could_not_be_read_again_stays(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    badges = cut(source, r'\n(async function loadNavBadges\(.*?\n\})\n').replace('ctx()', 'ctx')  # the harness holds the context itself
    run_dom(client_modules, r"""
const CAPABILITY={COORDINATOR:'c',APPROVER:'a',PROGRAMME_LEAD:'p',STAFF:'s',ADMIN:'ad'},permits=(...k)=>k.includes('c'),allowed=()=>true;
let me={person_id:'p1'},badgesLoading=false,badgesOwed=null,badgesLoaded=0,badgesRun=0,unreadShown=null,rotaTotal=0,view='home',seenUnread=null,down=false;
let navBadges={};const BADGE_SOURCES={},applyNavBadges=()=>{},setScheduleReviews=()=>{},reviewAttention=()=>null,setupCounts=async()=>null,unreadCount=n=>({text:String(n),label:n+' unread'}),
  scheduleBadge=()=>({text:'2',label:'2 rotas'}),showUnread=()=>{},setUnreadBaseline=()=>{},sessionChanged=()=>false;
const background=async url=>{if(down)throw new Error('No answer');return url.includes('/requests/')?{counts:{to_decide:3}}:url.includes('/notifications')?{unread_total:4}:{total:1,workspaces:[]};};
""" + badges + r"""
await loadNavBadges(true);
const read=JSON.stringify([navBadges.schedule,navBadges.requests,navBadges.inbox]);assert.match(read,/2 rotas.*3 waiting.*4 unread/);
down=true;await loadNavBadges(true);
assert.equal(JSON.stringify([navBadges.schedule,navBadges.requests,navBadges.inbox]),read);
""")


def test_the_fix_list_panel_says_that_its_rota_could_not_be_read(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    opening = cut(source, r'\n(async function drawFixPanel\(force = false\) \{.*?)\n    const revision = Number')
    run_dom(client_modules, r"""
let fixPanelRota='r1',fixDraws=0,renderSerial=1,workspaceId='r1',said=[];const manualRequests=new Map(),scheduleCache={drafts:new Map()};
const checkGeneration=()=>1,planOnDesk=()=>true,closeDock=()=>{},{sessionChanged}=api,{couldntLoad}=dom,reportError=(e,words)=>said.push(words);
const wholeRota=async()=>{throw new Error('No answer');};
""" + opening + r"""
    return 'drawn';}
assert.equal(await drawFixPanel(),undefined);assert.deepEqual(said,['Couldn’t load the Fix list. ']);
said=[];const late=drawFixPanel();fixPanelRota='';await late;assert.deepEqual(said,[]);  // closed meanwhile: nothing to say
""")
