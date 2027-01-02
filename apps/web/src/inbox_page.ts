/** Inbox page (notifications & announcements). Loaded on first visit via page_code.ts (inboxCode). */
import {background,forgetInflight,get,newest,sessionChanged,sessionKey} from './api.js';
import {CAPABILITY,button,couldntLoad,departmentToday,el,formButton,formatDate,iconButton,notify,pageListFailed,phoneQuery,reportError,sectionHead,toLocal,withIcon,type IconName} from './dom.js';
import type {Context} from './forms.js';
import type {NotificationList} from './generated.js';
import {catalogueForm} from './openers.js';
import {dataTable,openFiltered,renderMorePager,tableFilters,tableSearch} from './table_view.js';
import type {Me,Row} from './types.js';

export type InboxHost={
  me:()=>Me;
  ctx:()=>Context;
  permits:(...caps:string[])=>boolean;
  zone:()=>string;
  seenUnread:()=>number|null;
  seenActivity:()=>number|null;
  renderSerial:()=>number;
  inboxUnreadOnly:(filters?:Record<string,string[]>)=>boolean;
  inboxSearchQuery:()=>string;
  inboxPath:(offset?:number,unread?:boolean,limit?:number)=>string;
  inboxSig:(page:NotificationList,first?:Row[])=>string;
  takePending:(path:string)=>NotificationList|null;
  defaulted:()=>string;
  setDefaulted:(id:string)=>void;
  setPulseKey:(key:{activity:number|null;unread:number})=>void;
  setSnapshot:(sig:string)=>void;
  ackAll:()=>Promise<unknown>;
  noteItem:(n:Row,after:(saved:Row)=>void,tag?:'li'|'div')=>HTMLElement;
  noteKindOf:(n:Row)=>[IconName,string,string];
  noteRead:(n:Row)=>boolean;
  showUnread:(n:number)=>void;
  refresh:()=>Promise<void>;
  renderPage:()=>Promise<void>;
};

const inboxRead=newest((path:string)=>get<NotificationList>(path));

export async function inboxPage(target:HTMLElement,host:InboxHost){
  const {ctx,permits,zone,inboxUnreadOnly,inboxSearchQuery,inboxPath,inboxSig,ackAll,noteItem,noteKindOf,noteRead,showUnread,refresh,renderPage}=host;
  const me=host.me();
  const initialFilters=tableFilters('inbox'),wantDefaultUnread=host.defaulted()!==me.identity_id;
  const startUnread=wantDefaultUnread?host.seenUnread()!==0:inboxUnreadOnly(initialFilters);
  let readPath=inboxPath(0,startUnread);
  let page=host.takePending(readPath)??await get<NotificationList>(readPath,{fresh:true});  // opened: asks the server, never what was kept
  let unread=page.unread_total??0;
  const {read,...rest}=initialFilters;
  const countCache=new Map<string,number>(),pendingCounts=new Set<string>();
  const rememberTotals=(unreadOnly:boolean,r:NotificationList,q=inboxSearchQuery())=>{
    countCache.set(unreadOnly+':'+q,r.total??r.notifications.length);
    if(!q)countCache.set('true:',r.unread_total??0);};
  rememberTotals(startUnread,page);
  // Opens on what is unread (once per account); with nothing unread, an Unread-only filter would hide everything.
  if(!unread){
    if(read?.join()==='Unread')openFiltered('inbox',rest,tableSearch('inbox'));
    if(startUnread){readPath=inboxPath(0,false);page=await get<NotificationList>(readPath);unread=page.unread_total??0;rememberTotals(false,page);}
  }else if(wantDefaultUnread){
    openFiltered('inbox',{...rest,read:['Unread']},tableSearch('inbox'));
    if(!startUnread){readPath=inboxPath(0,true);page=await get<NotificationList>(readPath);unread=page.unread_total??0;rememberTotals(true,page);}
  }
  host.setDefaulted(me.identity_id);
  // The first stream pulse can arrive after this fresh read. Compare it with the list we just opened.
  host.setPulseKey({activity:host.seenActivity(),unread});
  // `totals`: the server's counts for the latest read (maintenance); `messages`: every page read so far.
  const messages:Row[]=[...page.notifications];let totals=page;
  let firstSize=page.limit??page.notifications.length;host.setSnapshot(inboxSig(page));
  // Announcements are written here too: to everyone, or to roles, ranks, clinics, programmes, tags, skills or named people.
  target.append(sectionHead('Inbox','',permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR)?withIcon(formButton('New announcement',()=>catalogueForm(ctx(),'department_content'),'primary'),'plus'):null,
    unread?(phoneQuery.matches?(label:string,name:IconName,run:()=>unknown)=>iconButton(label,name,run,{once:true}):(label:string,_:IconName,run:()=>unknown)=>button(label,run,'secondary'))('Mark all as read','check',async()=>{await ackAll();await refresh();notify('All notifications marked as read.');}):null));
  const today=departmentToday(),yesterday=toLocal(new Date(Date.now()-864e5).toISOString(),zone()).slice(0,10);
  const day=(n:Row)=>{const d=toLocal(n.created_at,zone()).slice(0,10);return d===today?'Today':d===yesterday?'Yesterday':formatDate(d,zone());};
  // maintenance/maintenance: the list says how many of the server's total it shows, and reads the next page on request.
  const more=el('div',{class:'dt-pager inbox-more'});
  const sayMore=()=>renderMorePager(more,{show:!!totals.has_more,
    status:`Showing ${messages.length.toLocaleString('en-GB')} of ${(totals.total??messages.length).toLocaleString('en-GB')} notifications.`,
    label:'Show more',onMore:()=>void loadMore(),buttonClass:'ghost small'});
  sayMore();
  let loadedPath=readPath,requestedPath=readPath,reading=0,latestRead=0,loadingMore=false;
  let inflight:Promise<unknown>|null=null;
  const loadMore=async()=>{if(loadingMore||reading||loadedPath!==inboxPath())return;
    const offset=messages.length,path=inboxPath(offset),unreadOnly=inboxUnreadOnly(),q=inboxSearchQuery();
    const mine=latestRead,serial=host.renderSerial(),session=sessionKey();loadingMore=true;
    const current=()=>mine===latestRead&&serial===host.renderSerial()&&session===sessionKey()&&target.isConnected&&path===inboxPath(offset);
    try{const r=await get<NotificationList>(path);
      if(!current()||messages.length!==offset)return;
      // Offsets may have shifted. Restart at page one without joining a check from before the change.
      if(r.total!==totals.total||r.unread_total!==totals.unread_total){forgetInflight(loadedPath);await renderPage();return;}
      const fillingFirst=messages.length<firstSize;
      const have=new Set(messages.map(n=>n.id));messages.push(...r.notifications.filter(n=>!have.has(n.id)));totals=r;
      if(fillingFirst)host.setSnapshot(inboxSig(totals,messages.slice(0,firstSize)));
      rememberTotals(unreadOnly,r,q);sayMore();table.refresh(true);}
    catch(e){if(current()&&!sessionChanged(e)&&!pageListFailed(e,target))reportError(e,couldntLoad('more notifications')+' ');}
    finally{loadingMore=false;}};
  // Changing Unread/All or search reads from the server and refills this list in place; an older answer is dropped.
  const reload=()=>{const path=inboxPath();
    if(path===requestedPath)return inflight??undefined;
    requestedPath=path;const unreadOnly=inboxUnreadOnly(),q=inboxSearchQuery(),mine=reading=++latestRead;more.hidden=true;
    const run=inboxRead(path).then(r=>{if(reading===mine)reading=0;
      if(!r||path!==inboxPath()||!target.isConnected)return;
      loadedPath=path;messages.splice(0,messages.length,...r.notifications);totals=r;
      rememberTotals(unreadOnly,r,q);firstSize=r.limit??r.notifications.length;host.setSnapshot(inboxSig(r));sayMore();table.refresh(true);},
      e=>{if(reading===mine)reading=0;if(requestedPath===path)requestedPath=loadedPath;sayMore();
        if(!sessionChanged(e)&&target.isConnected&&!pageListFailed(e,target))reportError(e,couldntLoad('notifications')+' ');return false;})
      .finally(()=>{if(inflight===run)inflight=null;});
    inflight=run;return run;};
  const viewCount=(unreadOnly:boolean):number|undefined=>{const q=inboxSearchQuery();
    if(unreadOnly&&!q)return totals.unread_total;
    const key=unreadOnly+':'+q;if(countCache.has(key))return countCache.get(key);
    if(!pendingCounts.has(key)){pendingCounts.add(key);
      void background<NotificationList>(inboxPath(0,unreadOnly,1)).then(r=>{pendingCounts.delete(key);
        // Kept also while the page is still being built: dropped, it was asked for again at the next press.
        countCache.set(key,r.total??r.notifications.length);
        if(!q&&typeof r.unread_total==='number')countCache.set('true:',r.unread_total);table.refreshToolbar();},
        ()=>{pendingCounts.delete(key);});}
    return undefined;};
  const table=dataTable<Row>({id:'inbox',noun:['notification','notifications'],rows:messages,rowId:n=>n.id,searchLabel:'Search notifications',searchPlaceholder:'Title or message',
    searchIn:'notifications',onFilter:reload,onSearch:reload,loading:()=>reading>0,serverPaged:true,serverTotal:()=>totals.total??messages.length,  // every page read is drawn; Show more reads the next
    empty:['Your inbox is clear',''],
    // Cards grouped by day, newest first.
    defaults:{layout:'cards',group:'day',sort:['day','desc']},
    // The server's counts for both views (without capping either at one page of rows).
    views:()=>[{label:'All notifications',filters:{} as Record<string,string[]>,count:viewCount(false)},{label:'Unread',filters:{read:['Unread']},count:viewCount(true)}],
    columns:[
      {key:'note',label:'Notification',text:n=>`${n.title} ${n.message}`,cell:n=>noteItem(n,saved=>marked(n,saved),'div')},
      {key:'day',label:'Day',hidden:true,ordered:true,facet:day,sort:n=>String(n.created_at),cell:()=>null},
      {key:'kind',label:'Kind',hidden:true,facet:n=>noteKindOf(n)[2],cell:()=>null},
      {key:'read',label:'Read',hidden:true,facet:n=>noteRead(n)?'Read':'Unread',options:['Unread','Read'],cell:()=>null},
    ]});
  // One marked read here changes its card and the counts, and the reply holds both: nothing is read or drawn again. When it
  // moved more than that one (a reminder of the same announcement), or was the last unread, the page is drawn from a new read.
  function marked(n:Row,saved:Row){
    const row=saved.notification as Row|undefined,at=messages.findIndex(x=>x.id===n.id),left=saved.unread_total;
    if(!row||at<0||reading||loadingMore||!left||Number(totals.unread_total)-left!==(noteRead(n)?0:1)){void refresh();return;}
    const unreadOnly=inboxUnreadOnly(),gone=unreadOnly&&!noteRead(n);
    if(gone)messages.splice(at,1);else messages[at]=row;
    totals={...totals,unread_total:left,total:totals.total===undefined?undefined:totals.total-(gone?1:0)};
    host.setSnapshot(inboxSig(totals,messages.slice(0,firstSize)));
    for(const key of [...countCache.keys()])if(key.startsWith('true:'))countCache.delete(key);
    rememberTotals(unreadOnly,totals);showUnread(left);sayMore();table.refresh();
    if(!document.activeElement||document.activeElement===document.body){
      const items=target.querySelectorAll<HTMLElement>('.note-main');items[Math.min(at,items.length-1)]?.focus({preventScroll:true});}
  }
  target.append(el('section',{class:'panel inbox-panel'},table.root,more));
  // Opened on Unread or a saved view changed the server query: read again for what is shown.
  if(page&&inboxPath()!==loadedPath)void reload();
}
