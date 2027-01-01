"""Exercise the compiled Inbox page and its unnamed pulse branch with controlled list replies."""
from .test_client_app_fragments import cut, node


def run_inbox(client_modules, scenario):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    page = cut(app, r'\n(let inboxSnapshot = .*?async function inboxPage\(target\) \{.*?\n\})\n')
    check = cut(app, r"else (if \(view === 'inbox' && !changes .*?showConnection\(true\);)")
    return node(r"""
import assert from 'node:assert/strict';
const me={identity_id:'staff'},view='inbox',seenActivity=1,seenUnread=525,changes=null,editing=false;
const busy=true,held=false,remote=[],drop=0,drops=0,completed=[],
  forgetting=()=>completed.push('forget'),showConnection=ok=>completed.push(ok);
let filters={read:['Unread']},query='',table,pager,target,renderSerial=0,deferredPulse=null,account=1;
const tableFilters=()=>filters,tableSearch=()=>query,tableSearchOptions=()=>({}),searchParam=()=>'',newest=f=>f,
  openFiltered=(_,next)=>{filters=next;},sessionKey=()=>account,savingNow=()=>false,see=()=>{},
  document={querySelector:()=>null,activeElement:{}},el=()=>({}),sectionHead=()=>{},phoneQuery={matches:false},
  CAPABILITY={},permits=()=>false,button=()=>{},departmentToday=()=>'',toLocal=()=>'',zone=()=>'UTC',
  dataTable=options=>{table=options;return {refresh(){},refreshToolbar(){}};},renderMorePager=(_,p)=>{pager=p;},
  noteItem=(_,after)=>after,noteRead=n=>!!n.read_at,showUnread=()=>{},sessionChanged=()=>false,
  pageListFailed=()=>false,couldntLoad=()=>'',errors=[],reportError=e=>errors.push(e.message);
const sameTime='2027-01-01T00:00:00Z',rows=Array.from({length:525},(_,i)=>({id:i+1,created_at:sameTime,read_at:null}));
const unread=()=>rows.filter(n=>!n.read_at).length,reads=[];
let reverse=false,holdNext,failNext=false;
const read=async path=>{
  reads.push(path);
  if(failNext){failNext=false;throw Error('offline');}
  const p=new URL(path,'https://example.test').searchParams,offset=Number(p.get('offset')),limit=Number(p.get('limit')||100);
  const all=rows.filter(n=>(!p.has('unread')||!n.read_at)&&(!p.has('search')||n.id<=300));
  const notifications=structuredClone(all.slice(offset,offset+limit));
  if(reverse&&!offset)notifications.reverse();
  const result={notifications,offset,limit,total:all.length,unread_total:unread(),has_more:offset+limit<all.length};
  if(holdNext){const wait=holdNext;holdNext=null;await wait;}
  return result;
};
// Like the app's API client, the page and the background check share an outstanding read for the same path.
const pendingReads=new Map(),forgetInflight=path=>pendingReads.delete(path);
const get=path=>{
  if(pendingReads.has(path))return pendingReads.get(path);
  const reply=read(path).finally(()=>{if(pendingReads.get(path)===reply)pendingReads.delete(path);});
  pendingReads.set(path,reply);return reply;
};
const background=get,renderPage=async()=>{
  if(target)target.isConnected=false;
  renderSerial++;target={isConnected:true,append(){}};await inboxPage(target);
},refresh=renderPage;
const more=async()=>{pager.onMore();await new Promise(setImmediate);};
const holdRead=(fail=false)=>{const {promise,resolve,reject}=Promise.withResolvers();holdNext=promise;
  return fail?()=>reject(Error('offline')):resolve;};
""" + page + """
async function check(given=false){
  const session=sessionKey(),pulse={activity:seenActivity,unread:unread()};
""" + check + """
}
await renderPage();
""" + scenario + """
console.log('true');
""")


def test_inbox_periodic_check_reconciles_remote_reads_beyond_page_one(client_modules):
    assert run_inbox(client_modules, r"""
await more();
assert.equal(pager.status,'Showing 200 of 525 notifications.');
const original=table;
reverse=true;
reads.length=0;
await check(true);
assert.deepEqual(reads,[]);
await check();
assert.deepEqual(reads,['/api/notifications?unread=true']);
assert.equal(table,original);
assert.equal(table.rows.length,200);
rows[175].read_at=sameTime;
reads.length=0;
await check();
assert.equal(pager.status,'Showing 100 of 524 notifications.');
assert.deepEqual(reads,['/api/notifications?unread=true']);
assert.equal(table.views()[1].count,524);
await more();
assert.deepEqual(table.rows.slice(100).map(n=>n.id),rows.slice(100,201).filter(n=>!n.read_at).map(n=>n.id));
filters={};await table.onFilter();
query='duty';await table.onSearch();
await more();
rows[176].read_at=sameTime;
reads.length=0;
await check();
assert.deepEqual(reads,['/api/notifications?search=duty']);
assert.equal(pager.status,'Showing 100 of 300 notifications.');
await more();
assert.equal(table.rows[176].read_at,sameTime);
// Only the filtered total changes when a read message stops matching.
rows[175].id=600;
await check();
assert.equal(pager.status,'Showing 100 of 299 notifications.');
rows[0].title='Updated';
await check();
assert.equal(table.rows.find(n=>n.id===1).title,'Updated');
""")


def test_inbox_stale_replies_do_not_restore_old_rows_or_counts(client_modules):
    assert run_inbox(client_modules, r"""
await more();
const original=table;
const release=holdRead(),earlier=check();
const n=table.rows[175];
rows[175].read_at=sameTime;
table.columns[0].cell(n)({notification:rows[175],unread_total:unread()});
release();await earlier;
assert.deepEqual(completed,['forget',true]);
await check();
assert.equal(table,original);
assert.equal(pager.status,'Showing 199 of 524 notifications.');
assert.ok(!table.rows.some(r=>r.id===n.id));
const finish=holdRead(),pending=more();
rows[180].read_at=sameTime;
await check();
finish();await pending;
assert.equal(pager.status,'Showing 100 of 523 notifications.');
completed.length=0;
const stale=holdRead(),oldQuery=check();
query='duty';await table.onSearch();
const searched=table;
stale();await oldQuery;
assert.deepEqual(completed,['forget',true]);
assert.equal(table,searched);
assert.equal(pager.status,'Showing 100 of 298 notifications.');
rows[200].read_at=sameTime;
completed.length=0;
const later=holdRead(),oldAccount=check();
account++;later();await oldAccount;
assert.deepEqual(completed,[]);
assert.equal(table,searched);
assert.equal(pager.status,'Showing 100 of 298 notifications.');
""")


def test_inbox_pending_view_counts_cannot_replace_newer_totals(client_modules):
    assert run_inbox(client_modules, r"""
// A page read can overtake the background count for the same view.
const all=holdRead();
assert.equal(table.views()[0].count,undefined);
rows.push({id:526,created_at:sameTime,read_at:null});
filters={};await table.onFilter();
assert.equal(table.views()[0].count,526);
all();await new Promise(setImmediate);
assert.equal(table.views()[0].count,526);
// Neither a stale total nor a stale failure owns the new count after a confirmed read.
for(const [i,term] of ['duty','shift'].entries()){
  query=term;await table.onSearch();
  const previous=holdRead(i===1);
  assert.equal(table.views()[1].count,undefined);
  const n=table.rows[i];rows[i].read_at=sameTime;
  pendingReads.clear();  // the API drops in-flight reads when a write settles
  table.columns[0].cell(n)({notification:rows[i],unread_total:unread()});
  reads.length=0;const current=holdRead();
  assert.equal(table.views()[1].count,undefined);
  previous();await new Promise(setImmediate);
  assert.equal(table.views()[1].count,undefined);
  current();await new Promise(setImmediate);
  assert.equal(reads.length,1);
  assert.equal(table.views()[1].count,299-i);
  assert.equal(table.views()[0].count,300);
}
assert.deepEqual(errors,[]);
""")


def test_inbox_superseded_show_more_failures_stay_with_the_old_view(client_modules):
    assert run_inbox(client_modules, r"""
const fail=holdRead(true),oldFilter=more();
filters={};await table.onFilter();
filters={read:['Unread']};await table.onFilter();
fail();await oldFilter;
assert.deepEqual(errors,[]);
const dropRead=holdRead(true),oldSession=more();
account++;dropRead();await oldSession;
assert.deepEqual(errors,[]);
failNext=true;await more();
assert.deepEqual(errors,['offline']);
""")


def test_inbox_local_reads_keep_the_loaded_prefix_on_the_next_check(client_modules):
    assert run_inbox(client_modules, r"""
const original=table;
for(const index of [0,1]){
  const n=table.rows[0];
  rows[index].read_at=sameTime;
  table.columns[0].cell(n)({notification:rows[index],unread_total:unread()});
  if(index===0)await more();
  await check();
  assert.equal(table,original);
  assert.deepEqual(table.rows.map(n=>n.id),rows.slice(index+1,200).map(n=>n.id));
}
assert.equal(pager.status,'Showing 198 of 523 notifications.');
""")


def test_inbox_retries_and_restarts_from_a_consistent_page(client_modules):
    assert run_inbox(client_modules, r"""
failNext=true;await more();
assert.deepEqual(errors,['offline']);
assert.equal(table.rows.length,100);
await more();
assert.equal(table.rows.length,200);
const release=holdRead(),older=check();
rows[175].read_at=sameTime;
await more();
release();await older;
assert.equal(pager.status,'Showing 100 of 524 notifications.');
rows[180].read_at=sameTime;
failNext=true;await assert.rejects(check(true),/offline/);
await check(true);
assert.equal(pager.status,'Showing 100 of 523 notifications.');
for(const row of rows)row.read_at=sameTime;
reads.length=0;
await check();
assert.deepEqual(reads,['/api/notifications?unread=true','/api/notifications']);
assert.deepEqual(filters,{});
assert.equal(table.views()[1].count,0);
assert.equal(pager.status,'Showing 100 of 525 notifications.');
await more();
rows[175].read_at=null;
await check();
assert.equal(table.views()[1].count,1);
assert.equal(table.rows.length,100);
await more();
assert.equal(table.rows[175].read_at,null);
filters={read:['Unread']};await table.onFilter();
assert.equal(table.rows.length,1);
rows[175].read_at=sameTime;
table.columns[0].cell(table.rows[0])({notification:rows[175],unread_total:0});
await new Promise(setImmediate);
assert.deepEqual(filters,{});
assert.equal(table.views()[1].count,0);
assert.equal(pager.status,'Showing 100 of 525 notifications.');
""")
