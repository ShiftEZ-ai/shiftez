/** What the details panel (details.ts) shows for a rule and for one of its lines: what it says, whom it covers, its
 *  history and its exceptions, read only. Changing a rule stays on Rules, where every change is checked and proposed:
 *  "Open in Rules" goes there. Nothing is worked out here: the catalogue read says the rule, the server's reach who. */
import {bidi,button,departmentToday,el,emptyLine,labelOf,plural,CAPABILITY} from './dom.js';
import type {Context} from './forms.js';
import {levelBadge} from './rule_view.js';
import {countWords,effectiveOf,isOn,learnValidity,linesOf,namer,readRuleCatalogue,ruleHistory,ruleLevels,settingsOf,unitText,unitWords,noLimitWords,validText,valuesOf,whoWins,daysText,numbersText,appliesWord,type Entry} from './rule_catalogue.js';
import {reachOf,readsReach,savedReach} from './rule_line_reach.js';
import {detailsChips,openDetails,provideDetails,type DetailsBody,type DetailsView} from './details.js';
import {capped,detailsKindOfField,facts,peopleList,reading,recordChip,section} from './details_records.js';
import type {RuleLine} from './generated.js';
import type {Row} from './types.js';

export type RulesHost={ctx:()=>Context;/** This reader may look rules up, and the department keeps them in the catalogue. */rules:()=>boolean;
  /** Opens the rule, or its line, on Rules. */open:(rule:string,line?:string)=>unknown;
  /** The exceptions people have to it; null where there are none to show. */exceptions:(policy:string)=>{count:number;build:()=>Node}|null};

const mayChange=(ctx:Context)=>ctx.permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR);
/** The rule in force under a catalogue id: its name before the catalogue itself is read. */
const policyOf=(ctx:Context,id:string)=>((ctx.catalogues.policies||[]) as Row[]).find(p=>p.status==='active'&&p.definition?.rule?.id===id);
async function entryOf(ctx:Context,id:string):Promise<Entry>{
  const catalogue=await readRuleCatalogue(ctx),e=catalogue.entries.find(x=>x.id===id);
  if(!e)throw new Error('This rule is not in the current list. Refresh to see what changed.');
  learnValidity(e,catalogue.day);return e;
}
const levels=(e:Entry,lines:RuleLine[])=>{const all=ruleLevels(e,lines,e.applied_strengths);return all.length?el('div',{class:'det-chips'},...all.map(l=>levelBadge(l))):null;};
/** Its numbers with what they count ("≤ 4 duties a week · Mandatory"). */
const asks=(e:Entry,l:RuleLine)=>numbersText(l,e.inherited?.[l.id],appliesWord(e),e.measures&&l.numbers.apply?'':unitText(e,l,settingsOf(e))||unitWords(e,l,e.inherited?.[l.id]),e.applied_strengths?.[l.id])||noLimitWords(l);
/** Who a rule (or one line) covers today, each with their count against its limit where a rota holds today. */
function covered(ctx:Context,e:Entry,line?:RuleLine):HTMLElement{
  const day=departmentToday();
  return reading('who it covers',async()=>{const r=await savedReach(ctx,e.rule!.id,day)(line?.id,line);if(!r)throw new Error('Who it covers could not be read.');
      return reachOf(r.lines.filter(x=>!line||x.line_id===line.id),r.counted,r.period);},
    r=>el('div',{class:'det'},el('p',{class:'det-range'},r.counted?r.period:'Today'),peopleList(ctx,[...r.people].map(([id,load])=>({id,n:load?.actual??0,...(load?{of:load.limit}:{})})),['counted','counted'],'It covers nobody today',r.counted)));
}
/** The things a line names (its people, ranks, clinics…), each opening. */
function named(ctx:Context,line:RuleLine,side:'who'|'where'):HTMLElement|null{
  const chips=valuesOf(line[side]).map(v=>{const kind=detailsKindOfField(v.field);return kind?recordChip(ctx,kind,v.value):null;}).filter((n):n is HTMLElement=>!!n);
  return chips.length?detailsChips(chips,['name','names']):null;
}

function ruleBody(host:RulesHost,ctx:Context,e:Entry):DetailsBody{
  const names=namer(ctx),lines=linesOf(e),ids=lines.map(l=>`${e.id}/${l.id}`),day=departmentToday(),exceptions=e.rule?host.exceptions(e.rule.id):null;
  const lineRow=(l:RuleLine,i:number)=>{const state=effectiveOf(l,day);
    const b=el('button',{type:'button',class:'det-line','data-details':'line:'+ids[i]},
      el('b',{},`${i+1}. ${countWords(l.who,names,'Everyone')} at ${countWords(l.where,names,'all clinics')}`),
      el('span',{},[asks(e,l),state!=='active'?validText(l):''].filter(Boolean).join(' · ')));
    b.addEventListener('click',()=>openDetails({kind:'line',id:ids[i]},{siblings:ids}));return el('li',{},b);};
  return {tabs:[
    {key:'overview',label:'Overview',build:()=>el('div',{class:'det'},el('p',{},bidi(e.description)),
      facts([['State',el('span',{},!e.rule?'Not set up':isOn(e)?'On':'Off')],['Strength',lines.length?levels(e,lines):null],['Covers',el('span',{},e.rule?plural(e.people,'person','people'):'Nobody yet')],
        ['Waiting',e.proposed?el('span',{},'A change waits for approval'):null],['When lines meet',lines.length>1?el('span',{},whoWins(e)):null]]))},
    {key:'lines',label:'Lines',count:lines.length,build:()=>lines.length?el('ul',{class:'det-list'},...capped(lines.map(lineRow),20,['line','lines'])):emptyLine('No lines yet')},
    ...(e.rule&&readsReach(ctx)?[{key:'people',label:'People',count:e.people,build:()=>covered(ctx,e)}]:[]),
    ...(exceptions?[{key:'exceptions',label:'Exceptions',count:exceptions.count,build:exceptions.build}]:[]),
    {key:'history',label:'History',build:()=>{const box=el('div',{});ruleHistory(ctx,e,names,box);return box;}},
  ],foot:[button(mayChange(ctx)?'Change in Rules':'Open in Rules',()=>host.open(e.id),'secondary small')]};
}
function lineBody(host:RulesHost,ctx:Context,e:Entry,line:RuleLine):DetailsBody{
  const names=namer(ctx),reach=e.reach[line.id];
  return {tabs:[
    {key:'overview',label:'Overview',build:()=>el('div',{class:'det'},
      facts([['Who',named(ctx,line,'who')||el('span',{},countWords(line.who,names,'Everyone'))],['Where',named(ctx,line,'where')||el('span',{},countWords(line.where,names,'All clinics'))],
        ['Asks for',el('span',{},asks(e,line)||'No number')],['Strength',levels(e,[line])],
        ['Days',el('span',{},daysText(line))],['Dates',el('span',{},validText(line)||'Always')],['Note',line.note?el('span',{},bidi(String(line.note))):null]]),
      section('Rule',ruleButton(e)))},
    ...(e.rule&&readsReach(ctx)?[{key:'people',label:'People',count:reach,build:()=>covered(ctx,e,line)}]:[]),
  ],foot:[button(mayChange(ctx)?'Change in Rules':'Open in Rules',()=>host.open(e.id,line.id),'secondary small')]};
}
const ruleButton=(e:Entry)=>{const b=el('button',{type:'button',class:'det-line','data-details':'rule:'+e.id},el('b',{},e.name));
  b.addEventListener('click',()=>openDetails({kind:'rule',id:e.id}));return b;};

/** Registered once by app.ts. */
export function registerDetailsRules(host:RulesHost){
  const view=(id:string):DetailsView|null=>{
    const ctx=host.ctx(),[rule,line]=id.split('/'),policy=host.rules()?policyOf(ctx,rule):undefined;if(!policy)return null;
    const lines=(policy.definition?.rule?.lines||[]) as RuleLine[],at=line?lines.findIndex(l=>l.id===line):-1;
    if(line&&at<0)return null;
    return {title:line?`${labelOf(policy)} · line ${at+1}`:labelOf(policy),...(line?{siblings:lines.map(l=>`${rule}/${l.id}`)}:{}),
      load:()=>entryOf(ctx,rule).then(e=>{if(!line)return ruleBody(host,ctx,e);const l=linesOf(e).find(x=>x.id===line);
        if(!l)throw new Error('This line is no longer in the rule.');return lineBody(host,ctx,e,l);})};};
  provideDetails('rule',{view});provideDetails('line',{view});
}
