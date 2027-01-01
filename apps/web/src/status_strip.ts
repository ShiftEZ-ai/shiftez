import type {Me} from './types.js';
import {button,el,formatDate,formatTime,suppressRestingHover,whenPressEnds} from './dom.js';
import {routeHash} from './routes.js';

type StatusItem={key:string;text:string;href?:string;label?:string};
type ApiStatus={status?:number;code?:string;ux?:string;retryAfter?:number|null};
const BILLING_LINK=routeHash('configuration',['plan-and-billing']);
const SUPPORT_LINK=routeHash('access',['support']);
const HOME_LINK=routeHash('home');
let strip:HTMLElement|null=null;
let account:Me|null=null;
let zone='UTC';
let leave:()=>void=()=>{};
let transient:StatusItem|null=null;
let shownKey:string|undefined;
let listening=false;

function organisationItems(me:Me):StatusItem[]{
  const org=me.organisation as Record<string,unknown>;
  const subscription=(org.subscription as Record<string,unknown>|null|undefined)||{};
  const billing=(org.billing as Record<string,unknown>|null|undefined)||{};
  const paused=!!(org.paused_at||org.paused===true||org.status==='paused');
  const status=String(org.billing_status??org.subscription_status??org.plan_status??subscription.status??billing.status??'').toLowerCase();
  const dunning=String(org.dunning_status??org.payment_status??billing.dunning_status??'').toLowerCase();
  const restricted=!!(org.restricted===true||org.access_restricted===true||org.status==='restricted');
  const rows:StatusItem[]=[];
  if(paused)rows.push({key:'paused',text:'Organisation paused. Contact an administrator.',href:BILLING_LINK,label:'Review'});
  if(restricted)rows.push({key:'restricted',text:'Access is restricted. Contact an administrator.',href:SUPPORT_LINK,label:'Get help'});
  if(['overdue','past_due','payment_due'].includes(status)||['overdue','past_due','payment_due','dunning'].includes(dunning))
    rows.push({key:'billing-overdue',text:'Billing needs attention.',href:BILLING_LINK,label:'Review'});
  if(['trial_ended','ended','plan_ended'].includes(status))rows.push({key:'billing-ended',text:'Your plan has ended. Existing data remains available.',href:BILLING_LINK,label:'Review'});
  if(['limit_reached','plan_limit_reached'].includes(status))rows.push({key:'billing-limit',text:'Plan limit reached. Review billing to add more.',href:BILLING_LINK,label:'Review'});
  return rows;
}

function supportItem(me:Me):StatusItem|null{
  const session=(me as Me & {impersonation?:{expires_at?:string;read_only?:boolean;organisation?:string;department?:string}}).impersonation;
  const access=me.support||session;
  if(!access?.expires_at)return null;
  const organisation=session?.organisation||me.organisation.name;
  const department=session?.department||me.department.name;
  return {key:'support',text:`Support access: ${organisation} · ${department} · Read only until ${formatDate(access.expires_at,zone)} ${formatTime(access.expires_at,zone)}`};
}

function draw(){
  if(!strip||!account)return;
  shownKey=transient?.key;
  const rows=[supportItem(account),...organisationItems(account),transient].filter((v):v is StatusItem=>!!v);
  const unique=[...new Map(rows.map(row=>[row.key,row])).values()];
  const wasHidden=strip.hidden;
  strip.hidden=!unique.length;
  strip.replaceChildren(...unique.map(row=>{
    const body=el('span',{'data-status-key':row.key},row.text);
    return row.href?el('a',{href:row.href,class:'status-link'},body,row.label||'Review'):body;
  }));
  if(account.support)strip.append(button('Leave',async()=>{await leave();},'secondary'));
  // Showing or hiding the shell strip shifts the workspace vertically under a resting mouse; suppress spurious hovercards until the pointer moves.
  if(strip.isConnected&&wasHidden!==strip.hidden)suppressRestingHover();
}

// The strip shifts the workspace below it. One callback per shell reads the latest warning at release,
// even if a recovery or another failure arrived during the press.
function drawTransient(){if(shownKey!==transient?.key)draw();}
function setTransient(item:StatusItem|null){
  if(transient?.key===item?.key)return;
  transient=item;
  whenPressEnds(strip?.closest('.shell')??document.body,drawTransient);
}

function listen(){
  if(listening||typeof window==='undefined')return;
  listening=true;
  window.addEventListener('api-status',event=>{
    const detail=(event as CustomEvent<ApiStatus>).detail||{};
    if(detail.ux==='maintenance'||detail.status===503){
      setTransient({key:'maintenance',text:'Service maintenance in progress. Try again in a moment.',href:HOME_LINK,label:'Retry'});
    }else if(detail.ux==='billing'){
      setTransient({key:'billing-transient',text:'Your plan does not allow this action. Review billing.',href:BILLING_LINK,label:'Review'});
    }else if(detail.ux==='permission'){
      setTransient({key:'restricted-transient',text:'This action is restricted for your access.',href:SUPPORT_LINK,label:'Get help'});
    }else if(detail.ux==='network'){
      setTransient({key:'network',text:'Connection lost. Try again when the service is reachable.',href:HOME_LINK,label:'Retry'});
    }
  });
  window.addEventListener('api-status-clear',()=>setTransient(null));
}

/** One shell-level strip for support access and organisation state. Re-rendering replaces the same logical strip. */
export function globalStatusStrip(me:Me,timezone:string,onLeave:()=>void):HTMLElement{
  account=me;zone=timezone||'UTC';leave=onLeave;listen();
  strip=el('div',{class:'support-bar global-status-strip',role:'region','aria-label':me.support?'Support access':'Organisation status',hidden:true});
  draw();
  return strip;
}

export const statusLinks={billing:BILLING_LINK,support:SUPPORT_LINK};
