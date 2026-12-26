"""The Fix list page never says "Ready" about a rota it could not read (issue 4349). Runs the compiled page draw
(app.ts fixPage and the end of drawPage) in Node against the shared fake DOM, with synthetic answers."""
import re

import pytest

from tests.test_client_unlinked_empty_state import cut, run_node


def page(client_modules, body):
    """`draw(read, opts)`: one draw of the Fix list page of rota r1, whose own read gives `read` (an ApiError: it fails) while
    the lists and the Fix list itself answer. It returns what the page then says."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_page = cut(source, r'\n(async function drawPage\(live = false, readsBefore, denied\) \{.*?\n\})\n')
    parts = [cut(source, r'\n(async function fixPage\(target, id, mySerial\) \{.*?\n\})\n'),
             cut(source, r'\n(function showStale\(on, error\) \{.*?\nfunction paintStale\(main\) \{.*?\n\})\n'),
             cut(source, r'\n(function rotaMayBeOld\(\) \{.*?\n\})\n'),
             cut(source, r'\n(function staleHealth\(pills, check\) \{.*?\n\})\n'),
             cut(source, r"\n(const STEP_BUTTONS = [^\n]*)\n")]
    parts += re.findall(r'\n(function sayFreshness\(.*?\n\})\n', source, re.S)
    ending = cut(draw_page, r"\n(\s*const refreshed = readsDone\(\).*?)\n\s*main\.setAttribute\('data-loaded-tab'")
    return run_node(client_modules, r"""
const {el,icon,note,button,footerStatus,addStepHold,whenPressEnds}=await loadModule('dom.js');
const {ApiError,notReadable,transientRead}=await loadModule('api.js');
const {fixPills,fixGate}=await loadModule('fix_list.js'),againRead=()=>{};
const {gateBusy,gateWarns}=await loadModule('rule_check_api.js');
const {errorWords,toLocal,formatDay}=await loadModule('dom.js');
const CAPABILITY={COORDINATOR:'coordinator',APPROVER:'approver',PROGRAMME_LEAD:'programme_lead',ADMIN:'admin'},permits=(...ks)=>ks.includes('coordinator');
const view='schedule',routeParts=['issues'],NEWER_VERSION='',keep=false,startTick=()=>{};
let stale=false,staleError=null,freshAt=0,staleBanner=null,pageReadsFrom=-1,refreshFailed=false,drawFailure=null,lostRota=null,unreadRota=null;
let renderSerial=0,reads=0,asked=0,showsDraft=false,publishedOnScreen=[],fixFocus={rota:'r1'},manualPress=null,autoChecking=false,autoCheckKey='';
const readsDone=()=>reads,readsAsked=()=>asked,renderStarted=0,zone=()=>'UTC',formatTime=()=>'09:00',retryRefresh=()=>{},failedPageName=()=>'the Fix list';
const schedulingSettings={},manualRequests=new Map(),fixCache=new Map(),scheduleCache={drafts:new Map()};
const held=()=>({workspace:{id:'r1',status:'draft',revision:3,starts_on:'2027-03-01',validation_current:true},shifts:[]});
const rows=()=>[],activeOn=()=>true,choices=()=>[],departmentToday=()=>'2027-03-01',sidePanel=()=>{},focusOn=()=>{},fixHooks=()=>({}),planningOf=()=>null;
const lastFixList=()=>null,readyStep=()=>'submit',checkStopFor=()=>null,followCheck=()=>{},rotaFixGateCheck=()=>({kind:'idle'}),closedSessionReview=()=>[];
const list={summary:{must:0,could:0,score:72.7,checked_at:'2027-03-01T08:00:00Z'},causes:[]};let listsRead=0;
const fixListPage=async(column,id,hooks)=>{const l=await hooks.read();column.append(el('div',{class:'fix-body'},fixGate(l.summary,undefined,undefined,hooks.step)));return l;};
const fixListFor=async()=>{listsRead++;reads+=opts.memory?0:1;return list;};
const fixHealth=(id,s)=>fixPills(s,{step:'submit'});
const fixBar=()=>el('div',{class:'fix-bar'},el('button',{type:'button','data-step':'submit'},'Submit for review…'));
const commitPlannerBar=(serial,apply)=>apply(),swapPlannerBar=bar=>document.querySelector('.topbar').replaceChildren(bar);
let answer=null,opts={};
const ensureCatalogues=async()=>{asked++;reads+=opts.memory?0:1;};
const wholeRota=async()=>{asked++;if(answer instanceof Error)throw answer;reads++;return answer;};
document.body.append(el('div',{class:'topbar'}),el('main',{id:'main'}),el('footer',{class:'app-footer'}));
""" + '\n'.join(parts) + r"""
async function draw(read,o={}){
  answer=read;opts=o;const serial=++renderSerial,changedPage=!!o.opened,readsBefore=undefined,readsAtStart=reads,askedAtStart=asked,main=document.querySelector('#main');
  const target=el('div',{class:'page-body'});let refused=null;listsRead=0;
  try{await fixPage(target,'r1',serial);}catch(e){refused=e;}
  if(!refused){
    main.replaceChildren(target);main.setAttribute('data-loaded-view','schedule');
    const status=target.querySelector('.footer-status');document.querySelector('.app-footer').replaceChildren(status);
""" + ending + r"""
  }
  const submit=document.querySelector('.fix-bar [data-step]');
  return {notice:document.querySelector('.stale-banner')?.textContent||'',footer:document.querySelector('.app-footer').textContent,
    pill:(b=>[b?.classList.contains('ok'),b?.getAttribute('aria-label')])(document.querySelector('.fix-pills .health-pill')),gate:document.querySelector('.fix-gate')?.querySelector('.grow').textContent,
    held:submit?.getAttribute('aria-disabled')==='true',refreshFailed,again:transientRead(drawFailure?.cause),listsRead,drawn:!!target.querySelector('.fix-body'),
    refused:refused?.status??null,lost:!!refused&&lostRota===refused};
}
const failed=(status,code)=>new ApiError(code,'Synthetic failure.',status);
""" + body)


@pytest.mark.parametrize('status,code,again', [(0, 'READ_UNAVAILABLE', True), (503, 'UNEXPECTED_RESPONSE', True), (500, 'INTERNAL_ERROR', False)])
def test_a_list_drawn_without_its_rota_says_so_until_the_rota_is_read(client_modules, status, code, again):
    got = page(client_modules, f"""
scheduleCache.drafts.set('r1',held());
const out=[await draw(held()),await draw(failed({status},'{code}')),await draw(held())];
console.log(JSON.stringify(out));""")
    for answered in (got[0], got[2]):
        assert answered['notice'] == '' and answered['footer'] == 'Ready · score 72.7', got
        assert answered['pill'] == [True, 'Ready to submit · score 72.7'], got
        assert answered['gate'].startswith('Nothing must be fixed · ready to submit'), got
        assert not answered['held'] and not answered['refreshFailed'], got
    unread = got[1]
    assert unread['drawn'], got  # the list stays, as useful as it was
    assert unread['notice'].startswith('Couldn’t refresh') and 'Retry' in unread['notice'], got
    # The last check's result stays, named as such (F-16), never as the state of now.
    assert unread['footer'] == 'Was ready · score 72.7May be out of date', got
    assert unread['pill'] == [False, 'Was ready to submit · score 72.7 · from the last check'], got
    assert unread['gate'].startswith('Nothing must be fixed') and 'ready' not in unread['gate'], got
    assert unread['held'] and unread['refreshFailed'], got
    assert unread['again'] is again, got  # read again by itself after no answer or a 503; after a 500 with Retry


def test_a_list_opened_from_memory_without_its_rota_says_so_too(client_modules):
    """Opened from Home with the rota's copy and the list still held: the only read asked for is the one that failed."""
    got = page(client_modules, """
scheduleCache.drafts.set('r1',held());
console.log(JSON.stringify(await draw(failed(500,'INTERNAL_ERROR'),{opened:true,memory:true})));""")
    assert got['drawn'] and got['held'], got
    assert got['notice'].startswith('Couldn’t refresh') and 'May be out of date' in got['footer'], got


def test_a_pill_keeps_its_name_when_the_last_check_is_said_of_it(client_modules):
    """A pill named by its own words keeps them, a second call says nothing twice, and "Check again" is not from the last check."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_node(client_modules, r"""
const {el}=await loadModule('dom.js');
""" + cut(source, r'\n(function staleHealth\(pills, check\) \{.*?\n\})\n') + r"""
const pill=(attrs,...words)=>el('span',{class:'health-pill',...attrs},...words);
const pills=el('div',{class:'health-pills'},pill({'aria-label':'3 must fix'},'3'),pill({},'No sessions yet'),
  pill({},el('span',{class:'label','aria-hidden':'true'},'All clear'),el('span',{class:'sr-only'},'All clear')));
staleHealth(pills,pill({},'Check again'));staleHealth(pills,pill({},'May be out of date'));
console.log(JSON.stringify([...pills.children].map(b=>b.getAttribute('aria-label')||b.textContent)));""")
    assert got == ['3 must fix · from the last check', 'No sessions yet · from the last check', 'All clear · from the last check',
                   'Check again', 'May be out of date']


@pytest.mark.parametrize('status,code', [(403, 'FORBIDDEN'), (404, 'NOT_FOUND')])
def test_a_refused_rota_is_not_drawn_from_the_copy_held(client_modules, status, code):
    got = page(client_modules, f"""
scheduleCache.drafts.set('r1',held());
console.log(JSON.stringify(await draw(failed({status},'{code}'))));""")
    assert (got['refused'], got['drawn'], got['listsRead'], got['lost']) == (status, False, 0, True), got


def test_only_the_same_rotas_fix_list_stays_when_a_read_fails(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_page = cut(source, r'\n(async function drawPage\(live = false, readsBefore, denied\) \{.*?\n\})\n')
    kept = ''.join(re.findall(r'\n(\s*const draftIn = [^\n]*)\n', draw_page)) + '\n' + cut(draw_page, r'\n(\s*let shownBefore = [^\n]*)\n')
    got = run_node(client_modules, r"""
const {el}=await loadModule('dom.js');
const main=el('main',{id:'main','data-loaded-view':'schedule','data-loaded-tab':'issues'},el('p',{},'The list'));document.body.append(main);
const view='schedule',routeParts=['issues'],changedPage=false,keep=false;
const kept=(renderedHash,hash)=>{const location={hash};""" + kept + r"""
  return shownBefore.length;};
console.log(JSON.stringify([kept('#schedule/issues?draft=r1','#schedule/issues?draft=r1'),kept('#schedule/issues?draft=r1','#schedule/issues?draft=r2')]));""")
    assert got == [1, 0]
