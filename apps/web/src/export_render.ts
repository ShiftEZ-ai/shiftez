/** Draws an export's layout (export_layout.ts) as one real table: the same rows in the preview, print, PNG and the HTML
 *  file. Names and words wrap or widen their column, never cut; every mark is stamped into the one key (dom.ts legend).
 *  Also the HTML file itself: the drawn table, the app's own rules for what it draws, and nothing else (no script, no
 *  link, no request). */
import {bidi,collator,el,legend,legendMark,markOf,plural,type Child} from './dom.js';
import {EXTERNAL_MARK,LEGEND_ORDER,NC,OVER_KEY,UNCOUNTED,UNCOUNTED_KEY,type LegendItem} from './marks.js';
import {PRINT_DIMENSIONS} from './generated.js';
import {filteredLine} from './export_filtered.js';
import {ROLE_GAP_WORDS,type RoleGap} from './planner_logic.js';
import {PROBLEM_KEY} from './team_view.js';
import {axisName,barColumns,countWords,coverOfCell,coverWords,dayBlocks,fieldName,hiddenWords,hoursWords,isOvernight,isTimeAxis,lackWords,lineTotal,openLeft,openWords,dayWords,timeWords,STATE_WORDS,saidOf,UNSAID,
  type Bar,type Column,type Cover,type FieldKey,type Group,type Item,type LayoutModel,type Line,type Person} from './export_layout.js';

const markItem=(k:Person['marks'][number]):LegendItem=>k==='ext'?EXTERNAL_MARK:legendMark(k);
/** A person's mark in words, for the CSV and accessible names. */
export const markWords=(k:Person['marks'][number])=>markItem(k).on===false?'':markItem(k).label;

const graphemes=typeof Intl.Segmenter==='function'?new Intl.Segmenter(undefined,{granularity:'grapheme'}):null;
const LONG=22,PIECE=11;
/** The most duty codes a month of bars also names in its key. */
const CODES_KEYED=12;
/** Words that may break: a hyphenated name breaks at its hyphens, and only a run of letters longer than any column wants
 *  (22) gets places to break at, whole characters apart. Nothing is added to the text itself. */
export function breakable(text:string):Child[]{
  if(!text.split(/[\s-]+/).some(w=>w.length>LONG))return [text];
  return text.split(/([\s-]+)/).flatMap((w):Child[]=>{if(w.length<=LONG)return [w];
    const chars=graphemes?[...graphemes.segment(w)].map(s=>s.segment):[...w],out:Child[]=[];
    for(let i=0;i<chars.length;i+=PIECE)out.push(...(i?[el('wbr')]:[]),chars.slice(i,i+PIECE).join(''));
    return out;});
}
/** A name or label from a record: isolated, so its own direction never reorders what is beside it. */
const words=(text:string,attrs:Record<string,unknown>={})=>{const parts=breakable(text);return parts.length===1?bidi(text,attrs):el('bdi',attrs,...parts);};

export interface Rendered{root:HTMLElement;legend:HTMLElement;/** Sessions drawn, by id. */drawn:Set<string>}
/** Leaves in each bar of `root`, laid out at the size it is kept, only what fits its one line: what wrapped under it is
 *  taken out, so the key names no code that is not on the sheet and the file holds no words nobody sees. A bar too short
 *  for its coverage's letters (a morning in a week) has them beside it, where that side is free. */
export function settleBars(root:Element){
  const under:HTMLElement[]=[];
  for(const bar of root.querySelectorAll('.xl-bar')){const strut=bar.firstElementChild as HTMLElement|null;if(!strut?.nextElementSibling)continue;
    const line=strut.offsetTop+strut.offsetHeight/2;for(let n=strut.nextElementSibling as HTMLElement|null;n;n=n.nextElementSibling as HTMLElement|null)if(n.offsetTop>line)under.push(n);}
  const taken=new Map<Element,DOMRect[]>(),short=under.filter(n=>n.matches('.xl-letter')).map(n=>({n,bar:n.parentElement!,wide:n.getBoundingClientRect().width,box:n.parentElement!.getBoundingClientRect(),row:n.closest('tr')!}));
  for(const {row} of short)if(!taken.has(row))taken.set(row,[...row.querySelectorAll('.xl-bar')].map(b=>b.getBoundingClientRect()));
  const put=short.flatMap(({n,bar,wide,box,row})=>{const cells=[...row.querySelectorAll('.xl-cell:not(.xl-total)')],first=cells[0].getBoundingClientRect().left,last=cells.at(-1)!.getBoundingClientRect().right,all=taken.get(row)!;
    const free=(left:number)=>left>=first&&left+wide<=last&&!all.some(o=>o.left<left+wide&&o.right>left&&o.top<box.bottom-1&&o.bottom>box.top+1);
    const pad=wide*.15,after=free(box.right+pad),before=!after&&free(box.left-pad-wide);if(!after&&!before)return [];
    all.push(new DOMRect(after?box.right+pad:box.left-pad-wide,box.top,wide,box.height));return [{n,bar:bar as HTMLElement,after}];});
  for(const n of under)n.remove();
  for(const {n,bar,after} of put){const of=(k:string)=>bar.style.getPropertyValue(k),b=el('b',{class:`xl-beside${after?'':' xl-before'} ${bar.className.match(/duty-\w+/)?.[0]||''}`,'aria-hidden':'true'},n.textContent!);
    b.style.setProperty('--from',String(Number(of('--from'))+(after?Number(of('--span')):0)));b.style.setProperty('--lane',of('--lane'));b.style.setProperty('--share',of('--share'));bar.after(b);}
}
/** Whether every bar of `root`, laid out, can say its coverage: inside it or beside it. Where one cannot, the whole sheet
 *  goes by two letters, so no page mixes the two and no bar is left without. It settles the bars it is asked about. */
export function lettersFit(root:Element):boolean{const n=()=>root.querySelectorAll('.xl-letter,.xl-beside').length,had=n();settleBars(root);return n()===had;}
/** Whether a sheet of bars has codes longer than the two letters every bar has room for. */
export const longCodes=(m:LayoutModel):boolean=>m.layout.kind==='bars'&&m.layout.group_by!==m.layout.colour_by&&m.groups.some(g=>g.lines.some(x=>x.bars.some(b=>b.item.letter!==b.item.short)));
/** Runs steps to their end at once; a caller on screen takes them one at a time, so the page stays usable. */
export function drain<T>(steps:Generator<void,T>):T{for(;;){const s=steps.next();if(s.done)return s.value;}}
/** What the sheet goes without: its key, or its title. What is off is in no tip and no name for a screen reader either. */
export interface Off{key?:boolean;title?:boolean;/** Bars say two letters, for the codes do not all fit (`lettersFit`). */codes?:boolean}
/** Draws the layout, or a page's part of it: only the columns `only` names, when it is wider than the page. */
export const renderLayout=(m:LayoutModel,only?:readonly string[],off?:Off):Rendered=>drain(drawLayout(m,only,off));
/** The same in steps: a pause after every few rows. */
export function* drawLayout(m:LayoutModel,only?:readonly string[],without:Off={}):Generator<void,Rendered>{
  const key=legend('Key'),l=m.layout,drawn=new Set<string>(),bars=l.kind==='bars',counts=l.cells==='counts',list=l.kind==='list';
  const keep=only&&new Set(only),picked=m.columns.map((c,i)=>({c,i})).filter(x=>!keep||keep.has(x.c.key));
  const columns=bars?barColumns(m,picked.map(x=>x.c)):picked.map(x=>x.c),at=new Map(picked.map(x=>[x.c.key,x.i]));
  const dense=(bars||counts)&&columns.length>14,last=!only||only.at(-1)===m.columns.at(-1)?.key;

  // On one part of the dates, people without a duty in it are counted under it, not listed: each is in the part they work in.
  const part=picked.length<m.columns.length&&m.personRows&&isTimeAxis(l.columns)?new Set(picked.map(x=>x.c.key)):null;
  const idle=part&&((line:Line)=>!(bars?line.bars.some(b=>part.has(b.day)):[...part].some(k=>line.cells.get(k)?.length)));

  // ---- Marks, each drawn through the key ----
  // An entry's id in the key: a stamp is a list parted by spaces, so what a record says is never one itself.
  const ids=new Map<string,string>(),entry=(kind:string,of:string)=>{const k=kind+':'+of;if(!ids.has(k))ids.set(k,`${kind}:${ids.size}`);return ids.get(k)!;};
  const says=new Set<string>([l.rows,list?'':l.columns,l.group_by]),field=new Set(m.fields);
  // The colour's own meaning in words: said by an axis, a field, or the short code this adds.
  const colourSaid=(l.colour_by==='type'?says.has('type')||l.rows==='none'&&!list||field.has('duty')||field.has('code'):says.has(l.colour_by)||field.has(l.colour_by as FieldKey));
  const chip=(code:string,hue:string)=>el('b',{class:`xl-code duty-${hue}`},code);
  // Colour by duty type with its code shown: the code's own entry shows the colour, so it is never keyed twice.
  // A coloured heading beside it (its row's duty, its group), or its own name in the card, names the colour already: the key does not say it again.
  const headed=l.colour_by==='type'&&(l.rows==='none'&&!list||field.has('duty')&&l.kind!=='bars')||m.groups.some(g=>g.hue);
  const colour=<T extends Element>(n:T,i:Item):T=>i.state==='closed'||i.context||headed&&!(l.colour_by==='type'&&field.has('code')&&i.code)?n:l.colour_by==='type'&&field.has('code')&&i.code?codeMark(n,i)
    :key.mark(n,entry('c',i.colourKey),!colourSaid&&i.colourCode?chip(i.colourCode,i.hue):el('span',{class:`xl-swatch duty-${i.hue}`,'aria-hidden':'true'}),i.colourName||'No '+axisName(l.colour_by,false).toLowerCase(),LEGEND_ORDER.colour);
  // Where times are shown, a duty code in the key also says its hours, when every duty with it has the same.
  const codeTimes=new Map<string,Set<string>>();
  const each=(f:(i:Item)=>void)=>{for(const g of m.groups)for(const line of g.lines){for(const x of line.cells.values())x.forEach(f);for(const b of line.bars)f(b.item);}};
  if(field.has('code'))each(i=>{const k=i.code+'|'+i.typeName;codeTimes.set(k,(codeTimes.get(k)||new Set()).add(timeWords(i.start,i.end,m.zone)));});
  // The codes stand in the key by their letters, so one is found without reading them all.
  const codeAt=new Map([...codeTimes.keys()].sort(collator.compare).map((k,i)=>[k,LEGEND_ORDER.code+(i+1)/1e4]));
  const typeTimes=new Map<string,Set<string>>();if(bars&&field.has('time'))each(i=>typeTimes.set(i.colourKey,(typeTimes.get(i.colourKey)||new Set()).add(timeWords(i.start,i.end,m.zone))));
  function codeMark<T extends Element>(n:T,i:Item):T{const k=i.code+'|'+i.typeName,times=[...codeTimes.get(k)||[]];
    return key.mark(n,entry('code',k),chip(i.code,l.colour_by==='type'&&!bars?i.hue:'slate'),i.typeName+(field.has('time')&&times.length===1?' · '+times[0]:''),codeAt.get(k)??LEGEND_ORDER.code);}
  /** A compact cell leaves its times to the key, unless one code has several or there is no key. */
  const timeKeyed=(i:Item)=>l.compact&&!bars&&!without.key&&field.has('code')&&!!i.code&&codeTimes.get(i.code+'|'+i.typeName)?.size===1;
  const code=(i:Item)=>codeMark(chip(i.code,i.state==='closed'||i.context||l.colour_by!=='type'?'slate':i.hue),i);
  const mark=(k:Person['marks'][number])=>{const x=markItem(k);if(!x||x.on===false)return null;return key.mark(markOf(x,'letters'),'mark:'+x.key,markOf(x,'letters'),x.label,LEGEND_ORDER.mark);};
  const state=(p:Person)=>p.state?el('em',{class:'xl-state'},STATE_WORDS[p.state]):null;
  const uncounted=(p:Person)=>p.uncounted?key.mark(markOf(NC,'letters'),'nc',markOf(NC,'letters'),NC.label,LEGEND_ORDER.mark):null;
  // On published paper as a number, never at a name; in brackets where days are narrow.
  const outOf=(n:number,brief=dense||m.dayBars):(string|HTMLElement)[]=>{const said=(k:number)=>brief?`(${k})`:`${k} ${UNCOUNTED}`;
    return n?[' ',key.mark(el('small',{class:'xl-state xl-whole','aria-label':`${n} ${UNCOUNTED}`},said(n)),'uncounted',el('small',{class:'xl-state lg-mark','aria-hidden':'true'},said(3)),UNCOUNTED_KEY,LEGEND_ORDER.state)]:[];};
  // Who is missing says so in words, in the dashed box of an open place, so black and white loses nothing.
  const need=(p:Person)=>{if(!p.problem)return null;const shape=p.problem.open?'xl-open':'xl-state',words=p.problem.words;
    return key.mark(el('span',{class:shape},words),'need',el('span',{class:shape+' lg-mark','aria-hidden':'true'},words),PROBLEM_KEY,LEGEND_ORDER.state);};
  // A label without a name (codes, numbers) is named in the key.
  const parts=l.label?.parts,nameless=!!parts&&!parts.some(p=>p==='short'||p==='full'||p==='first');
  const named=<T extends Element>(n:T,p:{id:string;name:string;full:string}):T=>nameless&&p.name!==p.full?key.mark(n,entry('p',p.id),el('b',{},p.name),p.full,LEGEND_ORDER.layer):n;
  const weekend=<T extends Element>(n:T,c:Column):T=>{if(c.weekend)key.mark(n,'weekend','lg-weekend','Weekend',LEGEND_ORDER.day);return n;};
  const open=<T extends Element>(n:T):T=>key.mark(n,'open',el('span',{class:'xl-open lg-mark','aria-hidden':'true'},'1'),'Open place',LEGEND_ORDER.state);
  // A team lead or a skill nobody here has: in words at the session, a "!" where only numbers fit (words again without a key).
  const lacking=(r:RoleGap)=>el('span',{class:'xl-open'},ROLE_GAP_WORDS[r]);
  const LACKS={lead:'!TL',role:'!'} as const;  // two marks: a sheet may lack both
  const lackMark=(r:RoleGap):HTMLElement=>without.key?lacking(r):key.mark(el('span',{class:'xl-open xl-lacks','aria-label':ROLE_GAP_WORDS[r]},LACKS[r]),'role-'+r,el('span',{class:'xl-open lg-mark','aria-hidden':'true'},LACKS[r]),ROLE_GAP_WORDS[r],LEGEND_ORDER.state);
  const lacksIn=(c:Cover|null)=>(c?.roles||[]).flatMap(r=>[' ',lackMark(r)]);
  const closed=<T extends Element>(n:T):T=>key.mark(n,'closed',bars?el('span',{class:'xl-bar xl-off lg-mark','aria-hidden':'true'}):el('span',{class:'xl-closed lg-mark','aria-hidden':'true'},'Closed'),'Closed session',LEGEND_ORDER.state);
  const context=<T extends Element>(n:T):T=>key.mark(n,'ctx',bars?el('span',{class:'xl-bar xl-context lg-mark','aria-hidden':'true'}):el('span',{class:'xl-context lg-mark','aria-hidden':'true'},'Name'),'Published, read-only',LEGEND_ORDER.layer);

  const personNode=(p:Person,tag:'li'|'span'='span'):HTMLElement=>named(el(tag,{class:'xl-person'+(l.compact&&p.name.length<=16?' xl-keep':'')+(p.depth?' xl-under':'')+(p.state?' xl-'+p.state:'')},
    p.depth?key.mark(el('span',{class:'xl-branch','aria-hidden':'true'},'└'),'team',el('span',{class:'xl-branch lg-mark','aria-hidden':'true'},'└'),'Supervised by the person above',LEGEND_ORDER.code):null,
    words(p.name),p.uncounted?'\u00a0':null,uncounted(p),...p.marks.map(mark).flatMap(n=>n?[' ',n]:[]),...p.tags.flatMap(t=>[' ',el('span',{class:`tag-chip duty-${t.colour}`,'data-lg-self':''},'#'+t.name)]),p.state?' ':null,state(p),p.problem?' ':null,need(p)),p);

  /** What an item says, in the fields' order: its short facts on one line that wraps, its people beneath each other. */
  const itemNodes=(i:Item,coded=false):Child[]=>{
    const out:Child[]=[],facts=new Map(i.facts.map(f=>[f.key,f.text]));let line:HTMLElement|null=null;
    const say=(n:Child)=>{if(!line)out.push(line=el('div',{class:'xl-facts'}));else line.append(' ');line.append(n as Node);};
    if(facts.has('date'))say(el('span',{class:'xl-date'},facts.get('date')!));
    if(!colourSaid&&i.colourCode)say(chip(i.colourCode,i.state==='closed'||i.context?'slate':i.hue));
    for(const k of m.fields){
      if(k==='people'){if(i.people?.length&&l.compact)for(const [n,p] of i.people.entries()){const x=personNode({...p,depth:0});x.dataset.shift=i.id;if(n<i.people.length-1)x.append(',');say(x);}
        else if(i.people?.length){out.push(el('ul',{class:'xl-people'},...i.people.map(p=>{const n=personNode(p,'li');n.dataset.shift=i.id;return n;})));line=null;}
        if(i.others)say(key.mark(el('span',{class:'xl-muted'},'+'+plural(i.others,'other')),'others',el('span',{class:'xl-muted lg-mark','aria-hidden':'true'},'+2 others'),'Others on the session, not shown by the search',LEGEND_ORDER.state));for(const x of outOf(i.out,false))if(x!==' ')say(x);continue;}
      const text=facts.get(k as FieldKey);if(text===undefined||coded&&k==='code'||k==='time'&&timeKeyed(i))continue;
      say(k==='code'?code(i):el('span',{class:k==='time'?'xl-time':k==='duty'?'xl-duty':'xl-fact'},k==='time'||k==='hours'||k==='places'?text:words(text)));}
    if(i.self){for(const n of i.self.marks.map(mark))if(n)say(n);const s=state(i.self),out=uncounted(i.self),missing=need(i.self);if(s)say(s);if(out)say(out);if(missing)say(missing);for(const t of i.self.tags)say(el('span',{class:`tag-chip duty-${t.colour}`,'data-lg-self':''},'#'+t.name));}
    if(i.lead)say(el('span',{class:'xl-fact'},'with ',words(i.lead)));
    const left=openLeft(i);if(left)say(open(dense&&bars||l.compact&&!bars?el('span',{class:'xl-open','aria-label':openWords(left)},String(left)):el('span',{class:'xl-open'},bars?`${left} open`:openWords(left))));
    else if(i.role){if(!i.role_said)say(lacking(i.role));}
    else if(i.state==='none'&&(!m.personRows||list))say(el('span',{class:'xl-muted'},m.none));
    if(i.state==='closed')say(closed(el('span',{class:'xl-closed'},'Closed')));
    // Never an empty block of colour: with every field off it still says what it is.
    if(!out.length&&!coded)say(el('span',{class:'xl-duty'},UNSAID));
    return out;};
  const itemNode=(i:Item):HTMLElement=>{drawn.add(i.id);
    const n=el('div',{class:`xl-item ${i.state==='closed'?'xl-off':i.context?'xl-context':'duty-'+i.hue}${i.self?.state?' xl-'+i.self.state:''}`,'data-shift':i.id},...itemNodes(i));
    if(i.context)context(n);else colour(n,i);return n;};

  // ---- Cover: words and a number, never colour alone ----
  const coverCell=(c:Cover|null,col:Column):HTMLElement=>{
    const n=weekend(el('td',{class:'xl-cover'+(col.weekend?' weekend':'')+(!c?'':!c.known?' xl-unknown':c.open||c.have<c.need?' xl-short':c.have>c.need?' xl-over':'')}),col);if(!c)return n;
    if(!c.known){n.append(el('span',{'aria-label':'Cover not known'},'?'));return key.mark(n,'cover-unknown',el('b',{class:'lg-mark','aria-hidden':'true'},'?'),'Cover not known',LEGEND_ORDER.state);}
    // Every place filled is a tick, so the days that are short stand out; the numbers are in its name and in the data.
    if(c.need>0&&c.have===c.need&&c.full){n.append(el('span',{class:'xl-full','aria-hidden':'true'},'✓'),el('span',{class:'sr-only'},`${c.have} of ${c.need} places filled`),...outOf(c.out));
      return key.mark(n,'cover-full',el('span',{class:'xl-full lg-mark','aria-hidden':'true'},'✓'),'All places filled',LEGEND_ORDER.state);}
    // Narrow days break "300/312" after its stroke, and leave the open count to the numbers.
    const [have,need]=coverWords(c).split('/');n.append(el('b',{},have+'/',el('wbr'),need),...(c.open&&!dense?[' ',el('small',{},`${c.open} open`)]:!c.open&&c.have>c.need&&!dense?[' ',el('small',{},'over')]:[]),...outOf(c.out));if(c.have>c.need)key.mark(n,'cover-over',el('b',{class:'lg-mark','aria-hidden':'true'},'5/2'),OVER_KEY,LEGEND_ORDER.state);n.append(...lacksIn(c));
    if(c.open||c.roles.length)n.setAttribute('aria-label',[`${c.have} of ${c.need} places filled`,c.open?`${c.open} open`:'',...lackWords(c)].filter(Boolean).join(', '));
    return key.mark(n,'cover',el('b',{class:'lg-mark','aria-hidden':'true'},'2/3'),'Places filled / needed',LEGEND_ORDER.state);};

  // ---- Bars ----
  // A bar says its coverage in a few letters (its group's heading says it already where there is one), then what else
  // there is room for: a part that does not fit its bar is not drawn at all (`settleBars`), and the tip has it whole.
  // The tip, which is also its name for a screen reader, has the fields that are on and no other.
  // Published and closed bars say the same letters as the rest: grey is all that sets them apart.
  const grouped=l.group_by===l.colour_by,typed=l.colour_by==='type';
  // Codes no one asked for, of so many duty types that their key would outgrow the sheet: those are left out.
  const kinds=new Set<string>();if(bars&&field.has('code'))each(i=>{if(i.code)kinds.add(i.code);});
  const codes=!!l.properties||!m.dayBars||kinds.size<=CODES_KEYED;
  const spanWords=(days:readonly string[])=>days.length>1?`${dayWords(days[0])} – ${dayWords(days.at(-1)!)}`:dayWords(days[0]);
  // Its coverage by name where a heading or the key says it, else as the letters drawn.
  const letterOf=(i:Item)=>without.codes?i.short:i.letter,covers=(i:Item)=>grouped||!without.key?i.colourName:letterOf(i);
  /** What a bar stands for, a line for each different duty. */
  const tip=(items:readonly Item[],days:readonly string[]):string=>{
    const said=new Map<string,string[]>();for(const i of items){const own=i.self?[...i.self.marks.map(k=>markItem(k)?.label||''),...saidOf(i.self),...i.self.tags.map(t=>'#'+t.name)].filter(Boolean):[];
      const facts=i.facts.filter(f=>f.key!=='date').map(f=>f.text);
      const k=[...new Set([covers(i),...facts,i.state==='closed'?'Closed':i.context?'Published':i.open?openWords(i.open):i.role?ROLE_GAP_WORDS[i.role]:i.state==='none'?m.none:''])].filter(Boolean).concat(own,i.lead?'with '+i.lead:[]).join(' · ');said.set(k,[...(said.get(k)||[]),i.date]);}
    return said.size===1?`${[...said.keys()][0]} · ${spanWords(days)}`:[...said].map(([k,on])=>`${on.map(dayWords).join(', ')}: ${k}`).join('\n');};
  const barNode=(items:Item[],days:string[],at:{from:number;span:number;lane:number;share:number},overnight:boolean):HTMLElement=>{
    const i=items[0],off=i.state==='closed'||i.context,all=<T>(f:(x:Item)=>T|undefined|'')=>{const v=f(i);return v&&items.every(x=>f(x)===v)?v:undefined;},words=tip(items,days);
    for(const x of items)drawn.add(x.id);
    const n=el('span',{class:`xl-bar ${i.state==='closed'?'xl-off':i.context?'xl-context':'duty-'+i.hue}${i.state==='open'||i.state==='role'?' xl-gap':i.state==='none'?' xl-none':''}${overnight&&l.overnight&&!off&&i.state==='duty'?' xl-night':''}${i.self?.state?' xl-'+i.self.state:''}${i.self?.problem?' xl-alone':''}${i.self?.uncounted?' xl-hollow':''}`,
      'data-shift':items.map(x=>x.id).join(' '),role:'img',title:words,'aria-label':words},el('i',{class:'xl-strut'}));
    n.style.setProperty('--from',String(Math.round(at.from*1e4)/1e4));n.style.setProperty('--span',String(Math.round(at.span*1e4)/1e4));n.style.setProperty('--lane',String(at.lane));n.style.setProperty('--share',String(at.share));
    const say=(x:Child|undefined)=>{if(x)n.append(x as Node);};
    const letters=letterOf(i);if(!grouped&&letters){say(el('b',{class:'xl-letter'},letters));
      const times=typed?new Set(typeTimes.get(i.colourKey)):null;
      key.mark(n,entry('c',i.colourKey),el('b',{class:`xl-code duty-${i.hue}`},letters),(i.colourName||'No '+axisName(l.colour_by,false).toLowerCase())+(times?.size===1?' · '+[...times][0]:''),LEGEND_ORDER.colour);}
    if(i.state==='closed')closed(n);else if(i.context)context(n);
    const open_=items.reduce((a,x)=>a+x.open,0)/days.length;
    if(i.state==='open'||open_>0){key.mark(n,'gap',el('span',{class:'xl-bar xl-gap lg-mark','aria-hidden':'true'}),'Open places',LEGEND_ORDER.state);if(open_>1)say(el('b',{},String(open_)));}
    if(i.state==='role'&&i.role)say(lackMark(i.role));
    if(i.self?.state)say(el('em',{},STATE_WORDS[i.self.state]));
    // Hollow, for the mark seldom has room in a bar.
    if(i.self?.uncounted){key.mark(n,'nc-bar',el('span',{class:`xl-bar xl-hollow duty-${i.hue} lg-mark`,'aria-hidden':'true'}),NC.label,LEGEND_ORDER.state);say(el('span',{},NC.short));}
    if(i.self?.problem){key.mark(n,'alone',el('span',{class:'xl-bar xl-alone lg-mark','aria-hidden':'true'}),PROBLEM_KEY,LEGEND_ORDER.state);say(el('em',{},i.self.problem.words));}
    if(days.length>1)say(key.mark(el('span',{class:'xl-run'},'×'+days.length),'times',el('b',{class:'xl-times lg-mark','aria-hidden':'true'},'×3'),'Days in a row',LEGEND_ORDER.state));
    if(overnight&&l.overnight&&!off&&i.state==='duty')key.mark(n,'night',el('span',{class:`xl-bar xl-night duty-${i.hue} lg-mark`,'aria-hidden':'true'}),'Overnight',LEGEND_ORDER.state);
    for(const k of m.fields){
      if(k==='code'){const c=codes&&!(typed&&!grouped)&&all(x=>x.code);if(c)say(codeMark(el('span',{},c),i));continue;}
      if(k==='time'){say(all(x=>timeWords(x.start,x.end,m.zone))&&el('span',{},timeWords(i.start,i.end,m.zone)));continue;}
      const t=all(x=>x.facts.find(f=>f.key===k)?.text);if(t)say(el('span',{},t));}
    if(i.self&&all(x=>JSON.stringify([x.self?.marks,x.self?.tags,x.self?.uncounted]))){for(const k of i.self.marks)if(k!=='sup'&&k!=='tr')say(mark(k)||undefined);for(const t of i.self.tags)say(el('span',{},'#'+t.name));}  // who supervises whom is in the tip and the data: a bar says what is wrong with it
    return n;};
  /** A row's bars by the column each starts in. */
  const lineBars=(line:Line):{high:number;by:Map<string,HTMLElement[]>}=>{
    const by=new Map<string,HTMLElement[]>(),put=(day:string,n:HTMLElement)=>by.set(day,[...(by.get(day)||[]),n]),shown=new Set(columns.map(c=>c.key));
    if(m.dayBars){const blocks=dayBlocks(line,columns.map(c=>c.key),m.zone,l.overnight);
      for(const b of blocks)put(b.days[0],barNode(b.items,b.days,{from:0,span:b.days.length+b.into,lane:b.lane,share:b.share},b.overnight));
      return {high:Math.max(1,...blocks.map(b=>b.share)),by};}
    for(const b of line.bars)if(shown.has(b.day))put(b.day,barNode([b.item],[b.day],{from:b.left,span:b.width,lane:b.lane,share:line.lanes},isOvernight(b.item,m.zone)));
    return {high:Math.max(1,line.lanes),by};};
  /** The band over the bars: a quiet line where every place is filled, a number where one is open. */
  const bandCell=(c:Cover|null,col:Column):HTMLElement=>{
    const n=weekend(el('td',{class:'xl-cover xl-band'+(col.weekend?' weekend':'')}),col);if(!c)return n;
    if(!c.known){n.append(el('span',{'aria-label':'Cover not known'},'?'));return key.mark(n,'cover-unknown',el('b',{class:'lg-mark','aria-hidden':'true'},'?'),'Cover not known',LEGEND_ORDER.state);}
    const words=`${c.have} of ${c.need} places filled${c.open?`, ${c.open} open`:''}${lackWords(c).map(w=>', '+w).join('')}`;
    if(c.open){n.append(el('b',{class:'xl-lack','aria-label':words,title:words},String(c.open)),...outOf(c.out,true));return key.mark(n,'lack',el('b',{class:'xl-lack lg-mark','aria-hidden':'true'},'2'),'Places open that day',LEGEND_ORDER.state);}
    if(c.roles.length){n.append(...lacksIn(c).slice(1),...outOf(c.out,true));n.title=words;n.setAttribute('aria-label',words);return n;}
    if(c.known<c.sessions){n.append(el('span',{'aria-label':words+', the rest not known'},'?'));return key.mark(n,'cover-unknown',el('b',{class:'lg-mark','aria-hidden':'true'},'?'),'Cover not known',LEGEND_ORDER.state);}
    if(!c.full)return coverCell(c,col);  // open places are off: the figure that Places filled gives, and no count of what is open
    // Too many is not "all filled": how many more than needed, as the Schedule's own "over".
    if(c.have>c.need){const over=`${c.have} of ${c.need} places filled, ${c.have-c.need} over`;n.append(el('b',{class:'xl-lack xl-much','aria-label':over,title:over},`+${c.have-c.need}`),...outOf(c.out,true));return key.mark(n,'much',el('b',{class:'xl-lack xl-much lg-mark','aria-hidden':'true'},'+1'),'More people than needed',LEGEND_ORDER.state);}
    n.append(el('i',{class:'xl-filled',role:'img','aria-label':words,title:words}),...outOf(c.out,true));return key.mark(n,'filled',el('i',{class:'xl-filled lg-mark','aria-hidden':'true'}),'All places filled',LEGEND_ORDER.state);};

  // ---- The table ----
  const totals=(!last&&!idle||list||!l.totals)?[]:m.personRows?[...(counts?['Duties']:[]),...(!counts||field.has('hours')?['Hours']:[])]:counts?['Total']:[];
  const total=(line:Line,t:string)=>t==='Hours'?line.pseudo?'':String(Math.round(line.hours*10)/10):String(lineTotal(line)||'');
  const table=el('table',{class:`xl-table xl-${l.kind}${counts?' xl-counts':''}${dense?' xl-dense':''}${l.compact?' xl-compact':''}${m.personRows&&!bars&&!counts?' xl-persons':''}${isTimeAxis(l.rows)&&isTimeAxis(l.columns)?' xl-calendar':''}`}),body=el('tbody'),caption=without.title?null:el('caption',{class:'sr-only'},m.title);
  // Bars need days of one width; the least one holds a coverage's letters, or a duty's code where those are what bars say.
  table.style.setProperty('--cols',String(Math.max(1,columns.length)));
  if(bars){let letters=1,word=0;const lengths:number[]=[0];each(i=>{letters=Math.max(letters,grouped?field.has('code')?Math.min(4,i.code.length):1:Math.min(m.dayBars?4:3,letterOf(i).length));});
    for(const g of m.groups)for(const [name,own] of [[g.name,false],...g.lines.map(x=>[x.name,true])] as [string,boolean][]){if(own)lengths.push(name.length);for(const w of name.split(/[\s-]+/))word=Math.max(word,Math.min(22,w.length));}
    table.style.setProperty('--totals',String(totals.length));
    table.style.setProperty('--day-min',`${m.dayBars?8+letters*8:Math.max(40,12+letters*8)}px`);
    table.style.setProperty('--day-web',`${Math.round(1000/columns.length)}px`);
    // The names' column holds its longest word whole, and most names on one line.
    table.style.setProperty('--head',`${Math.round(Math.min(210,Math.max(120,14+word*8,14+lengths.sort((a,b)=>a-b)[Math.floor((lengths.length-1)*(m.dayBars?.85:1))]*6.2)))}px`);
    table.style.setProperty('--head-phone',`${Math.round(Math.min(190,Math.max(112,14+word*9)))}px`);}
  const ticks=bars&&!m.dayBars&&columns.length<=8;
  // The month is said where it begins: on the page's first day, and on the first of a month.
  // A sheet of bars within one month has that month in its title.
  const oneMonth=m.dayBars&&new Set(columns.map(c=>c.key.slice(0,7))).size===1;
  const dateOf=(c:Column,n:number)=>l.columns!=='day'||!c.sub?c.sub:!oneMonth&&(!n||c.key.slice(8)==='01'||c.tail)?dayWords(c.key).split(' ').slice(1).join(' '):String(Number(c.key.slice(8)));
  /** What a cell says, less the day it says it for: neighbours that say the same are one, "×3". */
  const same=(list:Item[])=>list.length?JSON.stringify(list.map(i=>[i.same,i.state,i.context,i.hue,i.code,i.typeName,timeWords(i.start,i.end,m.zone),i.facts.filter(f=>f.key!=='date'),i.people,i.others,i.out,i.self,i.lead,i.open])):'';
  const firstDay=[...m.days].sort()[0];
  let width:number;
  if(list){
    const facts=m.fields.filter(k=>!['lead','overtime','supervisor','tags','people'].includes(k)),people=l.rows==='person'||field.has('people');
    const cols:(FieldKey|'date'|'person'|'status')[]=['date'];for(const k of m.fields)if(k==='people')cols.push('person');else if(facts.includes(k))cols.push(k);
    if(l.rows==='person')cols.splice(1,0,'person');
    let status=false;each(i=>{if(i.context||i.state!=='duty')status=true;});if(status&&m.status)cols.push('status');
    width=cols.length;
    table.append(...(caption?[caption]:[]),el('thead',{},el('tr',{},...cols.map(k=>el('th',{scope:'col',class:'xl-col'},k==='date'?'Date':k==='person'?l.rows==='person'?'Person':'People':k==='status'?'Status':fieldName(k))))),body);
    for(const g of m.groups){
      if(m.groupHead)body.append(groupRow(g));
      for(const [n,line] of g.lines.entries())for(const i of [...line.cells.values()].flat()){
        if(n%25===24)yield;
        drawn.add(i.id);const said=new Map(i.facts.map(f=>[f.key,f.text]));
        const cell=(k:typeof cols[number]):Child[]=>k==='date'?[dayWords(i.date)]
          :k==='person'?i.self?[personNode(i.self),...(i.lead?[' ',el('small',{class:'xl-muted'},'with ',words(i.lead))]:[])]:[...(i.people?.length?[el('ul',{class:'xl-people'},...i.people.map(p=>personNode(p,'li')))]:i.role&&!people?[]:i.state==='none'||i.state==='open'&&people?[el('span',{class:'xl-muted'},m.none)]:[]),i.others?el('span',{class:'xl-muted'},'+'+plural(i.others,'other')):null,...outOf(i.out,false)]
          :k==='open'?i.open?[open(el('span',{class:'xl-open'},String(i.open)))]:i.role?[lacking(i.role)]:[]
          :k==='code'?said.has('code')?[code(i)]:[]
          :k==='duty'?[colour(el('span',{class:`xl-chip ${i.state==='closed'?'xl-off':'duty-'+i.hue}`},words(i.typeName)),i)]
          :k==='status'?[i.state==='closed'?closed(el('span',{class:'xl-closed'},'Closed')):i.context?context(el('span',{class:'xl-context'},'Published')):i.state==='none'&&!cols.includes('person')?m.none:'']
          :[k==='time'||k==='hours'||k==='places'?el('span',{class:'xl-time'},said.get(k)||''):words(said.get(k)||'')];
        body.append(el('tr',{class:'xl-row'+(i.state==='closed'?' xl-row-off':''),'data-shift':i.id},...cols.map((k,n)=>el(n?'td':'th',{class:n?'xl-cell':'xl-head',...(n?{'data-h':k==='person'?'People':k==='status'?'Status':fieldName(k as FieldKey)}:{scope:'row'})},...cell(k)))));}}
  }else{
    width=1+columns.length+totals.length;
    const corner=el('th',{scope:'col',class:'xl-corner'},[m.groupHead,m.rowHead].filter(Boolean).join(' · '));
    table.append(...(caption?[caption]:[]),el('thead',{},el('tr',{},m.dayBars?key.mark(corner,'days',el('b',{class:'lg-mark','aria-hidden':'true'},'↔'),'Bars show days, not hours',LEGEND_ORDER.day):corner,
      ...columns.map((c,n)=>weekend(el('th',{scope:'col',class:'xl-col'+(c.weekend?' weekend':'')+(c.tail?' xl-tail':'')+(isTimeAxis(l.columns)?' xl-day':''),'aria-label':c.label===c.head?undefined:c.label},
        el('span',{class:'xl-col-head'},isTimeAxis(l.columns)?c.head:words(c.head)),c.sub?' ':null,c.sub?el('span',{class:'xl-col-sub'+(m.dayBars&&/\D/.test(dateOf(c,n))?' xl-monthed':'')},dateOf(c,n)):null,
        ticks?el('span',{class:'xl-ticks','aria-hidden':'true'},...['06','12','18'].map(t=>el('i',{},t))):null),c)),
      // A part of the dates still adds up all of them.
      ...totals.map(t=>el('th',{scope:'col',class:'xl-col xl-total'},t,...(picked.length<m.columns.length?[' ',el('small',{},'whole range')]:[]))))),body);
    if(m.cover)body.append(el('tr',{class:'xl-row xl-cover-row'},el('th',{scope:'row',class:'xl-head'},bars&&field.has('open')?'Open places by day':'Places filled / needed'),...columns.map(c=>(bars?bandCell:coverCell)(c.tail?null:m.cover![at.get(c.key)!],c)),...totals.map(()=>el('td',{class:'xl-cell xl-total'}))));
    for(const all of m.groups){const g=idle?{...all,lines:all.lines.filter(x=>!idle(x))}:all;if(!g.lines.length&&all.lines.length)continue;
      if(m.groupHead&&!(bars&&g.lines.every(x=>x.pseudo&&x.name===g.name)))body.append(groupRow(g));
      for(const [n,line] of g.lines.entries()){if(n%25===24)yield;body.append(lineRow(line));}
      yield;}
  }
  if(!m.total)body.append(el('tr',{class:'xl-row'},el('td',{class:'xl-empty',colspan:String(width)},'No sessions on these days.')));

  function groupRow(g:Group):HTMLElement{
    const many=(k:string,n:number)=>{const d=PRINT_DIMENSIONS.find(x=>x.key===k);return d?plural(n,d.one,d.many):isTimeAxis(k)?plural(n,axisName(k,false).toLowerCase()):'';};
    const own=g.lines.filter(x=>!x.pseudo).length,bySession=list||l.rows==='none',n=bySession?g.sessions:own;
    // One is seen; more are counted.
    const size=n<2?'':bySession?plural(n,'session'):many(l.rows,n);
    const name=el('span',{class:'xl-group-name'},g.hue?el('span',{class:`xl-swatch duty-${g.hue}`,'aria-hidden':'true'}):null,g.hue?' ':null,words(g.name),size?' ':null,size?el('small',{},size):null);
    return el('tr',{class:'xl-group'+(g.hue?` xl-hued duty-${g.hue}`:'')},el('th',{scope:'rowgroup',class:'xl-group-head',colspan:g.cover?undefined:String(width)},name),
      ...(g.cover?[...columns.map(c=>(bars?bandCell:coverCell)(c.tail?null:g.cover![at.get(c.key)!],c)),...totals.map(()=>el('td',{class:'xl-cover xl-total'}))]:[]));}
  function lineRow(line:Line):HTMLElement{
    const isPerson=m.personRows&&!line.pseudo;
    const name=line.hue&&!line.pseudo?el('span',{class:`xl-chip duty-${line.hue}`},words(line.name)):words(line.name);
    const head=el('th',{scope:'row',class:'xl-head'},name,...line.facts.map(f=>el('small',{},f.key==='time'||f.key==='hours'?f.text:words(f.text))));
    if(isPerson)named(head,{id:line.key,name:line.name,full:line.full});
    // Days in a row that say the same are said once across them; a weekend keeps its own shade, so it starts anew.
    const strip=bars?lineBars(line):null;
    const runs:{c:Column;last:Column;days:Column[]}[]=[];let was='';
    for(const c of columns){const says=l.columns==='day'&&!bars&&!counts?same(line.cells.get(c.key)||[]):'',run=runs.at(-1);
      if(says&&says===was&&run!.last.weekend===c.weekend){run!.last=c;run!.days.push(c);}else runs.push({c,last:c,days:[c]});was=says;}
    return el('tr',{class:'xl-row'+(line.pseudo?' xl-pseudo':'')},head,...runs.map(({c,last:end,days:over})=>{
      const list=line.cells.get(c.key)||[],n=weekend(el('td',{class:'xl-cell'+(c.weekend?' weekend':'')+(c.tail?' xl-tail':''),'data-h':c.brief||c.label}),c);
      if(strip){const own=strip.by.get(c.key);if(own){const box=el('div',{class:'xl-strip'},...own);box.style.setProperty('--high',String(strip.high));n.append(box);}return n;}
      if(counts){for(const i of list)drawn.add(i.id);n.textContent=countWords(line,c.key,list);const own=coverOfCell(line,c.key);n.append(...outOf(own?.out||0,true),...lacksIn(own));if(list.length&&n.textContent.includes('/'))key.mark(n,'cover',el('b',{class:'lg-mark','aria-hidden':'true'},'2/3'),'Places filled / needed',LEGEND_ORDER.state);return n;}
      const date=isTimeAxis(l.rows)&&isTimeAxis(l.columns)?calendarDate(l.rows,l.columns,line.key,c.key,m.weekStart):null;
      if(date){const inside=m.days.has(date.day),first=!inside||date.day.slice(8)==='01'||date.day===firstDay;n.append(el('div',{class:'xl-day-num'},first?date.words:String(Number(date.day.slice(8)))));if(!inside)n.classList.add('xl-outside');}
      n.append(...list.map(itemNode));
      if(over.length>1){n.colSpan=over.length;n.classList.add('xl-span');n.dataset.h=`${c.brief||c.label} – ${end.brief||end.label}`;
        for(const d of over.slice(1))for(const i of line.cells.get(d.key)||[])drawn.add(i.id);
        for(const x of n.children)x.prepend(key.mark(el('b',{class:'xl-times'},'×'+over.length),'times',el('b',{class:'xl-times lg-mark','aria-hidden':'true'},'×3'),'The same each day it spans',LEGEND_ORDER.state));}
      return n;}),
      ...totals.map(t=>el('td',{class:'xl-cell xl-total','data-h':t},total(line,t))));}

  yield;key.follow([table]);
  const note=hiddenWords(m),unlisted=idle?m.groups.reduce((a,g)=>a+g.lines.filter(x=>!x.pseudo&&idle(x)).length,0):0;
  const root=el('div',{class:'xl-root'},table,unlisted?el('p',{class:'xl-note'},`${plural(unlisted,'person','people')} without a duty on these days ${unlisted===1?'is':'are'} not listed.`):null,note&&last?el('p',{class:'xl-note'},note):null);
  return {root,legend:key.root,drawn};
}
/** The least width a table's headings need, laid out beside it (`beside` is on the page): its longest word, not a guess. */
export function headingWidth(table:HTMLTableElement,beside:HTMLElement):number{
  const solo=el('table',{class:table.className},el('tbody',{},...[...table.tBodies[0].rows].map(r=>r.cells[0]).filter(c=>c&&!c.hasAttribute('colspan')).map(c=>el('tr',{class:c.parentElement!.className},c.cloneNode(true) as HTMLElement))));
  solo.style.setProperty('width','1px');beside.append(solo);const w=solo.offsetWidth;solo.remove();return w;
}
/** Gives a table's columns one width in `width`, after the headings' own and the totals'. A column keeps its share even
 *  where another needs more, so a table that is then too wide is laid out by its words instead. */
export function evenColumns(table:HTMLTableElement,width:number,heading:number){
  const cols=[...table.tHead!.rows[0].cells].filter(h=>h.matches('.xl-col:not(.xl-total)')),totals=table.tHead!.querySelectorAll('.xl-total').length;
  const each=(width-Math.max(heading,width*.1)-totals*58-4)/Math.max(1,cols.length);
  for(const h of cols)h.style.setProperty('width',`${Math.floor(Math.max(0,each)/width*1e4)/100}%`);
}
/** A calendar cell's own date ("14 Dec"), where rows are weeks and columns weekdays (or the other way round). */
function calendarDate(rows:string,columns:string,row:string,col:string,weekStart:number):{day:string;words:string}|null{
  const week=rows==='week'?row:columns==='week'?col:'',day=rows==='weekday'?row:col;if(!week)return null;
  const d=new Date(Date.parse(week+'T12:00:00Z')+((Number(day)-weekStart+7)%7)*864e5);
  const iso=d.toISOString().slice(0,10);return {day:iso,words:dayWords(iso).split(' ').slice(1).join(' ')};
}

// ---- The HTML file ----
const DROP=new Set(['script','style','link','meta','base','iframe','object','embed','img','picture','source','video','audio','canvas','template','noscript','input','select','textarea','form']);
const ATTRS=new Set(['class','style','scope','colspan','rowspan','title','role','lang','dir','hidden','data-h','viewbox','d','fill','stroke','stroke-width','stroke-linecap','stroke-linejoin','x','y','x1','x2','y1','y2','width','height','cx','cy','r','rx','ry','points','transform']);
const VOID=new Set(['wbr','br','hr']);
const escaped=(v:string)=>v.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
/** Markup of a drawn node: known attributes only, all text escaped, nothing that loads or runs. */
export function markup(n:Node,options:{radioFilters?:boolean}={}):string{
  if(n.nodeType===3)return escaped((n as Text).data);
  if(n.nodeType!==1)return '';
  const e=n as Element,tag=e.localName;
  // Only the offline filters opt in. Never serialise form data, arbitrary attributes or an action.
  if(options.radioFilters&&tag==='input'&&e.getAttribute('type')==='radio'){
    const radio=e as HTMLInputElement;
    return `<input type="radio" name="${escaped(e.getAttribute('name')||'')}"${radio.checked?' checked':''}>`;
  }
  if(DROP.has(tag)||!/^[a-z][a-z0-9]*$/i.test(tag))return '';
  const attrs=[...e.attributes].filter(a=>(ATTRS.has(a.name.toLowerCase())||(tag==='progress'&&['max','value'].includes(a.name))||a.name.startsWith('aria-'))&&!(a.name==='style'&&/url\(|expression|@import/i.test(a.value))).map(a=>` ${a.name}="${escaped(a.value)}"`).join('');
  return VOID.has(tag)?`<${tag}${attrs}>`:`<${tag}${attrs}>${[...e.childNodes].map(child=>markup(child,options)).join('')}</${tag}>`;
}
/** A view drawn as it is on screen, for a file: no tip, no name of its own for a screen reader and no unseen text, for
 *  nothing here can tell whether those speak of a field that is off. What it shows stays, as text. */
export function onlyShown(root:Element):void{
  root.querySelectorAll('.sr-only,[hidden]').forEach(n=>n.remove());
  for(const n of [root,...root.querySelectorAll('*')]){
    for(const {name} of [...n.attributes])if(['title','alt','data-tip'].includes(name)||name.startsWith('aria-')&&name!=='aria-hidden')n.removeAttribute(name);
    if(n.getAttribute('role')==='img')n.removeAttribute('role');}
}
/** Whether a selector can match what is drawn: every class and element it names is there, and it needs nothing the file
 *  does not carry (an id, a data attribute, a theme on the page). */
export function selectorFits(selector:string,classes:ReadonlySet<string>,tags:ReadonlySet<string>):boolean{
  let s=selector,was='';while(s!==was){was=s;s=s.replace(/:(?:not|is|where|has|host|nth-[\w-]+)\([^()]*\)/g,'');}
  if(/#|\[data-(?!h\b)|:root|:host|:popover|:modal|::backdrop/.test(s))return false;
  const bare=s.replace(/\[[^\]]*\]/g,'').replace(/::?[\w-]+(?:\([^)]*\))?/g,'');
  return [...bare.matchAll(/\.((?:[\w-]|\\.)+)/g)].every(x=>classes.has(x[1].replace(/\\/g,'')))
    &&[...bare.replace(/\.(?:[\w-]|\\.)+/g,'').matchAll(/[a-z][\w-]*/gi)].every(x=>tags.has(x[0].toLowerCase()));
}
/** The page's own rules that apply to what is drawn, so the file looks as the preview does: its layers kept in order, no
 *  font file, image or import, and of the narrow-screen and print rules only the export's own. */
export function usedCss(root:Element,sheets:Iterable<CSSStyleSheet>=document.styleSheets as unknown as Iterable<CSSStyleSheet>,prefix?:string):string{
  const classes=new Set<string>(),tags=new Set<string>();
  for(const n of [root,...root.querySelectorAll('*')]){tags.add(n.localName);n.classList.forEach(c=>classes.add(c));}
  const parts=(s:string)=>{const out:string[]=[];let depth=0,from=0;for(let i=0;i<s.length;i++){if(s[i]==='('||s[i]==='[')depth++;else if(s[i]===')'||s[i]===']')depth--;else if(s[i]===','&&!depth){out.push(s.slice(from,i));from=i+1;}}out.push(s.slice(from));return out.map(x=>x.trim());};
  const read=(rules:CSSRuleList,own:boolean):string=>[...rules].map(r=>{
    if(r instanceof CSSStyleRule){if(own&&!/\.xl-/.test(r.selectorText))return '';
      const keep=parts(r.selectorText).filter(p=>(!prefix||p.startsWith(prefix))&&selectorFits(p,classes,tags)),text=r.style.cssText;return keep.length&&text&&!/url\(/i.test(text)?`${keep.join(',')}{${text}}`:'';}
    const group=r as CSSRule&{cssRules?:CSSRuleList;name?:string;conditionText?:string;nameList?:readonly string[]};
    if(r.constructor.name==='CSSLayerStatementRule')return `@layer ${group.nameList!.join(',')};`;
    if(!group.cssRules)return '';
    if(r.constructor.name==='CSSLayerBlockRule'){const inner=read(group.cssRules,own);return inner?`@layer ${group.name}{${inner}}`:'';}
    if(r instanceof CSSMediaRule){if(/prefers-|forced-colors|hover|pointer/.test(group.conditionText!))return '';const inner=read(group.cssRules,true);return inner?`@media ${group.conditionText}{${inner}}`:'';}
    return '';}).filter(Boolean).join('\n');
  return [...sheets].map(x=>{try{return read(x.cssRules,false);}catch{return '';}}).filter(Boolean).join('\n');
}
/** The file: one page that opens anywhere, offline, and asks for nothing. Its own policy refuses scripts and requests.
 *  Every "<" in its rules is written as CSS escapes it, so no rule can end the style element or open another. */
export function htmlFile(title:string,root:Element,css:string,options?:Parameters<typeof markup>[1]):string{
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="referrer" content="no-referrer">
<title>${escaped(title)}</title>
<style>
${css.replace(/</g,'\\3C ')}
html{color-scheme:light;-webkit-text-size-adjust:100%}body{margin:0}@page{size:landscape;margin:10mm}
</style>
</head>
<body>
${markup(root,options)}
</body>
</html>
`;
}
/** What the file's title block and foot say, from the same Include choices as a page. */
export interface WebHead{facts?:string;title:string;department:string;period:string;status:string;draft:boolean;of?:DraftOf|null;filters:string[];printed:string;warning?:string}
const LONG_KEY=24;
/** Said on every page, picture and part of a draft, whatever else is switched off: one of them may be all that is passed on. */
export const DRAFT='Draft, not published';
export const draftMark=()=>el('span',{class:'export-status draft'},DRAFT);
/** Which draft it is, for two plans of the same days look alike, and whether its check can be relied on. */
export interface DraftOf{name?:string;check?:string}
export {checkWorth,PUBLICATION_CHECK} from './export_data.js';
const checkSaid=(d:DraftOf|null|undefined)=>d?.check?el('strong',{class:'export-check'},d.check):null;
/** The mark with its draft's name before it and the state of its check after it. */
export const draftLine=(d:DraftOf|null|undefined):HTMLElement=>!d?.name&&!d?.check?draftMark():el('span',{class:'export-draft'},
  d.name?el('span',{class:'export-draft-name'},words(d.name)):null,draftMark(),checkSaid(d));
/** What a sheet says of its rota: which draft and what its check is worth, or its status and a check that is not of today. */
export const standing=(draft:boolean,status:string,of?:DraftOf|null):HTMLElement|null=>{
  if(draft)return draftLine(of);const check=checkSaid(of),is=status?el('span',{class:'export-status'},status):null;
  return is&&check?el('span',{class:'export-draft'},is,check):is||check;};
/** The slim head of a later page or part, which may be hung up alone: what it is and when, as far as they are on, and at
 *  the right that it is a draft; `filtered`: what is left out. Nothing where there is nothing to say. */
export function runningHead(said:string[],draft:boolean,heading=false,of?:DraftOf|null,filtered=''):HTMLElement|null{
  const name=said.filter(Boolean).join(' · '),is=standing(draft,'',of);
  return name||is||filtered?el('header',{class:'export-run'},name?el(heading?'h2':'strong',{},words(name)):null,filtered?el('span',{class:'export-filters'},words(filteredLine(filtered))):null,is):null;
}
/** A sheet's masthead, on paper and in the file: what it is and when, large; whose it is, what is on it and whether it is
 *  published, beside it. */
export function masthead(h:Omit<WebHead,'printed'|'warning'>&{part?:string},paper=false):HTMLElement|null{
  const side=[h.department?el('span',{class:'xl-mast-place'},words(h.department)):null,h.facts?el('span',{},h.facts):null,h.draft&&!h.of&&h.status?el('span',{class:'export-status draft'},h.status):standing(h.draft&&!!h.of,h.status,h.of)].filter(Boolean) as HTMLElement[];
  const when=[h.period,h.part].filter(Boolean).join(' · ');
  if(!h.title&&!when&&!side.length&&!h.filters.length)return null;
  return el('header',{class:'export-head xl-mast'},
    el('div',{class:'xl-mast-main'},h.title?el(paper?'strong':'h1',{class:'export-title'},words(h.title)):null,when?el('span',{class:'xl-mast-when'},when):null),
    side.length?el('div',{class:'xl-mast-side'},...side):null,
    h.filters.length?el('p',{class:'export-filters'},words(filteredLine(h.filters.join(' · ')))):null);
}
/** The file's body and its preview: the title block, each part (a week or month of its own, when pages break so), its
 *  key, and who saved it when. */
export function webPage(head:WebHead,parts:{period:string;root:HTMLElement;legend:HTMLElement|null;draft?:boolean}[],o:{grey:boolean;text:'small'|'normal'|'large';sign:boolean}):HTMLElement{
  return el('main',{class:`export-sheet xl-web xl-text-${o.text}${o.grey?' export-doc grey':''}`},
    masthead(head),
    // The key leads its table, unless it is so long that the table would start off the screen: then it follows.
    ...parts.map((p,i)=>{const n=p.legend?.querySelectorAll('li').length||0,key=n?el('div',{class:'xl-web-key'},p.legend!):null;
      return el('section',{class:'xl-web-part'},parts.length>1?runningHead([i?head.title:'',p.period],!!p.draft,true,p.draft||!head.draft?head.of:null):null,...(n>LONG_KEY?[p.root,key]:[key,p.root]));}),
    o.sign?el('div',{class:'export-sign'},...['Checked by','Signature','Date'].map(t=>el('span',{},t))):null,
    head.printed||head.warning?el('footer',{class:'xl-web-foot'},head.warning?el('strong',{},head.warning):null,head.warning&&head.printed?' ':null,head.printed):null);
}
