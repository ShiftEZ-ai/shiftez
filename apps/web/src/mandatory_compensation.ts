import {CAPABILITY,check,el,field,note,plural,syncProblem} from './dom.js';
import {dateSetPicker} from './date_sets.js';
import {all,participationPicker,part} from './form_facts.js';
import type {Context} from './forms.js';
import {COMPENSATION_RATE_BPS_LIMITS as limits,PARTICIPATION_KINDS,type MandatoryCompensation,type TypeDefinition} from './generated.js';
import {attachEmptySetup} from './setup_guide.js';
import {PARTICIPATION} from './terms.js';

const validRate=(bps:number)=>Number.isInteger(bps)&&bps>=limits.min&&bps<=limits.max;
const roleOf=(value:string)=>PARTICIPATION_KINDS.find(role=>role===value);
function knownTerms({date_set_id,participation,overtime_rate_bps,...unknown}:MandatoryCompensation){
  return typeof date_set_id==='string'&&date_set_id&&roleOf(participation)&&validRate(overtime_rate_bps)&&!Object.keys(unknown).length;
}

// Keep the contractual integer throughout. The decimal point is only for display.
function totalRate(bps:number){
  const digits=String(bps).padStart(3,'0');
  return digits.slice(0,-2)+'.'+digits.slice(-2)+'% of ordinary pay, including base pay';
}

export function compensationSummary(value:TypeDefinition['mandatory_compensation'],name:(id:string)=>string|undefined){
  if(value==null)return 'None';
  if(!knownTerms(value))return 'Terms unavailable';
  return [name(value.date_set_id)||'Date set unavailable',PARTICIPATION[value.participation],
    plural(value.overtime_rate_bps,'basis point'),totalRate(value.overtime_rate_bps)].join(' · ');
}

export function compensationFields(ctx:Context,stored:TypeDefinition['mandatory_compensation'],eligible:()=>boolean){
  const authorised=()=>ctx.permits(CAPABILITY.ADMIN)&&ctx.permits(CAPABILITY.PUBLICATIONS_READ_TEAM);
  if(!authorised())return;
  const sets=all(ctx,'date_sets').filter(r=>r.active&&r.entries?.length);
  // A newer contract or a missing reference must survive an unrelated edit without being reconstructed.
  if(stored!=null&&(!knownTerms(stored)||!sets.some(s=>s.id===stored.date_set_id))){
    return {wrap:note('Mandatory compensation cannot be edited here. Saving keeps the existing terms.','warning')};
  }
  const toggle=check(stored?'Clear mandatory compensation':'Set mandatory compensation');
  toggle.wrap.classList.add('span-2');
  const dates=dateSetPicker(sets,stored?.date_set_id,false);
  attachEmptySetup(ctx,dates,'date_sets','',false);
  if(!sets.length)dates.wrap.append(el('small',{class:'hint'},'Add an active date set with at least one entry in Holidays & dates off.'));
  const role=participationPicker(stored?.participation);
  const rate=field('Total rate in basis points','text',stored?.overtime_rate_bps??'',{inputmode:'numeric',autocomplete:'off',required:true});
  const equivalent=el('small',{class:'hint',id:rate.input.id+'-total','aria-live':'polite'});
  rate.input.setAttribute('aria-describedby',equivalent.id);
  rate.wrap.classList.add('span-2');rate.wrap.append(equivalent);
  const wrap=part('Mandatory compensation','Applies to regular placements in the selected role on local duty start dates in this set. Voluntary overtime is separate.',
    toggle.wrap,dates.wrap,role.wrap,rate.wrap);
  const enabled=()=>stored?!toggle.input.checked:toggle.input.checked;
  const rateValue=()=>/^\d+$/.test(rate.input.value)?Number(rate.input.value):NaN;
  function showRate(){
    const bps=rateValue();
    rate.input.setCustomValidity(rate.input.value&&!validRate(bps)?`Enter a whole number from ${limits.min} to ${limits.max}.`:'');
    equivalent.textContent=validRate(bps)?totalRate(bps):rate.input.value?'':'10,000 basis points = '+totalRate(10000);
  }
  function sync(){
    wrap.hidden=!eligible()&&!stored&&!enabled();
    toggle.input.setCustomValidity(enabled()&&!eligible()?'Choose a staffed duty without extra cover or remove mandatory compensation.':'');
    syncProblem(toggle.input);
    for(const f of [dates,role,rate])f.wrap.hidden=f.input.disabled=!enabled();
  }
  toggle.input.addEventListener('change',sync);
  rate.input.addEventListener('input',showRate);rate.input.addEventListener('change',showRate);showRate();sync();
  function read():Pick<TypeDefinition,'mandatory_compensation'>{
    if(!authorised())return {};
    if(!enabled())return stored?{mandatory_compensation:null}:{};
    const date_set_id=dates.input.value,participation=roleOf(role.input.value),overtime_rate_bps=rateValue();
    if(!eligible()||!sets.some(s=>s.id===date_set_id)||!participation||!validRate(overtime_rate_bps))
      throw new Error('Check the duty type, date set, participation role and total rate.');
    if(stored&&stored.date_set_id===date_set_id&&stored.participation===participation&&stored.overtime_rate_bps===overtime_rate_bps)return {};
    return {mandatory_compensation:{date_set_id,participation,overtime_rate_bps}};
  }
  return {wrap,sync,read};
}
