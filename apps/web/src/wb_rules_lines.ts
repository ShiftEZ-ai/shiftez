/** An open rule's lines on the new Rules page: who each number holds for, from everyone to one person, at one place at
 *  a time; what else counts beside it; and what has to be settled. A rule about clinics and duties reads as a staffing
 *  table (wb_rules_sheet.ts). The rule's own table stays one press away. Nothing here works out which line wins: the
 *  server's answers are drawn (rule_catalogue.ts RuleLines). */
import {el,button,badge,plural,keepFocus,popover,formatDate,type Child} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {markOpen,rowMark,type PanelPosition} from './side_panel.js';
import {countsWhole,datesTip,tier,setsSafety,lineFacts,validText,numbersText,appliesWord,unitText,hasRunOut,endsIn,type Entry,type Issue,type LinesView,type RuleLines} from './rule_catalogue.js';
import {RULE_ENDING_DAYS} from './terms.js';
import {wbIcon,type WbIcon} from './wb_icons.js';
import {whenShort,placeKey,sayKey,only,placeIcon,placeName,isEnded,bigNumber,replacedBy,lockOf,whoPills,wherePills,reachMark,linkButton,cellOf,daysOf,wholeDay,lineState,ownClashes,numberShown,numberSaid,type RulesDesk} from './wb_rules_model.js';
import {staffingTable,preferenceTable,orderCell,SHEET_FROM} from './wb_rules_sheet.js';
import type {Condition,Conditions,RuleLine} from './generated.js';

const LEVELS:readonly [string,WbIcon,string][]=[['Everyone','users','Where everyone starts'],['Group','layers','Replaces everyone’s number for its people'],['Person','user','Replaces the group’s and everyone’s number']];
const PLACES_SHOWN=8,ORDER_FROM=4,CARDS_SHOWN=50,CLASH_SHOWN=4;
/** What each rule was left at while this page is used: its place, its layout and the finding looked at. */
const placeAt=new Map<string,string>(),asTable=new Set<string>(),allPlaces=new Set<string>(),endedShown=new Set<string>(),everyLine=new Set<string>(),findingAt=new Map<string,number>(),cardsAt=new Map<string,number>(),clashOpen=new Set<string>();
export const isTable=(rule:string)=>asTable.has(rule);
export const forgetPlaces=()=>{for(const m of [placeAt,asTable,allPlaces,endedShown,everyLine,findingAt,cardsAt,clashOpen])m.clear();};

export interface OpenLines extends LinesView{rule:RuleLines;setTable:(on:boolean)=>void;/** Turns to the place a line is at. */reveal:(id:string)=>void}
export function ruleLines(desk:RulesDesk,r:RuleLines,table:()=>LinesView):OpenLines{
  const e=r.entry,root=el('div',{class:'wr-lines'});let own:LinesView|null=null,/** The lines in reading order. */drawn:string[]=[],opened='';const held=new Set<string>();  // behind Show more
  const lines=()=>r.draft.lines,lineOf=(id:string)=>lines().find(l=>l.id===id);
  function refresh(filterChanged?:boolean){
    if(asTable.has(e.id)){if(own)own.refresh(filterChanged);else own=table();if(own.root.parentElement!==root)root.replaceChildren(own.root);return;}
    keepFocus(root,()=>root.replaceChildren(el('div',{class:'wr-lines-in'},...draw())));
    // An open line follows the lines as now drawn: its place, and the line before and after it.
    markOpen(root,false,mark=>{const id=ids().find(x=>rowMark(x)===mark);return id?position(id):undefined;});
  }
  const ids=()=>[...new Set([...drawn,...lines().map(l=>l.id)])];
  const position=(id:string):PanelPosition|undefined=>{const all=ids(),index=all.indexOf(id);return index<0?undefined:{index,total:all.length,noun:'line',go:i=>{const next=ids()[i];if(next)r.open(next);}};};
  /** The first cards of a long list, a way to more, and the line that is open or named wherever it stands. */
  function some<T>(key:string,name:string,items:T[],linesIn:(x:T)=>RuleLine[],draw:(x:T)=>HTMLElement,tag:'p'|'li'='p'):HTMLElement[]{
    const k=e.id+'|'+key,most=cardsAt.get(k)||CARDS_SHOWN;if(items.length<=most)return items.map(draw);
    const later=items.slice(most),kept=later.filter(x=>linesIn(x).some(l=>l.id===opened||l.id===r.pointed())),left=later.filter(x=>!kept.includes(x));
    for(const x of left)for(const l of linesIn(x))held.add(l.id);
    const n=Math.min(CARDS_SHOWN,left.length),more=()=>{cardsAt.set(k,most+CARDS_SHOWN);refresh();root.querySelector<HTMLElement>(`[data-focus-key="${CSS.escape('wr-line:'+linesIn(left[0])[0].id)}"]`)?.focus();};
    return [...items.slice(0,most).map(draw),...(n?[el(tag,{class:'wr-hint'},linkButton(`Show ${n} more`,more,{'aria-label':`Show ${n} more of ${left.length} in ${name}`}))]:[]),...kept.map(draw)];
  }
  /** The rows to show: a search or filter's matches, or only lines with a finding, and ended lines once asked for. */
  function rowsShown(){
    const matched=everyLine.has(e.id)?null:desk.matched(e),affected=r.affected();
    const wanted=r.rows.filter(x=>affected?r.issues(x.line.id).length>0:!matched||matched.has(x.line.id)||r.changedLine(x.line)||r.proposed(x.line.id));
    const ended=wanted.filter(x=>isEnded(x.line,r.day)&&!hasRunOut(x.line)&&!matched?.has(x.line.id)),endedSet=ended.length?new Set(ended):null,rows=endedShown.has(e.id)||!endedSet?wanted:wanted.filter(x=>!endedSet.has(x)),order=desk.order(e);
    if(order){const at=(x:{line:RuleLine})=>order.get(x.line.id)??Infinity;rows.sort((a,b)=>at(a)===at(b)?0:at(a)-at(b));}
    return {rows:rows.map(x=>x.line),ended:ended.length,hidden:affected?0:r.rows.length-wanted.length};
  }
  function draw():(Node|string)[]{
    const {rows,ended,hidden}=rowsShown(),out:(Node|string)[]=[...cards()],show=desk.view().show;
    if(show.question&&e.description)out.push(el('p',{class:'wr-ask'},e.description));
    if(hidden)out.push(el('p',{class:'wr-hint'},`${plural(rows.length,'line')} of ${r.rows.length} match. `,linkButton('Show all lines',()=>{everyLine.add(e.id);refresh();})));
    if(!rows.length&&!ended)out.push(el('p',{class:'wr-none'},r.editable?'No lines yet. Add who, where and the number.':'No lines.'));
    drawn=[];held.clear();
    const cells=rows.filter(cellOf),order=e.id==='preferences'?rows.filter(orderCell):[];
    if(order.length>=ORDER_FROM){
      out.push(preferenceTable(r,order));drawn.push(...order.map(l=>l.id));const orderSet=new Set(order),rest=rows.filter(l=>!orderSet.has(l));
      if(rest.length)out.push(el('h3',{class:'wr-also-head'},'Also applies'),list(rest));
    }else if(cells.length>=SHEET_FROM){
      out.push(staffingTable(r,cells));drawn.push(...cells.map(l=>l.id));
      const inTable=new Set(cells),rest=rows.filter(l=>!inTable.has(l));
      if(rest.length)out.push(el('h3',{class:'wr-also-head'},'Also applies'),list(rest));
    }else{
      const places=new Map<string,RuleLine[]>();for(const l of rows){const k=placeKey(l);places.set(k,[...(places.get(k)||[]),l]);}
      const levelled=[...places.values()].some(ls=>new Set(ls.map(tier)).size>1);
      if(levelled||places.size===1)out.push(...ladder(places));else if(places.size)out.push(list(rows));
    }
    if(ended)out.push(el('p',{class:'wr-hint'},linkButton(endedShown.has(e.id)?'Hide ended lines':`Show ${plural(ended,'ended line')}`,()=>{endedShown.has(e.id)?endedShown.delete(e.id):endedShown.add(e.id);refresh();},{'data-focus-key':'wr-ended'})));
    return out;
  }
  const troubled=(l:RuleLine)=>r.checked()&&r.issues(l.id).some(x=>x.kind!=='inherits'||!!x.message)||!r.changedLine(l)&&desk.list().issues().some(x=>x.catalogue_id===e.id&&x.line_ids.includes(l.id)&&x.kind!=='nobody'&&stands(x));

  // ---- Everyone, group, person at one place, and what else counts ----
  function ladder(places:Map<string,RuleLine[]>):(Node|string)[]{
    const all=[...places].sort((a,b)=>Number(!!a[0])-Number(!!b[0])||Number(only(b[1][0],'service_ids')!=null)-Number(only(a[1][0],'service_ids')!=null)||b[1].length-a[1].length||placeName(a[1][0],r.names).localeCompare(placeName(b[1][0],r.names),undefined,{numeric:true}));
    const at=places.has(placeAt.get(e.id)??'')?placeAt.get(e.id)??'':all[0][0],here=places.get(at)||all[0][1],out:(Node|string)[]=[];
    const pick=(k:string)=>{placeAt.set(e.id,k);refresh();};
    if(all.length>1){
      const index=all.findIndex(([k])=>k===at),open=allPlaces.has(e.id)||index>=PLACES_SHOWN,shown=open?all:all.slice(0,PLACES_SHOWN);
      out.push(el('div',{class:'wr-places',role:'group','aria-label':'Where'},...shown.map(([k,ls])=>{const bad=ls.some(troubled);
        const b=el('button',{type:'button',class:'wr-place','aria-pressed':String(k===at),'data-key':'place:'+k},wbIcon(placeIcon(ls[0]),14),el('span',{},placeName(ls[0],r.names)),bad?el('span',{class:'wr-warn',role:'img','aria-label':'has a finding'},wbIcon('triangle-alert',12)):'');
        b.addEventListener('click',()=>pick(k));return b;}),
        all.length>PLACES_SHOWN&&!open?button(`+${all.length-PLACES_SHOWN}`,()=>{allPlaces.add(e.id);refresh();},'',{class:'wr-place','aria-label':`${all.length-PLACES_SHOWN} more places`}):''));
    }
    const {always,counted}=levels(here);
    out.push(el('div',{class:'wr-ladder'},...[1,2,3].map(t=>{const ls=counted.filter(l=>tier(l)===t);return ls.length?step(LEVELS[t-1],ls,t,!all[1]):'';}),
      always.length?step(['Always applies','lock','Every matching one counts; the strictest binds'],always,1,!all[1]):''));
    const others=all.filter(([k])=>k!==at);
    if(others.length)out.push(el('h3',{class:'wr-also-head'},'Also counts'),alsoCounts(others.map(([,ls])=>ls),pick));
    // Place by place, whichever is open: turning to another place leaves the line before and after a line as they were.
    drawn=all.flatMap(([,ls])=>{const x=levels(ls);return [...[1,2,3].flatMap(t=>x.counted.filter(l=>tier(l)===t)),...x.always];}).map(l=>l.id);
    return out;
  }
  const levels=(ls:RuleLine[])=>{const always=e.mixed_safety?ls.filter(l=>setsSafety(e,l)):[];if(!always.length)return {always,counted:ls};const alwaysSet=new Set(always);return {always,counted:ls.filter(l=>!alwaysSet.has(l))};};
  /** `where`: the one place this rule names has no tab, so its lines say it. */
  function step([name,glyph,about]:readonly [string,WbIcon,string],ls:RuleLine[],t:number,where:boolean):HTMLElement{
    const safe=e.safety&&!e.mixed_safety;
    return el('section',{class:`wr-step wr-t${t}`,'aria-label':name},el('div',{class:'wr-step-name','data-tip':safe?'Every line that matches counts, and the strictest binds':about},wbIcon(glyph,16),el('span',{},name)),el('div',{class:'wr-cards'},...some(`${placeKey(ls[0])}|${name}`,name,merged(ls),g=>g,g=>card(g,where))));
  }
  /** Lines that say the same for several single clinics read as one. */
  function merged(ls:RuleLine[]):RuleLine[][]{
    const m=new Map<string,RuleLine[]>();for(const l of ls){const clinic=only(l,'service_ids'),said=clinic&&!r.changedLine(l)?sayKey(l):l.id,k=m.get(said)?.some(x=>only(x,'service_ids')===clinic)?l.id:said;m.set(k,[...(m.get(k)||[]),l]);}return [...m.values()];}
  const list=(ls:RuleLine[])=>{const groups=merged(desk.order(e)?ls:[...ls].sort((a,b)=>tier(a)-tier(b)));drawn.push(...groups.flat().map(l=>l.id));
    return el('div',{class:'wr-cards wr-flat'},...some('flat',e.name,groups,g=>g,g=>card(g,true)));};
  const clinicsMark=(n:number)=>el('span',{class:'rp place'},wbIcon('service',12),` ${plural(n,'clinic')}`);
  function openOne(g:RuleLine[],at:HTMLElement){
    if(g.length===1){r.open(g[0].id);return;}
    popover(at,(panel,close)=>panel.append(el('div',{class:'wr-pick'},...g.map(l=>{const b=button(placeName(l,r.names),()=>{close();r.open(l.id);},'',{class:'menu-item'});return b;}))),{label:'Which clinic’s line?'});
  }
  /** Said while a line still holds and its last day is near. */
  const ending=(l:RuleLine):Child=>{const days=endsIn(l,r.day);return days!==null&&days>=0&&days<=RULE_ENDING_DAYS?badge(`Ends in ${plural(days,'day')}`,'warn','',{icon:'clock'}):'';};
  /** One line, or the same line at several clinics. */
  function card(g:RuleLine[],where=false):HTMLElement{
    const l=g[0],show=desk.view().show,n=lines().indexOf(l),proposed=r.proposed(l.id),big=bigNumber(e,l,lines,r.names,r.draft.settings,r.inherited(l.id),r.applied(l.id));
    const asked=desk.asked(),fares=asked&&g.map(x=>asked.lines.get(x.id)).find(Boolean),safe=e.safety&&!e.mixed_safety,instead=show.replaces?replacedBy(r,l):'';
    const bad=g.some(troubled),faulty=g.find(x=>r.issues(x.id).length);
    const reached=g.map(x=>r.reach(x)),reach=reached.some(x=>x==null)?null:g.length===1?reached[0]:Math.max(...reached as number[]);
    const when=show.when?[whenShort(e,l,r.draft.settings),validText(l)==='Always'?'':datesTip(validText(l),countsWhole(e,l,r.draft.lines,r.draft.settings))].filter(Boolean):[];
    const facts=lineFacts(r.ctx,e,l,r.names,r.draft.settings,big.number.classList.contains('is-words')),said=[...facts.slice(0,4),...(facts.length>4?[`+${facts.length-4}`]:[]),...(show.note&&l.note?[l.note]:[])].join(' · ');
    const all=numbersText(l,r.inherited(l.id),appliesWord(e),unitText(e,l,r.draft.settings),r.applied(l.id)),shown=numberSaid(big);
    const label=`${proposed?'Proposed line':`Line ${n+1}`}: ${all.includes(shown)?all:[shown,...big.levels.map(b=>b.textContent)].join(' · ')}`;
    const press=el('button',{type:'button',class:'wr-num','data-key':'line:'+l.id,'aria-label':label,'data-focus-key':'wr-line:'+l.id},...numberShown(big));
    const box=el('div',{class:'wr-card'+(fares&&!(safe&&fares==='replaced')?` is-${fares}`:'')+(bad?' is-bad':'')+(r.draft.on?'':' is-off')+(proposed?' is-proposed':'')+(g.some(x=>x.id===r.pointed())?' is-pointed':''),'data-line':l.id,'data-row':l.id},
      press,el('div',{class:'wr-says'},el('div',{class:'wr-who'},lockOf(e,l),whoPills(r,l),where&&show.where&&(l.where?.conditions?.length||g.length>1)?g.length>1?clinicsMark(g.length):wherePills(r,l):''),
        when.length?el('small',{class:'muted'},...when.flatMap((x,i)=>i?[' · ',x]:[x])):''),
      el('div',{class:'wr-marks'},instead?el('s',{class:'muted','data-tip':`Instead of ${instead}`,'aria-label':`instead of ${instead}`},shortNumber(instead)):'',
        show.strength?el('span',{class:'wr-levels'},...big.levels):'',
        proposed?badge('Proposed','info','',{icon:'clock'}):r.changedLine(l)?badge(e.rule&&(e.rule.definition?.rule?.lines||[]).some((x:RuleLine)=>x.id===l.id)?'Changed':'New','info'):'',
        l.ends_on&&hasRunOut(l)?badge(`Ended ${formatDate(lastIncludedDate(l.ends_on))}`,'warn'):'',
        ending(l),
        faulty?r.check(faulty):'',
        fares==='wins'&&asked?el('span',{class:'wr-wins','data-tip':`This number holds for ${asked.name}`},wbIcon('check',12),el('bdi',{},asked.name)):'',
        lineState(l,r.day)||(show.reach?reachMark(reach,g.length===1?r.holdsAgain?.(l.id):g.every(x=>r.holdsAgain?.(x.id)!==undefined)?(g.every(x=>r.holdsAgain?.(x.id)===r.holdsAgain?.(l.id))?r.holdsAgain?.(l.id):null):undefined):'')),
      proposed||g.length>1?'':el('small',{class:'wr-no','data-tip':`Line ${n+1}, as in messages and links`,'aria-hidden':'true'},String(n+1)),
      said?el('small',{class:'wr-said muted',...(facts.length>4?{'data-tip':facts.join(' · ')}:{})},said):'');
    press.addEventListener('click',()=>openOne(g,press));
    // The card opens its line; a tag, a list's +N and a link in it keep their own press.
    box.addEventListener('click',ev=>{if(!(ev.target as HTMLElement).closest('button,a,[role=button]')&&!getSelection()?.toString())openOne(g,press);});
    return r.marks.stamp(box);
  }
  function alsoCounts(places:RuleLine[][],pick:(k:string)=>void):HTMLElement{
    // Clinics whose shared lines say the same are one row; a person's own number at one of them stays listed.
    const m=new Map<string,RuleLine[][]>();
    for(const ls of places){const k=only(ls[0],'service_ids')?'c'+JSON.stringify(ls.filter(l=>tier(l)<3).map(sayKey).sort()):placeKey(ls[0]);m.set(k,[...(m.get(k)||[]),ls]);}
    const named=lineOf(r.pointed()||'');
    return el('ul',{class:'wr-also'},...some('also','other places',[...m.values()],ps=>ps.flat(),ps=>{
      const shared=ps[0].filter(l=>tier(l)<3||ps.length===1).sort((a,b)=>tier(a)-tier(b)),personal=ps.length>1?ps.flatMap(ls=>ls.filter(l=>tier(l)===3)):[];
      const name=ps.length>1?`Each of ${ps.length} clinics`:placeName(ps[0][0],r.names),bad=ps.some(ls=>ls.some(troubled));
      const go=button(name,()=>pick(placeKey(ps[0][0])),'',{class:'wr-also-place','data-tip':ps.length>1?ps.map(ls=>placeName(ls[0],r.names)).join(', '):name});go.prepend(wbIcon(placeIcon(ps[0][0]),14));
      // The days beside each number; the strength once for the row, or beside each when they differ.
      const show=desk.view().show,lines12=[...shared,...personal],at=named&&ps.flat().includes(named)?lines12.find(l=>l===named||tier(l)<3&&sayKey(l)===sayKey(named)):undefined,said=lines12.filter((l,i)=>i<12||l===at).map(l=>({l,big:bigNumber(e,l,lines,r.names,r.draft.settings,r.inherited(l.id),r.applied(l.id)),d:show.when?whenShort(e,l,r.draft.settings):''}));
      const level=(x:typeof said[number])=>x.big.levels.map(b=>b.textContent).join(),one=said.every(x=>level(x)===level(said[0]));
      return el('li',{},go,el('div',{class:'wr-also-says'},...said.map(({l,big,d})=>{
        const num=el('button',{type:'button',class:'wr-mini'+(l===at?' is-pointed':''),'aria-label':`Line ${lines().indexOf(l)+1}, ${big.number.textContent}: open`,'data-focus-key':'wr-line:'+l.id,'data-tip':big.unit||undefined},big.number);num.addEventListener('click',()=>r.open(l.id));
        return el('span',{class:'wr-also-one'},whoPills(r,l,1),num,d?el('small',{class:'muted'},d):'',...(show.strength&&!one?big.levels:[]),ending(l));}),lines12.length>said.length?el('span',{class:'muted'},`+${lines12.length-said.length}`):''),
        el('span',{class:'wr-also-end'},...(show.strength&&one?said[0]?.big.levels||[]:[]),bad?el('span',{class:'wr-warn',role:'img','aria-label':'has a finding'},wbIcon('triangle-alert',14)):''));},'li'));
  }

  // ---- What has to be settled ----
  /** This rule's findings one at a time; the same clash at several clinics is one. */
  function cards():(Node|string)[]{
    const list=desk.list();
    // A clash with another rule names that rule; one inside this rule names its lines, unless it is a finding below.
    const out:(Node|string)[]=list.conflicts(e).filter((c,i,all)=>c.others.length&&all.findIndex(x=>x.sentence===c.sentence)===i).map(c=>el('section',{class:'wr-settle','aria-label':'Cannot both hold'},el('div',{class:'wr-settle-head'},wbIcon('swords',18),el('strong',{},'Cannot both hold')),el('p',{},c.sentence),el('div',{class:'wr-choices'},...c.others.map(o=>button(`Open ${o.name}`,()=>desk.open(o.id),'secondary small')))));
    for(const c of ownClashes(list,e)){
      const mine=c.lines.flatMap(({id,n})=>{const l=lineOf(id);return l?[{l,n}]:[];}),shown=clashOpen.has(e.id)?mine:mine.slice(0,CLASH_SHOWN),ns=c.lines.slice(0,12).map(l=>String(l.n)),rest=c.lines.length-ns.length;
      out.push(el('section',{class:'wr-settle','aria-label':'Lines that apply together'},el('div',{class:'wr-settle-head'},wbIcon('layers',18),el('strong',{},'Lines that apply together')),
        el('p',{},c.sentence,` Lines ${rest?ns.join(', ')+` and ${rest} more`:ns.slice(0,-1).join(', ')+' and '+ns.at(-1)}.`),
        el('div',{class:'wr-choices'},...shown.map(({l,n})=>side(l,()=>r.open(l.id),`Open line ${n}`,`Open line ${n}`)),mine.length>shown.length?linkButton(`Show ${mine.length-shown.length} more`,()=>{clashOpen.add(e.id);refresh();}):'')));
    }
    const groups=desk.findings(e).map(g=>g.filter(stands)).filter(g=>g.length).sort((a,b)=>Number(b[0].kind==='both')-Number(a[0].kind==='both'));if(!groups.length)return out;
    const at=Math.min(findingAt.get(e.id)||0,groups.length-1),g=groups[at],x=g[0],kind=list.kindOf(x),n=groups.length;
    const move=(d:number)=>{findingAt.set(e.id,(at+d+n)%n);const l=groups[(at+d+n)%n][0].line_ids.map(lineOf).find(Boolean);if(l)placeAt.set(e.id,placeKey(l));refresh();};
    const people=Math.max(0,...g.map(i=>i.people||0)),arrow=(name:string,glyph:WbIcon,d:number)=>{const b=el('button',{type:'button',class:'wr-tool','aria-label':name,'data-tip':name},wbIcon(glyph,16));b.addEventListener('click',()=>move(d));return b;};
    const head=el('div',{class:'wr-settle-head'},wbIcon(x.kind==='both'?'swords':'triangle-alert',18),el('strong',{},x.kind==='both'?'Which wins?':kind.label),people?reachMark(people):'',
      g.length>1?el('span',{class:'wr-reach','data-tip':'The same finding at each clinic is settled together'},wbIcon('service',14),plural(g.length,'clinic')):'',el('span',{class:'wr-grow'}),
      n>1?el('small',{class:'muted',role:'status'},`${at+1} of ${n}`):'',...(n>1?[arrow('Previous finding','chevron-left',-1),arrow('Next finding','chevron-right',1)]:[]));
    const sides=x.line_ids.map(lineOf).filter((l):l is RuleLine=>!!l);
    const body=el('div',{class:'wr-choices'});
    if(x.kind==='both'&&sides.length===2)body.append(...clash(g,sides[0],sides[1]));
    else body.append(...sides.slice(0,4).map(l=>side(l,()=>r.open(l.id),`Open line ${lines().indexOf(l)+1}`)));
    const choices=list.choices(x).filter(c=>c.stages||x.kind!=='both');
    out.push(el('section',{class:'wr-settle','aria-label':`${kind.label}, ${at+1} of ${n}`},head,x.kind==='both'?'':el('p',{},underTitle(kind.label,list.what(x))),body,
      choices.length?el('div',{class:'wr-more'},...choices.map(c=>{const b=linkButton(c.label+(g.length>1&&c.stages?' (this clinic)':''),c.run);if(c.recommended)b.prepend(wbIcon('star',12));return b;})):''));
    return out;
  }
  /** Whether a finding of the rule in force still holds in the draft, once the server has checked it. */
  const stands=(x:Issue)=>{if(!x.line_ids.length)return true;if(x.line_ids.some(id=>!lineOf(id)))return false;if(!x.line_ids.some(id=>r.changedLine(lineOf(id)!))||!r.checked())return true;
    return x.kind==='both'?r.issues(x.line_ids[0]).some(i=>i.kind==='both'&&i.other===x.line_ids[1]):x.kind==='duplicate'?r.issues(x.line_ids[0]).some(i=>i.kind==='same'):false;};
  function side(l:RuleLine,run:()=>void,label:string,tip='',strength=false):HTMLElement{
    const big=bigNumber(e,l,lines,r.names,r.draft.settings,r.inherited(l.id),r.applied(l.id)),press=el('button',{type:'button',class:'wr-num','aria-label':`${label}: ${numberSaid(big)}`,'data-tip':tip||undefined},...numberShown(big));
    press.addEventListener('click',run);const box=el('div',{class:'wr-pickside'},press,...(strength?big.levels:[]),whoPills(r,l),l.where?.conditions?.length&&!only(l,'service_ids')?wherePills(r,l,1):'');
    box.addEventListener('click',ev=>{if(!(ev.target as HTMLElement).closest('button,a,[role=button]'))run();});return box;}
  /** Either side can win, by leaving its people out of the other; or both stay and the stricter binds. */
  function clash(g:Issue[],a:RuleLine,b:RuleLine):HTMLElement[]{
    // A press settles only what the server found in the lines as they stand: after an edit there is none until its check has answered.
    const win=(first:boolean)=>()=>{if(r.unsettled())return;r.edit(d=>{for(const x of g){const [p,q]=x.line_ids.map(id=>d.lines.find(l=>l.id===id));const w=first?p:q,loser=first?q:p;/* Settled with the first of the group: a line of another clinic may have moved since the last check. */const who=w&&loser&&saysAll(w,loser)?without(loser.who,w.who):null;if(loser&&who)loser.who=who;}});};
    const can=(w:RuleLine,loser:RuleLine)=>r.editable&&!r.unsettled()&&!(e.safety&&!e.mixed_safety)&&!setsSafety(e,loser)&&saysAll(w,loser)&&!!without(loser.who,w.who);
    const mine=(l:RuleLine)=>l.numbers.max?.value??null,floor=(l:RuleLine)=>l.numbers.min?.value??null;
    const strict=mine(a)!=null&&mine(b)!=null?Math.min(mine(a)!,mine(b)!):floor(a)!=null&&floor(b)!=null?Math.max(floor(a)!,floor(b)!):null;
    const one=(l:RuleLine,o:RuleLine,first:boolean)=>can(l,o)?side(l,win(first),`This number wins: line ${lines().indexOf(l)+1}`,'This number wins for the people both lines reach. It joins your changes until you propose it.',true):side(l,()=>r.open(l.id),`Open line ${lines().indexOf(l)+1}`,'Open this line',true);
    // The number that counts says how strong it is: a wish that is stricter than a must is still a wish. Of two equal ones the stronger is named.
    const strength=[a,b].filter(l=>strict!=null&&(mine(a)!=null&&mine(b)!=null?mine(l):floor(l))===strict).map(l=>bigNumber(e,l,lines,r.names,r.draft.settings,r.inherited(l.id),r.applied(l.id)).levels)
      .sort((x,y)=>Number(y.some(isMust))-Number(x.some(isMust)))[0]||[];
    const keep=el('button',{type:'button',class:'wr-pickside is-now','data-tip':'What happens now'},strict==null?wbIcon('check',16):el('b',{},String(strict)),...strength,el('span',{},'Keep both, stricter counts'));
    keep.addEventListener('click',()=>desk.list().acknowledge(g));
    // A must can win over a wish, never the other way round: said where the choice is missing.
    const waits=r.editable?r.unsettled():'',held=r.editable&&(losesAMust(a,b)||losesAMust(b,a));
    return [one(a,b,true),one(b,a,false),...(desk.list().canEdit?[keep]:[]),...(waits?[el('small',{class:'muted',role:'status'},waits)]:held?[el('small',{class:'muted'},'The mandatory number always counts.')]:[])];
  }
  function reveal(id:string){opened=id;const l=lineOf(id);if(!l||placeAt.get(e.id)===placeKey(l)&&(!held.has(id)||asTable.has(e.id)))return;placeAt.set(e.id,placeKey(l));refresh();}
  const setTable=(on:boolean)=>{on?asTable.add(e.id):asTable.delete(e.id);refresh();};
  return {rule:r,root,refresh,setTable,ids:()=>asTable.has(e.id)&&own?own.ids():ids(),position:id=>asTable.has(e.id)&&own?own.position(id):position(id),reveal};
}
/** A finding's sentence under its title: "Line 1 at least 3; …" where the sentence begins with the title itself. */
const underTitle=(title:string,said:string)=>said.startsWith(title+': ')?said.slice(title.length+2).replace(/^./,c=>c.toUpperCase()):said;
/** "≤ 5" of "≤ 5 duties per calendar week": the unit is the card's own. */
const shortNumber=(said:string)=>/^[≤≥=→]?\s*[\d.,]+(?:\s*[–-]\s*[\d.,]+)?/.exec(said)?.[0].trim()||said.split(' · ')[0];
const isMust=(badge:HTMLElement)=>badge.dataset.level==='mandatory';
type Setting=RuleLine['numbers'][string];
const STRENGTHS=['mandatory','critical','high','medium','low'];
/** How strong a number is, 0 the strongest. One without a word is a must, as the server reads it. A strength left to a
 *  broader line, and a word not known here, are read the careful way (`unknown`): the weakest for a number that would
 *  take another's place, the strongest for the one that would lose it. */
const rank=(n:Setting,unknown:number)=>{const at=n?.level===undefined?0:STRENGTHS.indexOf(String(n.level));return at<0?unknown:at;};
/** Whether a number counts at all: it has a value (or needs none) and is not off, which the server never applies. */
const counts=(k:string,n:Setting)=>(k==='apply'||n?.value!=null)&&n?.level!=='off';
/** Whether one number may stand in for another: at least as strong, and never "no number" in place of a number. */
const standsIn=(k:string,w:Setting,o:Setting)=>!counts(k,o)||counts(k,w)&&rank(w,9)<=rank(o,0);
/** Whether a number that is a must for certain would be lost to a weaker number, or to none, if the first line won. A strength
 *  left to a broader line, and a word not known here, may be a wish: then nothing is said of a must. */
export const losesAMust=(w:RuleLine,o:RuleLine)=>Object.entries(o.numbers).some(([k,v])=>v?.level==='mandatory'&&counts(k,v)&&!(w.numbers[k]&&standsIn(k,w.numbers[k],v)));
const same=(a:unknown,b:unknown)=>JSON.stringify(a??null)===JSON.stringify(b??null);
/** Leaving the winner's people out of the other line is safe only when the winner says everything that line says for
 *  them: each of its numbers, at least as strongly, counted the same way, at the same places and duty types, on all its
 *  days and hours, for as long as it holds. The server finds "both apply" at one same place only, but an edit made here
 *  since then may have moved one of the lines, and the finding stands until the next check has answered. */
export const saysAll=(w:RuleLine,o:RuleLine)=>Object.entries(o.numbers).every(([k,v])=>!v||!!w.numbers[k]&&standsIn(k,w.numbers[k],v))
  &&placeKey(w)===placeKey(o)&&same(w.measure,o.measure)&&same(w.period,o.period)&&same(w.settings||{},o.settings||{})&&same(w.source_bindings||{},o.source_bindings||{})&&same(w.apply_max_deficit,o.apply_max_deficit)
  &&daysOf(o).every(d=>daysOf(w).includes(d))&&(wholeDay(w)||w.start_time===o.start_time&&w.end_time===o.end_time)
  &&(!w.starts_on||!!o.starts_on&&o.starts_on>=w.starts_on)&&(!w.ends_on||!!o.ends_on&&o.ends_on<=w.ends_on)&&w.calendar_entry_id==null;
/** A condition that is a plain list and nothing else: every other form a condition can have is kept as it is. */
const plain=(c:Condition|Conditions|undefined,op:string):c is Condition=>!!c&&!('conditions' in c)&&(c.op||'any')===op&&c.values?.length>0&&c.value==null&&!c.entry_names?.length&&c.count!=='each';
const WHO_CONDITIONS=20,WHO_VALUES=500;  // contracts Conditions and Condition: at most this many
/** The same who without the people another names: whoever it held for before, minus those, and nobody else. Every
 *  condition stays as it was; the exclusion is added beside them, or to a plain one of the same field. Null where that
 *  cannot be promised: the others are not named by one plain list; the line's own people are joined by "any"; or it is
 *  for everyone, and would become a line for a group that takes the number of every other line for everyone
 *  (rule_lines.tier). */
export function without(t:Conditions|null|undefined,out:Conditions|null|undefined):Conditions|null{
  const c=out?.conditions?.length===1&&out.count!=='each'?out.conditions[0]:undefined,kept=t?.conditions||[];
  if(!plain(c,'any')||!t||!kept.length||kept.length>1&&t.match==='any'||t.count==='each')return null;
  const at=kept.findIndex(x=>plain(x,'none')&&x.field===c.field);
  if(at<0&&kept.length>=WHO_CONDITIONS)return null;
  const same=kept[at] as Condition|undefined,add:Condition={field:c.field,op:'none',values:[...new Set([...(same?.values||[]),...c.values])]};
  if(add.values.length>WHO_VALUES)return null;
  return {match:'all',conditions:at<0?[...kept,add]:kept.map((x,n)=>n===at?add:x)} as Conditions;
}
