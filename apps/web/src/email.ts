/** The email of one announcement or event date: who it reaches, what was sent, and the draft to send by hand. */
import {el,badge,button,note,plural,ruleFacts,table,unavailableNote,type BadgeTone,type Child} from './dom.js';
import {download,get,readOutcome} from './api.js';
import {SENDER_WORDS} from './email_choice.js';
import {skeleton} from './loading.js';
import {dockPanel} from './side_panel.js';
import {renderPager} from './table_view.js';
import type {EmailContact,EmailDeliveryRow,EmailPreview} from './generated.js';

const STATE_WORDS:Record<EmailDeliveryRow['state'],[string,BadgeTone]>={queued:['Waiting','info'],sent:['Sent','ok'],failed:['Failed','err'],draft:['Not sent · use the draft','warn']};
const DELIVERY_PAGE=50;
/** Who one announcement or event date is emailed to, who has no address, what was sent, and the draft to send by hand. */
export function emailPanel(kind:'content'|'events',id:string,title:string){
  dockPanel({key:'email',title:`Email: ${title}`,width:600,build:({body})=>{
    let page=1,turn=0;
    const load=async()=>{
      const mine=++turn,read=await readOutcome(()=>get<EmailPreview>(`/api/${kind}/${encodeURIComponent(id)}/email-preview?page=${page}&page_size=${DELIVERY_PAGE}`,{fresh:true}),()=>false);
      if(mine!==turn||!body.isConnected)return;
      if(read.status==='unavailable'){body.replaceChildren(unavailableNote('the email',read.error,{retry:()=>void load(),what:'the email'}));return;}
      const p=read.data,names=new Map([...p.recipients,...p.missing_addresses].map(c=>[c.identity_id||c.person_id,c.display_name]));
      const people=(list:EmailContact[])=>table(['Person','Address'],list.map(c=>[c.display_name,c.address||el('span',{class:'muted'},'No address')]),'Nobody.');
      const fold=(label:string,open:boolean,...inside:Child[])=>el('details',{open},el('summary',{},label),...inside);
      const pager=el('div');
      if(p.delivery_total>DELIVERY_PAGE)renderPager(pager,{hasPrevious:page>1,hasNext:page*DELIVERY_PAGE<p.delivery_total,status:`${(page-1)*DELIVERY_PAGE+1}–${Math.min(page*DELIVERY_PAGE,p.delivery_total)} of ${p.delivery_total}`,
        onPrevious:()=>{page--;void load();},onNext:()=>{page++;void load();}});
      body.replaceChildren(ruleFacts([['Sent from',SENDER_WORDS[p.sender_mode]],['Reaches',`${p.recipients.length} of ${plural(p.recipients.length+p.missing_addresses.length,'person','people')}`]]),
        ...(p.message?[note(p.message,'info')]:[]),
        ...(p.missing_addresses.length?[fold(`${p.missing_addresses.length} without an address`,true,people(p.missing_addresses))]:[]),
        fold(`${p.recipients.length} with an address`,!p.missing_addresses.length&&p.recipients.length<=10,people(p.recipients)),
        ...(p.delivery_total?[fold(`${p.delivery_total} sent or waiting`,true,table(['Person','Address','Status'],p.email_deliveries.map(r=>[names.get(r.identity_id||r.person_id)||'Unknown person',r.address,badge(...STATE_WORDS[r.state])])),pager)]:[]),
        el('div',{class:'form-footer'},button('Download draft',()=>download(p.draft_url),'secondary')));
    };
    body.append(skeleton('table','Loading the email…'));void load();
  }});
}
