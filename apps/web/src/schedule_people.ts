/** Everyone on a session, as every layout but the grid draws them: supervision teams kept together, the team lead and
 *  overtime marked, someone away struck through, and what is still open as a dashed place. */
import {el,icon,labelOf,plural,LEGEND_ORDER} from './dom.js';
import {personPill} from './person_pill.js';
import {describePerson} from './person_label.js';
import {teamGroups} from './planner_teams.js';
import {drawnPeople,uncountedNote} from './planner_week.js';
import {teamView,teamProblem} from './team_view.js';
import {carryIssues,openMarkerFrom} from './issue_marker.js';
import {dayIssues,dressSessions,issuesMark,markAdded,markGone,proposedOn,wishStar} from './schedule_dress.js';
import {factsOf,markYou,type DraftMarks,type LayoutBoard,type Marked} from './schedule_layout.js';
import type {Row} from './types.js';

export interface PeopleOptions{/** Inside a picture nobody can press (print, a read-only copy). */still?:boolean;/** A narrow bar: an open place is its number alone (its name still says it). */narrow?:boolean;teams?:boolean;/** False: only the people, no open place. */gaps?:boolean;limit?:number}
/** The skill a session's check says it lacks, by name. */
export function skillGap(b:LayoutBoard,s:Row):string{
  const f=factsOf(b).of(s),id=[...f.must,...f.could].find(x=>x.code==='CAPABILITY_GAP')?.detail?.capability_id;
  return id?labelOf((b.ctx.catalogues.capabilities||[]).find(c=>c.id===id)):'';}
/** Two drafts: a person only one of them has. */
export function draftMark(key:LayoutBoard['legend'],marks:DraftMarks,m:Marked,person:string,n:Element){
  const cls=m.joined?.has(person)?'wl-joined':m.people.has(person)?'wl-differs':'';if(!cls)return;
  n.classList.add(cls);key.mark(n,cls,el('span',{class:`pchip ${cls} lg-mark`,'aria-hidden':'true'},'Name'),cls==='wl-joined'?marks.there:marks.here,LEGEND_ORDER.layer);}
export function sessionPeople(b:LayoutBoard,s:Row,o:PeopleOptions={}):HTMLElement[]{
  const f=factsOf(b).of(s),key=b.legend,roster=s.participants as Row[],drawn=drawnPeople(s),m=b.marks?.by.get(String(s.id)),hue=b.tint(s),clashes=new Set(((s.double_booking_conflicts||[]) as Row[]).filter(c=>String(c.code)==='TIME_OVERLAP').map(c=>String(c.person_id)));
  const {adds,gone}=proposedOn(b,s),shows=b.shows||(()=>true);
  const pill=(p:Row)=>{
    const id=String(p.person_id),away=f.away.has(id),bad=clashes.has(id)||f.must.some(x=>x.person_id===id&&!away),full=b.fullName(id),label=b.name(id);
    const base=o.still?undefined:el('button',{type:'button','data-details':'person:'+id});
    base?.addEventListener('click',e=>{e.stopPropagation();b.open('person',id);});
    const star=wishStar(b,p),tags=[p.team_lead&&shows('lead')?key.tag('lead'):null,p.overtime&&shows('overtime')?key.tag('ot'):null,star?.mark||null];
    const n=personPill({label,full,person:id,hue,base,extra:tags});
    // In words too: a strike-through or a red edge is never the only sign.
    const said=[id===b.ctx.me.person_id?'you':'',p.team_lead?'team lead':'',p.overtime?'overtime':'',away?'away':'',clashes.has(id)?'in two places':bad?'breaks a rule':'',star?.words||'',gone.has(String(p.id))?'proposed removal':'',m?.joined?.has(id)?b.marks!.there.toLowerCase():m?.people.has(id)?b.marks!.here.toLowerCase():''].filter(Boolean);
    if(base)base.setAttribute('aria-label',[label===full?full:`${label}, ${full}`,...said].join(', '));
    if(away){n.classList.add('absent');key.mark(n,'absent',el('span',{class:'pchip absent lg-mark','aria-hidden':'true'},'Name'),'Away: leave or rotation',LEGEND_ORDER.mark);}
    else if(bad){n.classList.add('wl-breaks');key.mark(n,'breaks',el('span',{class:'pchip wl-breaks lg-mark','aria-hidden':'true'},'Name'),'Breaks a rule or in two places',LEGEND_ORDER.mark);}
    if(id===b.ctx.me.person_id)markYou(key,n);
    if(m)draftMark(key,b.marks!,m,id,n);
    if(gone.has(String(p.id)))markGone(key,n);
    if(b.hooks&&base){dressSessions(b,base,[s],{person:id,cell:false});const issues=issuesMark(b,[s],full,{inside:true,person:id});if(issues){base.append(issues);openMarkerFrom(base);}}
    else if(base)describePerson(base,id,full);  // two drafts side by side have no duty's card: the person's own
    return n;};
  const out:HTMLElement[]=[];
  if(o.teams===false||!shows('supervisor'))out.push(...drawn.shown.map(pill));
  else for(const team of teamGroups(drawn.shown,roster)){
    const problem=teamProblem(team,roster,id=>f.must.filter(x=>x.person_id===id).map(x=>({...x})));
    out.push(team.length>1||problem?teamView(team,{density:'row',layout:'box',nameOf:b.name,fullName:b.fullName,member:e=>pill(e.p),problem,key,hue,limit:o.limit,issues:hidden=>b.hooks?hidden.flatMap(e=>dayIssues(b,[s],String(e.p.person_id))):[],more:()=>b.open('session',String(s.id))}):pill(team[0].p));
  }
  // Search shows some of a session's people: the others are one number, never left out in silence.
  if(drawn.hidden.length){
    const n=el(o.still?'span':'button',{...(o.still?{}:{type:'button','aria-label':`${plural(drawn.hidden.length,'other person','other people')}, not shown by the search`}),class:'pchip others'},`+${drawn.hidden.length}`);
    if(!o.still)n.addEventListener('click',e=>{e.stopPropagation();b.open('session',String(s.id));});
    if(b.hooks)carryIssues(n,drawn.hidden.flatMap(id=>dayIssues(b,[s],id)),{title:b.duty(s).name,key});
    out.push(key.mark(n,'others',el('span',{class:'pchip others lg-mark','aria-hidden':'true'},'+2'),'Others on the session, not shown by the search',LEGEND_ORDER.mark));
  }
  for(const id of adds)out.push((n=>(markAdded(key,n),n))(personPill({label:'+ '+b.name(id),full:b.fullName(id),person:id,base:el('span',{'aria-label':'Proposed: '+b.fullName(id)})})));
  // A row or column of its own may name only one of them: the session's number beside that one name would be about them.
  if(s.uncounted_people&&new Set(drawn.shown.map(p=>String(p.person_id)).filter(id=>!f.away.has(id))).size>s.uncounted_people)out.push(uncountedNote(key,s.uncounted_people));
  if(o.gaps!==false&&shows('open')&&!s.context&&f.state!=='closed'){
    // Who takes a place is the planners' choice: a reader without the team's checks reads the number, with nothing to press.
    const reads=b.hooks?.checks===false;
    const gap=(words:string,label:string)=>{const n=el(o.still||reads?'span':'button',{...(o.still?{}:reads?{role:'img','aria-label':label.replace(/, choose who$| to choose$/,'')}:{type:'button','aria-label':label}),class:'wl-gap'+(f.state==='fix'?' must':''),...(o.still?{}:{'data-shift':String(s.id)})},icon('plus'),words);
      if(!o.still&&!reads)n.addEventListener('click',e=>{e.stopPropagation();if(b.fill)b.fill(s);else b.open('session',String(s.id));});
      return key.mark(n,'open',el('span',{class:'wl-gap must lg-mark','aria-hidden':'true'},icon('plus')),'Open place',LEGEND_ORDER.state);};
    // One gap is said once: a missing lead is one of the open places. A missing supervisor is said beside them, as Month and Board do.
    const lead=f.must.some(x=>x.code==='LEAD_GAP'||x.code==='LEAD_NOT_QUALIFIED'),open=Math.max(0,f.open-Number(lead)-adds.length+gone.size),skill=skillGap(b,s);
    if(open>0)out.push(gap(o.narrow?String(open):open===1&&skill?skill:`${open} open`,`${plural(open,'open place')}${skill?`, needs ${skill}`:''}, choose who`));
    else if(skill&&!lead)out.push(gap(skill,`${skill} to choose`));
    if(lead)out.push(gap('Team lead','Team lead to choose'));
    if(f.must.some(x=>x.code==='SUPERVISION_GAP'))out.push(gap('Supervisor','Supervisor to choose'));
  }
  return out;
}
