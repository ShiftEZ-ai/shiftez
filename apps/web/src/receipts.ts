/** Who a message or event reached: one page of recipients at a time, as the server keeps them (announcement_receipts).
 *  The counts are the server's for everyone it is for now; a row for somebody it is no longer for says so. */
import {el,badge,button,notify,table,formatDate,formatTime,readFailed,type BadgeTone,type Child} from './dom.js';
import {command,get,sessionChanged} from './api.js';
import {skeleton} from './loading.js';
import {dockPanel} from './side_panel.js';
import {renderPager} from './table_view.js';
import type {EventReceiptList,EventReceiptRow} from './generated.js';

export const ANSWER_WORDS:Record<NonNullable<EventReceiptRow['response']>,string>={going:'Going',not_going:'Not going'};
const PAGE_SIZE=50;
/** What the counts say in words, most telling first. `answers`: the event asks who is going. */
export function countWords(c:Partial<EventReceiptList['counts']>,o:{answers?:boolean;acknowledge?:boolean}={}):string[]{
  const of=c.audience??0;
  return [...(o.answers?[`${c.going??0} going`,`${c.not_going??0} not going`]:[]),`${c.read??0} of ${of} read`,...(o.acknowledge?[`${c.acknowledged??0} of ${of} acknowledged`]:[])];
}

export function receiptsPanel(o:{title:string;path:string;zone:string;answers?:boolean;acknowledge?:boolean;
  /** Buttons under the list (e.g. Remind the rest); called again with each page's counts. */actions?:(counts:EventReceiptList['counts'],reload:()=>Promise<void>)=>Child[]}){
  const when=(v?:string|null)=>v?`${formatDate(v,o.zone)} ${formatTime(v,o.zone)}`:'';
  dockPanel({key:'receipts',title:o.title,width:600,build:({body})=>{
    const summary=el('p',{class:'muted',role:'status'}),list=el('div'),pager=el('div'),actions=el('div',{class:'form-footer'});
    body.append(summary,list,pager,actions);let page=1,turn=0;
    const load=async()=>{
      const mine=++turn;list.replaceChildren(skeleton('table','Loading who it reached…'));
      try{
        const r=await get<EventReceiptList>(`${o.path}?page=${page}&page_size=${PAGE_SIZE}`,{fresh:true});
        if(mine!==turn||!list.isConnected)return;
        summary.textContent=countWords(r.counts,o).join(' · ');
        const state=(row:EventReceiptRow):[string,BadgeTone]=>row.acknowledged_at?['Acknowledged','ok']:row.read_at?['Read','ok']:row.delivered_at?['Sent','info']:['Not sent yet','neutral'];
        list.replaceChildren(table(['Person',...(o.answers?['Answer']:[]),'Status','When'],r.receipts.map(row=>[
          el('span',{},String(row.person?.display_name||row.identity?.display_name||'Unknown person'),row.in_audience?null:el('small',{class:'muted'},' · no longer in its audience')),
          ...(o.answers?[row.response?badge(ANSWER_WORDS[row.response],row.response==='going'?'ok':'neutral'):el('span',{class:'muted'},'No answer')]:[]),
          badge(...state(row)),when(row.acknowledged_at||row.read_at||row.delivered_at)]),'Nobody has been sent it yet.'));
        renderPager(pager,{hasPrevious:page>1,hasNext:page*PAGE_SIZE<r.total,status:`${(page-1)*PAGE_SIZE+(r.total?1:0)}–${Math.min(page*PAGE_SIZE,r.total)} of ${r.total}`,
          onPrevious:()=>{page--;void load();},onNext:()=>{page++;void load();}});
        actions.replaceChildren(...(o.actions?.(r.counts,load)||[]).filter((x):x is Node=>x instanceof Node));
      }catch(e){if(mine!==turn||sessionChanged(e))return;list.replaceChildren(readFailed('who it reached',e as Error,()=>void load()));}
    };
    void load();
  }});
}

/** Who an announcement reached, with a reminder for the ones left: the unread, or the ones who have not acknowledged. */
export function announcementReceipts(row:{id:string;revision:number;name?:string;importance?:string},zone:string){
  const acknowledge=row.importance==='must_acknowledge';
  receiptsPanel({title:row.name||'',path:`/api/content/${encodeURIComponent(row.id)}/receipts`,zone,acknowledge,actions:(c,reload)=>{
    const left=(c.audience??0)-((acknowledge?c.acknowledged:c.read)??0);
    return left>0?[button(`Remind the other ${left}`,async()=>{
      const r=await command<{reminded:number}>('department_content.remind',{reason:'Reminder'},row.id,row.revision);
      notify(r.reminded?`Reminder sent to ${r.reminded}.`:'Nobody is left to remind.');await reload();},'secondary')]:[];}});
}
