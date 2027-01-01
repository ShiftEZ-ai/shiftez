import {choices,isChoice,readStatus,sendReport} from './public_status.js';
import {timedOutWords} from './loading.js';

const summary=document.querySelector('#summary')!;
const checks=document.querySelector<HTMLElement>('#checks')!;
const refresh=document.querySelector<HTMLButtonElement>('#refresh')!;
function row(name:string,state:string,tone:string,period?:string){
  const item=document.createElement('li'),badge=document.createElement('span');
  badge.textContent=state;
  badge.className='badge '+tone;
  item.append(name,badge);
  if(period){
    const time=document.createElement('small');
    time.textContent=period;
    item.append(time);
  }
  return item;
}
async function load(){
  refresh.disabled=true;
  checks.hidden=true;
  summary.textContent='Checking service…';
  try{
    const {observed,summary:headline,services,updates}=await readStatus();
    document.querySelector('#observed')!.textContent='Checked '+observed;
    document.querySelector('#components')!.replaceChildren(...services.map(s=>
      row(s.name,s.state,s.tone==='operational'?'ok':s.tone==='outage'?'err':'neutral')));
    document.querySelector('#notices')!.replaceChildren(...updates.map(n=>row(n.name,n.state,'info',n.window)));
    document.querySelector<HTMLElement>('#updates')!.hidden=!updates.length;
    checks.hidden=false;
    summary.textContent=headline;
  }catch(error){
    summary.textContent=!navigator.onLine?'Offline. Reconnect and refresh.':
      error instanceof DOMException&&error.name==='TimeoutError'?timedOutWords():'Service checks unavailable. Refresh to try again.';
  }finally{
    refresh.disabled=false;
  }
}

const form=document.querySelector('form')!;
const submit=form.querySelector('button')!;
const result=document.querySelector<HTMLElement>('#result')!;
function field<T extends string>(name:string,options:Record<T,string>){
  const input=form.querySelector<HTMLSelectElement>('#'+name)!;
  const empty=new Option('Choose…','',true,true);
  empty.disabled=true;
  empty.hidden=true;
  input.add(empty);
  for(const [value,label] of Object.entries<string>(options))input.add(new Option(label,value));
  const error=document.createElement('small');
  error.id=name+'-error';
  error.textContent='Choose an option.';
  error.hidden=true;
  input.after(error);
  function selected(){
    const value=input.value,valid=isChoice(options,value);
    error.hidden=valid;
    if(valid){
      input.removeAttribute('aria-invalid');
      input.removeAttribute('aria-describedby');
      return value;
    }
    input.setAttribute('aria-invalid','true');
    input.setAttribute('aria-describedby',error.id);
  }
  input.addEventListener('change',selected);
  return selected;
}
const type=field('kind',choices.kind),affected=field('area',choices.area),problem=field('symptom',choices.symptom);
form.addEventListener('submit',async event=>{
  event.preventDefault();
  if(submit.disabled)return;
  const kind=type(),area=affected(),symptom=problem();
  if(!kind||!area||!symptom){
    form.querySelector<HTMLElement>('[aria-invalid=true]')?.focus();
    return;
  }
  if(!navigator.onLine){
    result.textContent='Offline. Reconnect before sending your report.';
    return;
  }
  const controls=form.querySelectorAll('select,button');
  const disabled=(value:boolean)=>controls.forEach(control=>control.toggleAttribute('disabled',value));
  disabled(true);
  result.textContent='Sending report…';
  try{
    const receipt=await sendReport({kind,area,symptom});
    if(receipt.limited){
      result.textContent='Too many reports. Try again later.';
      disabled(false);
    }else{
      form.hidden=true;
      result.textContent='Report received '+receipt.received+'. Reference '+receipt.id;
    }
  }catch{
    result.textContent='Delivery uncertain. Your report may have arrived. Avoid sending it again.';
  }
  result.focus();
});
form.hidden=false;
refresh.addEventListener('click',load);
void load();
