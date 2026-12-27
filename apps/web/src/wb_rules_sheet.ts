/** People for each clinic, duty and day as one table: a row per clinic, a column per duty and day. A number that differs
 *  from what most clinics have that day stands out. */
import {el,WEEKDAYS,weekOrder,typeColour,type Child} from './dom.js';
import {countsWhole,lineFacts,validText,valuesOf,treeText,effectiveOf,type RuleLines} from './rule_catalogue.js';
import {wbIcon} from './wb_icons.js';
import {cellOf,daysOf,wholeDay,bigNumber,lineState,whenShort} from './wb_rules_model.js';
import type {RuleLine} from './generated.js';

/** Fewer lines than this read better one under another than found in a table. */
export const SHEET_FROM=8;
const day=(d:number)=>WEEKDAYS[d].slice(0,3);
/** What is worked out for a line, once: several cells and the count of what is usual ask for it. */
const once=<T>(work:(l:RuleLine)=>T)=>{const known=new Map<RuleLine,T>();return (l:RuleLine):T=>{if(!known.has(l))known.set(l,work(l));return known.get(l)!;};};
export function staffingTable(r:RuleLines,cells:RuleLine[]):HTMLElement{
  const e=r.entry,name=(f:string,id:string)=>r.names.label(f,id),lines=()=>r.draft.lines;
  const uniq=(xs:string[],f:string)=>[...new Set(xs)].sort((a,b)=>name(f,a).localeCompare(name(f,b),undefined,{numeric:true}));
  const clinics=uniq(cells.map(l=>cellOf(l)!.clinic),'service_ids'),first=new Map<string,number>();cells.forEach((l,i)=>{const d=cellOf(l)!.duty;if(!first.has(d))first.set(d,i);});
  const duties=[...first.keys()];
  const byPlace=new Map<string,RuleLine[]>(),byDuty=new Map<string,RuleLine[]>(),put=(m:Map<string,RuleLine[]>,k:string,l:RuleLine)=>{const ls=m.get(k);if(ls)ls.push(l);else m.set(k,[l]);};
  for(const l of cells){const x=cellOf(l)!;put(byPlace,x.clinic+'|'+x.duty,l);put(byDuty,x.duty,l);}
  const at=(c:string,d:string)=>byPlace.get(c+'|'+d)||[];
  /** The days a duty has any line of its own for; a line on every day stands in one column. */
  const daysFor=(d:string)=>{const ls=byDuty.get(d)||[],set=new Set(ls.filter(l=>daysOf(l).length<7).flatMap(daysOf));return set.size?weekOrder().filter(x=>set.has(x)||ls.some(l=>daysOf(l).length===7)):[-1];};
  const cols=duties.map(d=>({duty:d,days:daysFor(d)}));
  const holds=(l:RuleLine,d:number)=>d<0||daysOf(l).includes(d);
  const big=once(l=>bigNumber(e,l,lines,r.names,r.draft.settings,r.inherited(l.id),r.applied(l.id))),text=once(l=>(big(l).number.textContent||'').replace(/ – /g,'–'));
  /** Asked for now, by everyone: not a proposal, nor a line whose dates are over or still to come. */
  const inForce=(l:RuleLine)=>!r.proposed(l.id)&&effectiveOf(l,r.day)==='active',advisory=(l:RuleLine)=>big(l).levels.some(x=>x.textContent?.startsWith('Advisory'));
  /** What a cell has no room for: hours, strength and the line's own settings. */
  const more=once(l=>[wholeDay(l)?'':`${l.start_time}–${l.end_time}`,...big(l).levels.map(x=>x.textContent||''),...lineFacts(r.ctx,e,l,r.names,r.draft.settings,false),validText(l)==='Always'?'':validText(l),countsWhole(e,l,r.draft.lines,r.draft.settings),l.note||''].filter(Boolean));
  // What most clinics have in a column: one that says something else is marked, in words for a screen reader too.
  const usual=new Map<string,string>();
  for(const c of cols)for(const d of c.days){const seen=new Map<string,number>();for(const k of clinics){const t=at(k,c.duty).filter(l=>holds(l,d)&&inForce(l)).map(text).join(' ');if(t)seen.set(t,(seen.get(t)||0)+1);}
    const top=[...seen].sort((a,b)=>b[1]-a[1])[0];if(top&&top[1]>1)usual.set(c.duty+d,top[0]);}
  const cell=(k:string,duty:string,d:number,first:boolean):HTMLElement=>{
    const ls=at(k,duty).filter(l=>holds(l,d)),said=ls.filter(inForce).map(text).join(' '),normal=usual.get(duty+d),differs=!!said&&!!normal&&said!==normal,place=`${name('service_ids',k)}, ${name('assignment_type_ids',duty)}${d<0?'':', '+WEEKDAYS[d]}`;
    const kids:Child[]=ls.map(l=>{const bad=r.issues(l.id).length>0,proposed=r.proposed(l.id),state=lineState(l,r.day)?.textContent||'',b=el('button',{type:'button',tabindex:-1,class:'wr-cell'+(r.changedLine(l)?' is-changed':'')+(bad?' is-bad':'')+(l.id===r.pointed()?' is-pointed':'')+(proposed?' is-proposed':'')+(state?' is-idle':''),'data-line':l.id,'data-row':l.id,'data-key':'line:'+l.id,
        'aria-label':`${place}: ${text(l)}${proposed?', proposed':''}${state?`, ${state}`:''}${differs?`, others have ${normal}`:''}${bad?', has a finding':''}${more(l).map(x=>', '+x).join('')}`,'data-tip':[proposed?'Proposed, waiting for approval':'',state,...more(l),differs?`Other clinics have ${normal}`:'',...r.issues(l.id).map(x=>x.title)].filter(Boolean).join(' · ')||undefined},
        proposed?wbIcon('hourglass',12):state?wbIcon('calendar-days',12):advisory(l)?wbIcon('target',12):'',l.numbers.apply?wbIcon('check',14):text(l),wholeDay(l)?'':el('small',{},l.start_time||''));b.addEventListener('click',()=>r.open(l.id));return b;});
    if(!ls.length&&r.editable){const b=el('button',{type:'button',tabindex:-1,class:'wr-cell wr-add','aria-label':`${place}: nothing said. Add a line`,'data-key':`add:${k}:${duty}:${d}`},wbIcon('plus',12));
      b.addEventListener('click',()=>r.start({where:{match:'all',conditions:[{field:'service_ids',op:'any',values:[k]},{field:'assignment_type_ids',op:'any',values:[duty]}]},...(d<0?{}:{weekdays:[d]})}));kids.push(b);}
    return el('td',{class:(first?'wr-first ':'')+(differs?'is-other':'')},...kids);
  };
  const table=el('table',{class:'wr-sheet'},el('caption',{class:'sr-only'},`${e.name}: each clinic, duty and day`),
    el('thead',{},el('tr',{},el('th',{scope:'col',rowspan:2},'Clinic'),...cols.map(c=>el('th',{scope:'colgroup',colspan:c.days.length,class:'wr-first'},el('span',{class:`lg-swatch duty-${typeColour(c.duty)}`,'aria-hidden':'true'}),name('assignment_type_ids',c.duty)))),
      el('tr',{},...cols.flatMap(c=>c.days.map((d,i)=>el('th',{scope:'col',class:i?'':'wr-first'},...(d<0?['Every day']:[el('span',{'aria-hidden':'true'},day(d)),el('span',{class:'sr-only'},WEEKDAYS[d])])))))),
    el('tbody',{},...clinics.map(k=>el('tr',{},el('th',{scope:'row'},name('service_ids',k)),...cols.flatMap(c=>c.days.map((d,i)=>cell(k,c.duty,d,i===0)))))));
  arrows(table);
  const other=[...table.querySelectorAll('td.is-other')].length;
  return el('div',{class:'wr-sheet-wrap'},el('div',{class:'wr-sheet-scroll',tabindex:0,role:'region','aria-label':`${e.name} by clinic`},table),
    el('p',{class:'wr-hint'},other?el('span',{class:'wr-key-other'},'2–4'):'',other?' differs from most clinics that day':'',...([['is-proposed','hourglass','proposed'],['is-idle','calendar-days','not on these dates'],['','target','advisory']] as const).filter(([,g])=>table.querySelector(`.wr-cell .wb-icon[data-icon="${g}"]`)).flatMap(([,g,words])=>[' ',wbIcon(g,12),` ${words}`])));
}
/** The table is one stop of the Tab key: arrows, Home and End move inside it, Enter opens a cell. */
export function arrows(table:HTMLElement):void{
  const all=()=>[...table.querySelectorAll<HTMLElement>('tbody button')],set=(b:HTMLElement)=>{for(const x of all())x.tabIndex=x===b?0:-1;};
  const first=table.querySelector<HTMLElement>('tbody button:not(.wr-add)')||all()[0];if(first)first.tabIndex=0;
  table.addEventListener('focusin',ev=>{const b=(ev.target as HTMLElement).closest<HTMLElement>('tbody button');if(b)set(b);});
  table.addEventListener('keydown',ev=>{
    const b=(ev.target as HTMLElement).closest<HTMLElement>('tbody button'),step=({ArrowUp:[-1,0],ArrowDown:[1,0],ArrowLeft:[0,-1],ArrowRight:[0,1],Home:[0,-99],End:[0,99]} as Record<string,[number,number]>)[ev.key];if(!b||!step||ev.altKey||ev.metaKey||ev.ctrlKey)return;
    ev.preventDefault();
    const td=b.closest('td')!,own=[...td.querySelectorAll<HTMLElement>('button')],i=own.indexOf(b);
    if(step[0]&&own[i+step[0]]){own[i+step[0]].focus();return;}
    const rows=[...table.querySelectorAll('tbody tr')].map(t=>[...t.querySelectorAll('td')]),y0=rows.findIndex(x=>x.includes(td)),x0=rows[y0].indexOf(td);
    if(Math.abs(step[1])===99){const hits=rows[y0].map(c=>c.querySelector('button')).filter((x):x is HTMLButtonElement=>!!x);(step[1]<0?hits[0]:hits.at(-1))?.focus();return;}
    for(let y=y0+step[0],x=x0+step[1];rows[y]?.[x];y+=step[0],x+=step[1]){const hit=rows[y][x].querySelector('button');if(hit){hit.focus();return;}}});
}

/** The clinic and duty type an order of preference is for ('' any), whoever it names; null when it is about more. */
export function orderCell(l:RuleLine):{clinic:string;duty:string}|null{
  if(l.where?.match==='any'&&(l.where.conditions?.length||0)>1||l.where?.conditions?.some(c=>'conditions' in c))return null;
  const v=valuesOf(l.where),of=(f:string)=>v.filter(x=>x.field===f&&x.op==='any').map(x=>x.value),clinic=of('service_ids'),duty=of('assignment_type_ids');
  return clinic.length<2&&duty.length<2&&v.length===clinic.length+duty.length&&!!l.numbers.priority?{clinic:clinic[0]||'',duty:duty[0]||''}:null;}
/** Who is tried first at each clinic and duty: a row per clinic, a column per duty, the highest number first. */
export function preferenceTable(r:RuleLines,lines:RuleLine[]):HTMLElement{
  const e=r.entry,name=(f:string,id:string,any:string)=>id?r.names.label(f,id):any,cells=lines.map(l=>({l,...orderCell(l)!})),priority=(l:RuleLine)=>Number(l.numbers.priority?.value??0);
  const uniq=(xs:string[],f:string)=>[...new Set(xs)].sort((a,b)=>Number(!!a)-Number(!!b)||name(f,a,'').localeCompare(name(f,b,''),undefined,{numeric:true}));
  const clinics=uniq(cells.map(c=>c.clinic),'service_ids'),duties=uniq(cells.map(c=>c.duty),'assignment_type_ids');
  const one=(l:RuleLine,place:string)=>{
    const big=bigNumber(e,l,()=>r.draft.lines,r.names,r.draft.settings,r.inherited(l.id),r.applied(l.id)),who=treeText(l.who,r.names,'Everyone',2),bad=r.issues(l.id).length>0,state=lineState(l,r.day)?.textContent||'',proposed=r.proposed(l.id);
    const more=[...big.levels.map(x=>x.textContent||''),wholeDay(l)&&daysOf(l).length===7?'':whenShort(e,l,r.draft.settings),...lineFacts(r.ctx,e,l,r.names,r.draft.settings,false),validText(l)==='Always'?'':validText(l),countsWhole(e,l,r.draft.lines,r.draft.settings),l.note||'',...r.issues(l.id).map(x=>x.title)].filter(Boolean);
    const b=el('button',{type:'button',tabindex:-1,class:'wr-cell wr-choice'+(r.changedLine(l)?' is-changed':'')+(bad?' is-bad':'')+(l.id===r.pointed()?' is-pointed':'')+(proposed?' is-proposed':'')+(state?' is-idle':''),'data-line':l.id,'data-row':l.id,'data-key':'line:'+l.id,
      'aria-label':[`${place}: ${who}, ${big.number.textContent} ${big.unit}`.trim(),proposed?'proposed':'',state,...more].filter(Boolean).join(', '),'data-tip':more.join(' · ')||undefined},
      proposed?wbIcon('hourglass',12):'',el('span',{class:'truncate'},who),el('b',{},Object.entries(l.numbers).filter(([,v])=>v?.value!=null).length===1?String(priority(l)):big.number.textContent),state?el('small',{},state):'');
    b.addEventListener('click',()=>r.open(l.id));return b;};
  const cell=(clinic:string,duty:string)=>{const place=[name('service_ids',clinic,'All clinics'),name('assignment_type_ids',duty,'every duty')].join(', '),here=cells.filter(c=>c.clinic===clinic&&c.duty===duty).map(c=>c.l).sort((a,b)=>priority(b)-priority(a));
    const kids:Child[]=here.map(l=>one(l,place));
    if(!here.length&&r.editable){const b=el('button',{type:'button',tabindex:-1,class:'wr-cell wr-add','aria-label':`${place}: nobody first. Add a line`,'data-key':`add:${clinic}:${duty}`},wbIcon('plus',12)),conditions=[...(clinic?[{field:'service_ids' as const,op:'any' as const,values:[clinic]}]:[]),...(duty?[{field:'assignment_type_ids' as const,op:'any' as const,values:[duty]}]:[])];
      b.addEventListener('click',()=>r.start(conditions.length?{where:{match:'all',conditions}}:{}));kids.push(b);}
    return el('td',{class:'wr-first'},...kids);};
  const table=el('table',{class:'wr-sheet is-order'},el('caption',{class:'sr-only'},`${e.name}: each clinic and duty, the highest number first`),
    el('thead',{},el('tr',{},el('th',{scope:'col'},'Clinic'),...duties.map(d=>el('th',{scope:'col',class:'wr-first'},d?el('span',{class:`lg-swatch duty-${typeColour(d)}`,'aria-hidden':'true'}):'',name('assignment_type_ids',d,'Every duty'))))),
    el('tbody',{},...clinics.map(c=>el('tr',{},el('th',{scope:'row'},name('service_ids',c,'All clinics')),...duties.map(d=>cell(c,d))))));
  arrows(table);
  return el('div',{class:'wr-sheet-wrap'},el('p',{class:'wr-hint'},'Higher is chosen first'+(lines.some(l=>priority(l)<0)?'; below 0 is avoided':'')),el('div',{class:'wr-sheet-scroll',tabindex:0,role:'region','aria-label':`${e.name} by clinic and duty`},table));
}
