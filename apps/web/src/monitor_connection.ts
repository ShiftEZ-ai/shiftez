/** System › Operations › Monitor connection: an outside uptime monitor posts its incidents here with a token. The
 *  server keeps only the token's digest, so the token is shown once, when it is made. Replacing it or turning the
 *  connection off stops the monitor that holds the old one at once and cannot be undone: both take the armed press. */
import {el,button,badge,sectionHead,note,notify,armed,showDialog,unavailableNote,type Child} from './dom.js';
import {skeleton} from './loading.js';
import {get,request,readOutcome} from './api.js';
import type {MonitorIntegrationStatus,MonitorTokenInput,MonitorTokenResult} from './generated.js';

const PATH='/api/system/monitor-integration',EVENTS_PATH='/api/system/monitor-events';
const change=(body:MonitorTokenInput)=>request<MonitorTokenResult>(PATH,{method:'PUT',body:JSON.stringify(body)});

/** A value to copy. `secret`: never in a feedback screenshot. */
function copyRow(label:string,value:string,secret=false):HTMLElement{
  const input=el('input',{type:'text',readonly:true,value,'aria-label':label,class:'mono'});
  input.addEventListener('focus',()=>input.select());
  const copy=button(`Copy ${label.toLowerCase()}`,async()=>{
    try{await navigator.clipboard.writeText(value);notify(`${label} copied.`);}
    catch{input.select();notify('Press Ctrl+C to copy the selected text.','info');}},'secondary small');
  return el('div',{class:'field span-2',...(secret?{'data-private':''}:{})},el('span',{class:'pick-label','aria-hidden':'true'},label),input,copy);
}

function tokenDialog(token:string){
  showDialog('Monitor token','Copy the token now. It is not shown again.',(body,close)=>{
    body.append(copyRow('Address',location.origin+EVENTS_PATH),copyRow('Token',token,true),
      el('p',{class:'hint'},'Set the monitor to POST JSON to the address, with the header ',el('code',{class:'mono'},'Authorization: Bearer <token>'),'.'),
      el('div',{class:'form-footer'},button('Done',close,'primary')));
  });
}

/** The panel. `changed`: runs after the connection changed. It fills itself; an answer for a panel a refresh replaced
 *  is dropped (`alive`), except a new token, which is shown wherever the person is because nothing can show it again. */
export function monitorConnection(alive:(panel:HTMLElement)=>boolean):HTMLElement{
  const body=el('div'),panel=el('section',{class:'panel monitor-connection'},sectionHead('Monitor connection'),body);
  const draw=(configured:boolean)=>{
    const actions=el('div',{class:'form-footer'});
    /** One change at a time: the other button waits for the answer. */
    const run=(data:MonitorTokenInput,said:string)=>async()=>{
      const all=[...actions.querySelectorAll('button')];all.forEach(b=>{b.disabled=true;});
      try{
        const r=await change(data);
        if(alive(panel)){draw(r.configured);body.querySelector('button')?.focus();}  // the pressed button is gone; the dialog gives focus back here
        if(r.token)tokenDialog(r.token);
        notify(said);
      }finally{all.forEach(b=>{b.disabled=false;});}
    };
    actions.append(...(configured?[
      armed(button('Replace token',run({rotate:true,reason:'Monitor token replaced'},'Token replaced. The old one no longer works.'),'secondary'),'Replace token?'),
      armed(button('Turn off',run({token:null,reason:'Monitor connection turned off'},'Monitor connection turned off.'),'ghost'),'Turn off?'),
    ]:[button('Connect a monitor',run({rotate:true,reason:'Monitor connected'},'Monitor connection turned on.'),'secondary')]));
    const facts:Child[]=[el('dt',{},'Status'),el('dd',{},configured?badge('On','ok'):badge('Off','neutral'))];
    if(configured)facts.push(el('dt',{},'Address'),el('dd',{class:'mono'},location.origin+EVENTS_PATH));
    body.replaceChildren(el('dl',{class:'request-facts'},...facts),
      ...(configured?[note('Replacing the token or turning this off stops the current monitor at once.','info')]:[]),actions);
  };
  const load=async()=>{
    body.replaceChildren(skeleton('line','Loading the monitor connection…'));
    const outcome=await readOutcome(()=>get<MonitorIntegrationStatus>(PATH,{fresh:true}),()=>false);
    if(!alive(panel))return;
    if(outcome.status==='unavailable')body.replaceChildren(unavailableNote('the monitor connection',outcome.error,{retry:()=>void load(),what:'the monitor connection'}));
    else draw(outcome.data.configured);
  };
  void load();
  return panel;
}
