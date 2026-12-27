/** Whether one announcement or event is also emailed, and from where; and the words for how the department sends. */
import {el,couldntLoad,note,select,type Choice} from './dom.js';
import {get} from './api.js';
import type {EmailOptions} from './generated.js';

type Sender=EmailOptions['default_sender'];
export const SENDER_WORDS:Record<Sender,string>={smtp:'The department address',microsoft:'The sender’s own Microsoft mailbox'};
export const choicesOf=<K extends string>(words:Record<K,string>):Choice[]=>(Object.entries(words) as [K,string][]).map(([value,label])=>({value,label}));

export const emailOptions=()=>get<EmailOptions>('/api/email/options',{fresh:true});
export interface EmailChoiceValue{also_email?:boolean|null;email_sender?:Sender|null;email_sender_identity_id?:string|null}
/** Whether one announcement or event is also emailed, and from where. It fills itself: nothing is shown while the
 *  department sends no email, and `read` gives back what was saved until there is something to choose. `inherits`: what
 *  "As usual" follows. */
export function emailChoice(given:EmailChoiceValue|undefined,inherits:(o:EmailOptions)=>string):{root:HTMLElement;read:()=>EmailChoiceValue}{
  const root=el('div',{class:'span-2 form-grid',hidden:true});
  let read=():EmailChoiceValue=>({...(given?.also_email!==undefined?{also_email:given.also_email}:{}),...(given?.email_sender!==undefined?{email_sender:given.email_sender}:{})});
  void emailOptions().then(o=>{
    // An item names its own way of sending only while there are two: a choice kept from then goes back to the usual.
    const saved=given?.email_sender??null,was=o.senders.length>1?saved:null;
    if(saved&&!was)read=()=>({also_email:given!.also_email,email_sender:null,email_sender_identity_id:null});
    if(!o.senders.length)return;
    const send=select('Email',[{value:'usual',label:inherits(o)},{value:'yes',label:'Also send by email'},{value:'no',label:'Do not email'}],given?.also_email==null?'usual':given.also_email?'yes':'no');
    const from=o.senders.length>1?select('Emails are sent from',[{value:'usual',label:`As usual (${SENDER_WORDS[o.default_sender]})`},...choicesOf(SENDER_WORDS)],given?.email_sender||'usual'):null;
    const sync=()=>{if(from)from.wrap.hidden=send.input.value==='no';};send.input.addEventListener('change',sync);sync();
    root.append(send.wrap,...(from?[from.wrap]:[]));root.hidden=false;
    read=()=>{
      const sender=from?(from.input.value==='usual'?null:from.input.value) as Sender|null:was;
      // Another way of sending starts from whoever chooses it: the mailbox picked for the earlier one does not carry over.
      return {also_email:send.input.value==='usual'?null:send.input.value==='yes',email_sender:sender,...(sender===saved?{}:{email_sender_identity_id:null})};};
  },()=>{root.replaceChildren(note(`${couldntLoad('the email choices')} What was saved is kept.`,'warning'));root.hidden=false;});
  return {root,read:()=>read()};
}
