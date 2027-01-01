"""Exercise Inbox paging and mark callbacks with the real table and controlled day boundaries."""
from .test_client_kept_lists import app, run


def test_only_unchanged_inbox_days_stay_mounted(client_modules):
    page = app(client_modules, r'\n(let inboxSnapshot = .*?async function inboxPage\(target\) \{.*?\n\})\n')
    assert run(client_modules, r"""
import assert from 'node:assert/strict';
Date.now=()=>Date.parse('2026-12-31T12:00:00Z');
Object.defineProperty(N.prototype,'placeholder',{get(){return this.attrs.placeholder||'';},set(v){this.attrs.placeholder=v;}});
const watched=new Set(),frames=[];
globalThis.ResizeObserver=class{observe(n){watched.add(n);}unobserve(n){watched.delete(n);}};
globalThis.requestAnimationFrame=f=>frames.push(f);
const frame=()=>{while(frames.length)frames.shift()();};
globalThis.fetch=async()=>json({views:[]});
const {el,formatDate,toLocal,phoneQuery}=await at('dom.js'),{observeSize}=await at('loading.js');
const {dataTable:create,tableFilters,tableSearch,tableSearchOptions,openFiltered,openTableState}=await at('table_view.js');
let spec,table,pager,today='2026-12-31',tz='UTC',made=[],policy='First',replace=false;
const dataTable=s=>{spec=s;return table=create(s);},renderMorePager=(_,p)=>{pager=p;};
const zone=()=>tz,departmentToday=()=>today,me={identity_id:'staff'},seenActivity=1,seenUnread=9,renderSerial=1,
  searchParam=()=>'',newest=f=>f,sessionKey=()=>1,sectionHead=()=>el('header',{}),CAPABILITY={},permits=()=>false,
  button=()=>{},showUnread=()=>{},noteRead=n=>!!n.read_at,noteKindOf=n=>['','',n.kind],sessionChanged=()=>false,
  pageListFailed=()=>false,couldntLoad=()=>'',reportError=e=>{throw e;};
const rows=[31,30,29,28,27,26,26,25,24].map((day,i)=>({id:String(i),created_at:'2026-12-'+day+'T12:00:00Z',
  title:'Message '+i,kind:['announcement','event','rule','request'][i]||'event',replace_action:i===3?{}:null}));
const get=async path=>{
  const offset=Number(new URL(path,'https://example.test').searchParams.get('offset')),limit=6;
  return {notifications:structuredClone(rows.slice(offset,offset+limit)),limit,total:9,unread_total:9,has_more:offset===0};
},background=get;
const noteItem=(n,after)=>{
  made.push(n.id);
  const b=el('button',{class:'note-main'},n.kind==='rule'?policy:n.replace_action&&replace?'Replace':n.title);
  b.mark=left=>after({notification:{...n,read_at:'read'},unread_total:left});
  observeSize(b,()=>{});return b;
};
""" + page + r"""
const target=el('main',{});document.body.append(target);
const items=()=>target.querySelectorAll('.note-main'),item=id=>items().find(b=>b.closest('article').dataset.row===id);
await inboxPage(target);await settle();frame();
assert.equal(items().length,6);
const keep=item('1'),old=items();keep.focus();made=[];policy='Revised';replace=true;
pager.onMore();await settle();frame();
assert.deepEqual(made,['0','2','3','5','6','7','8']);
assert.ok(item('1')===keep&&keep.isConnected&&document.activeElement===keep);
assert.equal(item('2').textContent,'Revised');assert.equal(item('3').textContent,'Replace');
assert.ok(!old[5].isConnected);
made=[];item('5').mark(8);frame();
assert.deepEqual(made,['0','2','3','6']);
assert.equal(pager.status,'Showing 8 of 8 notifications.');
assert.ok(item('1')===keep&&!item('5'));
spec.rows[1].title='Updated';table.refresh();frame();
assert.equal(item('1').textContent,'Updated');assert.ok(!keep.isConnected);
// Removing a singleton can leave all remaining cards untouched. Its observer still has to go.
table.setFilter('kind',['event']);frame();
const removed=item('4');made=[];removed.mark(7);frame();
assert.deepEqual(made,[]);assert.ok(!removed.isConnected&&!watched.has(removed));
table.setFilter('kind',[]);frame();
today='2027-01-01';made=[];item('6').mark(6);frame();assert.equal(made.length,6);
today='2026-12-31';table.refresh();frame();
tz='Europe/Paris';made=[];item('7').mark(5);frame();assert.equal(made.length,5);
tz='UTC';
openTableState('inbox',{group:'kind',layout:'cards',filters:{read:['Unread']}});
table.refresh();frame();made=[];item('8').mark(4);frame();assert.equal(made.length,4);
assert.equal([...watched].filter(n=>n.className==='note-main').length,4);
console.log('true');
""")
