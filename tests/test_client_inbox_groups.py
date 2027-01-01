"""Exercise Inbox paging and mark callbacks with the real table and controlled day boundaries."""
from .test_client_kept_lists import app, run


def run_groups(client_modules, scenario):
    page = app(client_modules, r'\n(let inboxSnapshot = .*?async function inboxPage\(target\) \{.*?\n\})\n')
    age = app(client_modules, r'\n(function ago\(.*?\n\})\n')
    assert run(client_modules, r"""
import assert from 'node:assert/strict';
let now='2026-12-31T23:30:00Z';
Date.now=()=>Date.parse(now);
Object.defineProperty(N.prototype,'placeholder',{get(){return this.attrs.placeholder||'';},set(v){this.attrs.placeholder=v;}});
const watched=new Set(),frames=[];
globalThis.ResizeObserver=class{observe(n){watched.add(n);}unobserve(n){watched.delete(n);}};
globalThis.requestAnimationFrame=f=>frames.push(f);
const frame=()=>{while(frames.length)frames.shift()();};
globalThis.fetch=async()=>json({views:[]});
const {el,formatDate,toLocal,phoneQuery}=await at('dom.js'),{observeSize}=await at('loading.js');
const {addDays}=await at('planner_logic.js');
const {newest}=await at('api.js');
const {dataTable:create,tableFilters,tableSearch,tableSearchOptions,openFiltered,openTableState}=await at('table_view.js');
let spec,table,pager,tz='UTC',made=[],policy='First',replace=false;
const dataTable=s=>{spec=s;return table=create(s);},renderMorePager=(_,p)=>{pager=p;};
const zone=()=>tz,departmentToday=()=>toLocal(now,tz).slice(0,10),me={identity_id:'staff'},seenActivity=1,seenUnread=9,renderSerial=1,
  searchParam=()=>'',sessionKey=()=>1,sectionHead=()=>el('header',{}),CAPABILITY={},permits=()=>false,
  button=()=>{},showUnread=()=>{},noteRead=n=>!!n.read_at,noteKindOf=n=>['','',n.kind],sessionChanged=()=>false,
  pageListFailed=()=>false,couldntLoad=()=>'',reportError=e=>{throw e;};
const rows=[31,30,29,28,27,26,26,25,24].map((day,i)=>({id:String(i),created_at:'2026-12-'+day+'T12:00:00Z',
  title:'Message '+i,kind:['announcement','event','rule','request'][i]||'event',replace_action:i===3?{}:null}));
let get=async path=>{
  const offset=Number(new URL(path,'https://example.test').searchParams.get('offset')),limit=6;
  return {notifications:structuredClone(rows.slice(offset,offset+limit)),limit,total:9,unread_total:9,has_more:offset===0};
};
let background=get;
const noteItem=(n,after,tag,days)=>{
  made.push(n.id);
  const b=el('button',{class:'note-main'},n.kind==='rule'?policy:n.replace_action&&replace?'Replace':n.title);
  b.age=ago(n.created_at,days);
  b.mark=left=>after({notification:{...n,read_at:'read'},unread_total:left});
  observeSize(b,()=>{});return b;
};
""" + age + '\n' + page + r"""
const target=el('main',{});document.body.append(target);
const items=()=>target.querySelectorAll('.note-main'),item=id=>items().find(b=>b.closest('article').dataset.row===id);
const headings=()=>target.querySelectorAll('.dt-group-toggle').map(g=>g.querySelector('strong').textContent);
""" + scenario + """
console.log('true');
""")


def test_only_unchanged_inbox_days_stay_mounted(client_modules):
    run_groups(client_modules, r"""
await inboxPage(target);await settle();frame();
assert.equal(items().length,6);
assert.deepEqual(headings().slice(0,2),['Today','Yesterday']);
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
now='2027-01-01T00:30:00Z';made=[];item('6').mark(6);frame();assert.equal(made.length,6);
assert.deepEqual(headings().slice(0,2),['Yesterday','30 Dec 2026']);
assert.equal(item('0').age,'Yesterday');
now='2026-12-31T23:30:00Z';table.refresh();frame();
assert.deepEqual(headings().slice(0,2),['Today','Yesterday']);
tz='Europe/Paris';made=[];item('7').mark(5);frame();assert.equal(made.length,5);
assert.deepEqual(headings().slice(0,2),['Yesterday','30 Dec 2026']);
tz='UTC';
openTableState('inbox',{group:'kind',layout:'cards',filters:{read:['Unread']}});
table.refresh();frame();made=[];item('8').mark(4);frame();assert.equal(made.length,4);
assert.equal([...watched].filter(n=>n.className==='note-main').length,4);
""")


def test_inbox_day_filter_and_headers_follow_the_department_calendar(client_modules):
    run_groups(client_modules, r"""
// 00:30 on 30 March. A fixed 24 hours earlier would be 23:30 on 28 March.
tz='Europe/London';now='2026-03-29T23:30:00Z';
rows.forEach((n,i)=>n.created_at='2026-03-'+(29-i)+'T12:00:00Z');
await inboxPage(target);await settle();frame();
assert.deepEqual(headings().slice(0,2),['Yesterday','28 Mar 2026']);
assert.equal(item('0').age,'Yesterday');
now='2026-03-30T23:30:00Z';pager.onMore();await settle();frame();
assert.deepEqual(headings().slice(0,2),['29 Mar 2026','28 Mar 2026']);
tz='UTC';table.setFilter('day',['Yesterday']);frame();
assert.deepEqual(headings(),['Yesterday']);assert.deepEqual(items().map(b=>b.textContent),['Message 0']);
tz='Europe/London';table.refresh();frame();
assert.deepEqual(headings(),[]);assert.deepEqual(items(),[]);
""")


def test_saved_inbox_day_filter_while_the_all_count_is_pending(client_modules):
    run_groups(client_modules, r"""
const {setTableAccount}=await at('table_view.js');
setTableAccount('staff','department');inboxDefaulted=me.identity_id;
const filters={day:['Yesterday'],read:['Unread']},definition={filters,group:'day',layout:'cards',hidden:[],sort:['day','desc'],q:''};
localStorage.setItem('rota.table.staff.department.inbox',JSON.stringify({...definition,viewId:'saved',chosen:true}));
const all=Promise.withResolvers(),saved=Promise.withResolvers();
background=()=>all.promise;globalThis.fetch=()=>saved.promise;
await inboxPage(target);await settle();
const toggle=target.querySelector('.dt-saved');
assert.ok(toggle.disabled);assert.equal(items().length,0);
saved.resolve(json({views:[{id:'saved',name:'Earlier',revision:1,definition}]}));await settle();frame();
assert.ok(!toggle.disabled);assert.deepEqual(tableFilters('inbox'),filters);
assert.deepEqual(headings(),['Yesterday']);assert.deepEqual(items().map(n=>n.textContent),['Message 1']);
// The menu counts matching loaded rows until the server's All count arrives.
assert.equal(spec.views()[0].count,undefined);toggle.click();await settle();
const menu=()=>document.body.querySelector('.dt-saved-menu').textContent;
assert.match(menu(),/All notifications\s*1/);
all.resolve({total:9});await settle();assert.match(menu(),/All notifications\s*9/);
now='2027-01-01T00:30:00Z';table.refresh();
assert.deepEqual(headings(),['Yesterday']);assert.deepEqual(items().map(n=>n.textContent),['Message 0']);
""")


def test_inbox_switches_ignore_old_count_and_filter_replies(client_modules):
    run_groups(client_modules, r"""
const all=Promise.withResolvers(),older=Promise.withResolvers(),read=get;
background=()=>all.promise;
await inboxPage(target);await settle();frame();
const busy=()=>target.querySelector('.dt-body').getAttribute('aria-busy');
get=()=>older.promise;
table.setFilter('read',[]);assert.equal(busy(),'true');
get=read;table.setFilter('read',['Unread']);await settle();frame();
assert.equal(busy(),'false');
older.reject(Error('superseded'));await settle();frame();
assert.equal(busy(),'false');assert.deepEqual(tableFilters('inbox').read,['Unread']);
table.setFilter('read',[]);await settle();frame();
const kept=item('1');kept.focus();
all.resolve({total:8,unread_total:8});await settle();frame();
assert.deepEqual(spec.views().map(v=>v.count),[9,9]);
assert.equal(busy(),'false');assert.equal(pager.status,'Showing 6 of 9 notifications.');
assert.ok(kept.isConnected&&document.activeElement===kept);
""")


def test_paging_inbox_table_after_midnight_replaces_old_headings(client_modules):
    run_groups(client_modules, r"""
Object.defineProperties(N.prototype,{
  tHead:{get(){return this.querySelector('thead');}},rows:{get(){return this.querySelectorAll('tr');}},
  cells:{get(){return this.querySelectorAll(':scope>th,td');}},
});
N.prototype.replaceChild=function(next,old){old.replaceWith(next);return old;};
await inboxPage(target);await settle();frame();
openTableState('inbox',{group:'day',layout:'table',filters:{read:['Unread']}});
table.refresh();frame();
assert.deepEqual(headings().slice(0,2),['Today','Yesterday']);
now='2027-01-01T00:30:00Z';pager.onMore();await settle();frame();
assert.deepEqual(headings().slice(0,2),['Yesterday','30 Dec 2026']);
assert.equal(items().length,9);
""")
