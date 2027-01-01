"""Control the three startup dependencies and count the actual Requests page's HTTP reads in Node."""
from .test_client_app_fragments import cut
from .test_client_empty_state_actions import run


def requests_boot(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    # The shell and catalogues are controlled below. Keep start, boot, lazy, API, table and page code real.
    startup = '\n'.join(cut(source, pattern) for pattern in (
        r'\nexport (function start\(failed\) \{.*?\n\})',
        r'\n(async function boot\(.*?\n\})',
        r'\n(function pageReadsAhead\(.*?\n\})',
        r'\n(const pageAllowed = [^\n]+)',
    ))
    return run(client_modules, r"""
const api=await mod('api.js'),tv=await mod('table_view.js'),req=await mod('requests.js'),
  {lazy}=await mod('lazy.js'),{parseRoute}=await mod('routes.js'),{el,hasAccess}=await mod('dom.js');
const {beginFirstReads,endFirstReads,endEarlyReads,readPageAhead,readAfresh,request,background,
  ApiError,sessionKey,sessionChanged,signingOutNow,sessionInDoubt}=api;
const tick=()=>new Promise(r=>setImmediate(r)),noop=()=>{},base=ctx;
async function visit(order,opt=''){
  api.clearSessionState();tv.clearTableViews();
  const gates={P:Promise.withResolvers(),M:Promise.withResolvers(),L:Promise.withResolvers()};
  const roles=[opt==='staff'||opt==='unlinked'?'staff':'approver'];
  const account={identity_id:'i',department:{id:'d'},organisation:{timezone:'UTC',week_start:0},roles,
    person_id:opt==='unlinked'?null:'p'};
  const hash=opt.startsWith('#')?opt:'#requests';
  location.hash=hash;document.cookie='';history.state={step:0};
  const main=el('main',{id:'main'});document.body.replaceChildren(main);
  const sent=[],errors=[];let phase='',imports=0,draws=0;
  const requestsCode=lazy(()=>{imports++;return imports===1?gates.M.promise:Promise.resolve(req);});
  const pageCode={requests:requestsCode},accountLink=null,initialConsent=null;
  let bootAttempt=0,bootRead,booting,me,view,routeQuery,routeParts,catalogues,shownStep,rulesAhead,
    seenActivity,seenAt,lastPoll,connected,scheduleLinked;
  const ctx=()=>({...base,me,catalogues,permits:(...keys)=>keys.some(k=>hasAccess(me.roles,k))});
  const allowed=id=>id==='requests'&&opt!=='blocked',phoneLite=()=>opt==='desktopOnly',fitsPhone=()=>false;
  const readRoute=()=>{({page:view,parts:routeParts,query:routeQuery}=parseRoute(location.hash));};
  const applyDisplay=()=>{
    tv.setTableAccount('i','d');
    if(opt==='pending')tv.openFiltered('requests',{},'pending');
    if(opt==='person')tv.openFiltered('requests',{person:['Staff']});
    const saved={sort:{sort:['when','desc']},saved:{filters:{person:['Staff']}},named:{viewId:'v'}};
    localStorage.getItem=k=>k==='rota.table.i.d.requests'&&saved[opt]?JSON.stringify(saved[opt]):null;
  };
  const loadCatalogues=()=>gates.L.promise.then(()=>{catalogues.people=[{id:'p',display_name:'Staff'}];});
  const endPresses=noop,rotateIfDue=noop,manualAccessRead=noop,parseConsentHash=noop,leaveTypesRead=noop,
    rememberAccount=noop,homeTarget=noop,stepOf=()=>0,shell=noop,letEarlierGo=noop,pageSkeleton=noop,
    checkBuildSkew=noop,needsDeferredCatalogues=noop,readAhead=noop,rulesListFirst=noop,onDesk=noop,
    readTableViewsAhead=tv.readTableViewsAhead,lookOf=noop,noticeNewVersion=noop,connectionInterrupted=false,
    stream=true,forgetPushStatus=noop,ahead=null,loadNavBadges=noop,justUpdated=noop,warmPages=noop,
    startFailed=e=>errors.push(e.message),clearOfflineDuties=noop,root=main,bootScreen=()=>el('div',{}),SIGNED_OUT={},
    showLogin=()=>errors.push('signed out');
  globalThis.fetch=async path=>{
    let value={};
    if(path==='/api/me'){
      if(opt==='denied'||bootAttempt>1)return new Response('{"error":{"code":"FORBIDDEN"}}',{status:403});
      value=account;
    }
    if(path==='/api/pulse'){
      await gates.P.promise;
      if(opt==='offline')throw new TypeError('offline');
      if(opt==='refused')return new Response('{"error":{"code":"FORBIDDEN"}}',{status:403});
      value={activity:1,department_id:'d',roles:opt==='roles'?[]:roles};
    }
    if(path.startsWith('/api/requests/all?')){
      const params=new URLSearchParams(path.split('?')[1]);
      if(params.get('limit')!=='1'){
        sent.push([phase,path]);
        if(opt==='retry'&&sent.length===1)throw new TypeError('offline');
      }
      const offset=+params.get('offset');
      value={items:[],counts:{stages:{},to_decide:0},offset,limit:+params.get('limit'),total:0,has_more:opt==='grow'&&!offset};
    }else if(path.includes('table-views'))value={views:[]};
    return new Response(JSON.stringify(value));
  };
  const renderPage=async()=>{
    api.leavePage();
    if(view!=='requests'||!pageAllowed()(view))return;
    draws++;
    const code=await requestsCode.load();
    const draw=()=>code.requestsPage(ctx(),main,{query:routeQuery,setQuery:noop,showDay:noop});
    try{await draw();}catch(e){if(opt!=='retry')throw e;errors.push(e.code);phase+='R';await draw();}
  };
""" + startup + r"""
  start();await tick();
  for(const key of order){
    phase+=key;
    if(key==='I')api.forgetReads(new Set(['requests']));
    else if(key==='S')api.clearSessionState();
    else if(key==='B')void boot();
    else if(key==='C')document.cookie='changed=1';
    else if(key==='A'){location.hash='#requests?type=swap';readRoute();}
    else if(key==='F')gates.L.reject(new Error('catalogues unavailable'));
    else if(key==='X')gates.M.reject(new Error('missing module'));
    else gates[key].resolve(req);
    await tick();
  }
  if(opt==='grow'){main.querySelector('.request-more').querySelector('button').click();await tick();}
  return {sent,errors,imports,draws};
}
const result={};
for(const order of ['PML','MPL','PLM','MLP','LPM','LMP','PMIL','PFM','PXL','PSM','PBM','PAM','PCM'])
  result[order]=await visit(order);
for(const opt of ['staff','unlinked','blocked','desktopOnly','pending','person','saved','named','sort',
  'retry','denied','refused','offline','roles',
  '#requests?new=1','#requests?type=swap','#requests?person=p','#people/p/requests'])
  result[opt]=await visit('PML',opt);
result.grow=await visit('PML','grow');
result.larger=await visit('PML');
if(failures.length)throw new Error(JSON.stringify(failures));
console.log(JSON.stringify(result));process.exit(0);
""")


def test_first_requests_read_joins_the_pending_catalogues_only_for_a_fresh_bare_visit(client_modules):
    got = requests_boot(client_modules)
    path = '/api/requests/all?for_me=1&limit=100&offset=0'
    for order in ('PML', 'MPL', 'PLM', 'MLP', 'LPM', 'LMP'):
        at = order[:2] if order.endswith('L') else order
        assert got[order] == dict(sent=[[at, path]], errors=[], imports=1, draws=1)
    assert got['staff']['sent'] == [['PM', path.replace('for_me=1&', '')]]
    assert got['grow']['sent'] == [['PM', path], ['PML', path.replace('offset=0', 'offset=100')]]
    assert got['larger']['sent'] == [['PML', path]]
    assert got['PMIL']['sent'] == [['PM', path], ['PMIL', path]]
    assert got['retry']['errors'] == ['READ_UNAVAILABLE']
    assert got['retry']['sent'] == [['PM', path], ['PMLR', path]]
    assert got['PXL'] == dict(sent=[['PXL', path]], errors=[], imports=2, draws=1)
    assert got['PFM']['errors'] == ['catalogues unavailable']
    assert got['denied']['errors'] == got['PBM']['errors'] == ['signed out']
    for case in ('PFM', 'PSM', 'PBM', 'PAM', 'PCM', 'denied', 'unlinked', 'blocked', 'desktopOnly', '#people/p/requests'):
        assert got[case]['sent'] == [], case
    for case in ('pending', 'person', 'saved', 'named', 'sort', 'refused', 'offline', 'roles',
                 '#requests?new=1', '#requests?type=swap', '#requests?person=p'):
        assert [at for at, _ in got[case]['sent']] == ['PML'], case
    assert got['person']['sent'] == got['saved']['sent'] == [['PML', '/api/requests/all?person_ids=p&limit=100&offset=0']]
    assert 'sort_by=when' in got['sort']['sent'][0][1]
