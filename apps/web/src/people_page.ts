/** People page, "Which rule applies?" lookup, and a person's side panel. Loaded on first visit via page_code.ts (peopleCode). */
import {get,pageReadSignal,sessionChanged,sessionKey} from './api.js';
import {collectionAction,commandConfirmation,editRoles,type BulkAction} from './bulk.js';
import {scopeAsConditions} from './conditions.js';
import {configurationImpact,coverConfirmation,notifyPublishedImpact,type Impacts} from './configuration_impact.js';
import {contactTypeLabel,legacyContactLabel,type ContactTypeLabelSource} from './contacts.js';
import {placedOn} from './dated_facts.js';
import {dateRange,dateValue,lastDayIncluded,lastIncludedDate,shortRange} from './date_picker.js';
import {CAPABILITY,alive,area,armed,badge,bidi,button,colourOf,dateUnits,departmentToday,el,empty,emptyLine,field,focusQuietly,formButton,formDialog,formatDate,holdsLists,iconButton,labelOf,menu,moreWords,note,opens,plural,rankColour,readFailed,ruleFacts,sectionHead,select,statusBadge,type Child,type MoreNoun,type Permission,type Tone} from './dom.js';
import {working} from './loading.js';
import {activeOn,peopleChoices} from './form_facts.js';
import type {Context} from './forms.js';
import type {Conditions,DirectoryPerson,DirectoryResponse,LiveScope,TimelineResponse,VisibleContact} from './generated.js';
import {availabilityForm,catalogueForm,policyForm,programmeEligibilityForm,relationshipForm} from './openers.js';
import {compactSearch} from './palette.js';
import {personCard,swapInPanel} from './person_card.js';
import {describePerson,fullNameOf,nameText,shortCode,trainingYearText} from './person_label.js';
import {personProfilePanels,personSections,personTabs,profileRow,profileSection,type ProfileParts} from './person_profile.js';
import {peopleTimeline,timelineAvailable} from './person_timeline.js';
import {addDays} from './planner_logic.js';
import {awayOf} from './rota_availability.js';
import {routeHash,writeAddress} from './routes.js';
import {copyNumbers,openRulesWords,partExceptionWords,ruleSentence as sentenceOf} from './rule_view.js';
import {openAuditDetail} from './settings_history.js';
import {dockLeave,dockPanel,rowMark,type PanelPosition} from './side_panel.js';
import {pillList} from './table_menu.js';
import {dataTable,holds,tableAsOf,tableStateId,type Column,type EditSpec} from './table_view.js';
import {tagRefs,tagsFor} from './tags.js';
import {TERMS} from './terms.js';
import type {Catalogues,Row} from './types.js';

export type PeopleHost={
  ctx:()=>Context;
  catalogues:()=>Catalogues;
  rows:(kind:string)=>Row[];
  find:(kind:string,id:string)=>Row|undefined;
  name:(kind:string,id:string)=>string;
  permits:(...caps:string[])=>boolean;
  may:(p:Permission)=>boolean;
  zone:()=>string;
  phoneLite:(page?:string)=>boolean;
  peopleDirectory:()=>boolean;
  canLookupRules:()=>boolean;
  catalogueEditable:(kind:string)=>boolean;
  rowEditable:(kind:string)=>(r:Row)=>boolean;
  view:()=>string;
  routeParts:()=>string[];
  routeQuery:()=>URLSearchParams;
  directoryRows:()=>Row[]|null;
  setDirectoryRows:(rows:Row[]|null)=>void;
  personPanel:()=>{id:string;redraw:()=>void}|null;
  setPersonPanel:(panel:{id:string;redraw:()=>void}|null)=>void;
  dial:(p:Row,field:'work_phone'|'work_extension')=>HTMLElement;
  sectionLabel:(p:Row)=>string;
  openTag:(tag:Row)=>void;
  inlineField:(kind:string,fieldName:string,edit:Omit<EditSpec<Row>,'save'|'value'>&{value?:(r:Row)=>unknown;write?:(value:unknown)=>unknown})=>EditSpec<Row>|undefined;
  peopleBulkActions:(ids:string[])=>BulkAction[];
  exceptionsTable:(changed?:()=>Promise<void>,personId?:string,linked?:string,policyId?:string)=>HTMLElement;
  auditFeed:(events:Row[],opts?:{group?:string;hidden?:string[];preserveGroupOrder?:boolean;details?:(events:Row[],summary:string,group?:string)=>void})=>DocumentFragment;
  loadDetailsRecords:()=>Promise<{personTeam:(id:string)=>Node}>;
  refresh:(live?:boolean,scopes?:Set<LiveScope>)=>Promise<void>;
  navigate:(path:string)=>void;
};

/** People = the department directory and, for those who manage them, ranks, eligibility and skills: one list whose
 * columns and actions follow the role. Staff read contacts from /api/directory (they have no catalogues). */
export async function peoplePage(target:HTMLElement,host:PeopleHost){
  const {ctx,rows,find,name,permits,may,phoneLite,peopleDirectory,canLookupRules,dial,sectionLabel,openTag,inlineField,peopleBulkActions,refresh}=host;
  const catalogues=host.catalogues();
  // The list's As of day ('' = today), as its shared View holds it: ranks, programmes, clinics and skills are read on
  // that day, as the server's resolver reads them for Select by condition and Show their… (what you see is what gets selected).
  // Every catalogue is already in memory, so People never blocks under a page skeleton while saved views load: dataTable
  // keeps its own toolbar in place (drawn disabled with "Loading saved views…") and updates dated facts in place when
  // the day changes. On a phone the list is the pinned Where is everyone, with its own state.
  const full=!peopleDirectory(),manager=permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR),cred=permits(CAPABILITY.CREDENTIALER);
  // People › Timeline (View settings › Layout): planners' lists, once the server has the person timeline. Only roles the
  // server lets read it (GET /api/timeline: staff and team readers) ask, so a credentialer's People never draws a 403.
  const timelineOn=full&&(may('schedule.read_team')||permits(CAPABILITY.STAFF))&&await timelineAvailable();
  const pinned=timelineOn&&phoneLite()?'Where is everyone':undefined,listState=tableStateId('people',pinned);
  let peopleDay=tableAsOf(listState);
  let people:Row[];
  if(full){people=rows('people');}
  else{const fetched=(await get<DirectoryResponse>('/api/directory')).people as (DirectoryPerson & Row)[];host.setDirectoryRows(fetched);people=fetched;}
  // One primary action: New person for whoever manages people, Authorise eligibility for a credentialer.
  // Ranks and skills for one person are row actions (several people: bulk); the programme roster acts on a whole programme, so it stays here.
  // On a phone People is the read-only Where is everyone: no desktop forms in its head.
  const desk=!phoneLite();
  target.append(sectionHead('People','',manager&&desk?formButton('New person',()=>newPerson(host),'primary'):null,
    cred&&!manager&&desk?formButton('Authorise eligibility',()=>relationshipForm(ctx(),'eligibility'),'primary'):null,cred&&desk?formButton('Authorise programme',()=>programmeEligibilityForm(ctx()),'secondary'):null));
  // Everything a row needs, worked out once per person per As of day: each record list is grouped by person in one pass.
  const byPerson=(kind:string)=>{const m=new Map<string,Row[]>();for(const r of rows(kind)){const l=m.get(r.person_id);if(l)l.push(r);else m.set(r.person_id,[r]);}return m;};
  const eligibleOf=byPerson('eligibilities'),grantsOf=byPerson('grants'),ranksOf=byPerson('memberships');
  const infoFor=(day:string)=>{
    const on=day||departmentToday(),current=(r:Row)=>!r.withdrawn&&activeOn(r,on),placed=day?placedOn(catalogues,day):null;
    return new Map(people.map(p=>{
      // Current rank and programmes are the server's (packages/domain/people.py: the department's local day, the same
      // dated facts as rules), so Home's "without a rank" count and this column agree.
      // Another day: the same rule over the dated records (dated_facts.ts), as on a duty's card.
      const then=placed?.(p),ranks:string[]=then?then.ranks:p.current_category_ids||[];
      // Department membership on that day (today included): the dated memberships every list role holds, never a
      // field added to the role-safe people projection. Today is departmentToday(), the server's day for the same
      // instant (tests/test_client_department_today.py).
      const member=(ranksOf.get(p.id)||[]).some(current);
      const programmes:string[]=then?then.programmes:p.current_programme_ids||[];
      const services=[...new Set((eligibleOf.get(p.id)||[]).filter(current).map(r=>String(r.service_id)))];
      const skills=(grantsOf.get(p.id)||[]).filter(current).map(r=>String(r.capability_id));
      // What blocks scheduling (warning) or is missing from the record (neutral): the "Details to review" filter.
      const gaps:[string,string,Tone|''][]=[];
      if(full&&p.active!==false&&!ranks.length)gaps.push(['No rank','No current rank or department membership','warn']);
      if(full&&p.active!==false&&!services.length)gaps.push(['No clinic eligibility','Required before assigning clinical duties','warn']);
      // A withheld number (employee_number_redacted) is not a missing one.
      if(full&&p.employee_number_redacted===false&&!p.staff_number)gaps.push(['No employee number','Employee number not provided','']);
      return [p.id,{ranks,services,skills,programmes,gaps,member}];
    }));
  };
  let info=infoFor(peopleDay);
  const activeDay=()=>peopleDay||departmentToday();
  let awayPeople:Set<string>|null=null,awayDay='',awayFailed:unknown=null;
  let awayLoading:(()=>Promise<void>)|null=null,awayReads=0,awayQueued=false;
  const supFor=(day:string)=>{
    if(!full)return (_p:Row)=>false;
    const on=day||departmentToday();
    const activeTypes=rows('assignment_types').filter(t=>activeOn(t,on));
    const supCaps=new Set(activeTypes.map(t=>t.definition?.supervision?.capability_id).filter(Boolean).map(String));
    const trees:Conditions[]=[];
    for(const t of activeTypes){
      const lead=t.definition?.lead;
      if(lead){const c=scopeAsConditions({capability_ids:lead.capability_ids,category_ids:lead.category_ids,conditions:lead.conditions});if(c)trees.push(c);}
    }
    for(const pol of rows('policies').filter(p=>p.status==='active'&&activeOn(p,on))){
      const r=pol.definition?.rule;if(!r)continue;
      if(r.kind==='team_lead_requirement'||r.kind==='supervision_limit'){
        const c=scopeAsConditions(pol.definition.scope);if(c)trees.push(c);
      }else if(r.kind==='catalogue'&&(r.id==='team_lead'||r.id==='supervision')){
        for(const line of (r.lines||[]) as Row[]){if(line.who)trees.push(line.who as Conditions);}
      }
    }
    const mentors=new Set(rows('mentorships').filter(m=>activeOn(m,on)).map(m=>String(m.mentor_id)));
    return (p:Row)=>{
      if(p.active===false)return false;
      const facts=of(p);
      if(facts.skills.some(id=>supCaps.has(id))||mentors.has(p.id))return true;
      if(!trees.length)return false;
      const have=(k:string):unknown[]=>k==='person_ids'?[p.id]:k==='category_ids'?facts.ranks:k==='capability_ids'?facts.skills:k==='programme_ids'?facts.programmes:k==='eligible_service_ids'?facts.services:k==='tags'?(p.tags||[]) as string[]:[];
      return trees.some(t=>holds(t,have));
    };
  };
  let isSup=supFor(peopleDay);
  const syncDay=()=>{const day=tableAsOf(listState);if(day===peopleDay)return false;peopleDay=day;info=infoFor(day);isSup=supFor(day);awayPeople=null;awayDay='';awayFailed=null;awayLoading=null;return true;};
  const of=(p:Row)=>{syncDay();return info.get(p.id)!;};
  const membershipLabel=(p:Row)=>of(p).member?'Current member':'No current membership';
  // Rows stay one line (pillList): the first chips, then "+N" with the whole list; Wrap this column shows them all.
  // Chips keep the list's own order (Configuration), the same on every row.
  const chipsOf=(kind:string,ids:string[],label:MoreNoun,cls='role-chip',shown?:number)=>{const at=new Map(rows(kind).map((r,i)=>[r.id,i]));
    const unique=[...new Set(ids)].sort((a,b)=>(at.get(a)??1e9)-(at.get(b)??1e9));
    // A rank in its own tint (C21; the chip names it); skills carry no colour, so they stay neutral; clinics keep their hue.
    return pillList(unique.map(id=>el('span',{class:`${cls} duty-${kind==='categories'?rankColour(id):kind==='capabilities'?'slate':colourOf(find(kind,id),id)}`,'data-ctip':name(kind,id),...(kind==='categories'?{'data-lg-self':''}:{})},el('span',{class:'chip-text'},bidi(name(kind,id))))),{label,shown});};
  /** Who works in most clinics reads as a bar and "7/9", and the missing ones are named in its tip; its press lists the
   *  clinics, and Wrap this column shows them, as "+N" does. Who works in a few reads their names. */
  const clinicsOf=(ids:string[])=>{
    const has=new Set(ids),open=rows('services').filter(s=>activeOn(s,activeDay())),missing=open.filter(s=>!has.has(s.id)),held=open.length-missing.length;
    if(held<4||held<missing.length)return chipsOf('services',ids,['clinic','clinics']);
    const cell=chipsOf('services',ids,['clinic','clinics'],undefined,0),more=cell.querySelector<HTMLElement>('.pill-more')!,count=`${held}/${open.length}`;
    const words=`${count} clinics`+(missing.length?`. Missing: ${missing.map(s=>name('services',s.id)).join(', ')}`:''),bar=el('span',{class:'clinic-bar','aria-hidden':'true'},el('span',{}));
    (bar.firstElementChild as HTMLElement).style.setProperty('width',held/open.length*100+'%');
    more.classList.add('clinic-share');more.replaceChildren(bar,count);more.setAttribute('aria-label',words);more.dataset.tip=words;return cell;};
  const none=()=>el('span',{class:'muted'},'—');
  // A person carries a tag by membership or (older records) by its name: either finds a picked tag.
  const tagIds=new Map(rows('tags').map(t=>[String(t.name).toLowerCase(),t.id as string]));
  const tagIdsOf=(p:Row)=>[...new Set([
    ...((p.tag_ids||[]) as string[]),
    ...tagsFor(ctx(),'people',p.id).map(t=>t.id as string),
    ...((p.tags||[]) as string[]).map(t=>tagIds.get(t.toLowerCase())||''),
  ].filter(Boolean))];
  const records:Column<Row>[]=!full?[]:[
    // Rank groups read in the department's rank order (Configuration › Ranks), not A–Z.
    // A person with two current ranks is grouped once, under the first in that order (groupFirst); Filter matches either.
    {key:'rank',label:'Current rank',ordered:rows('categories').map(r=>name('categories',r.id)),groupFirst:true,text:p=>of(p).ranks.map(id=>name('categories',id)).join(' '),terms:p=>of(p).ranks.map(id=>name('categories',id)),facet:p=>of(p).ranks.length?of(p).ranks.map(id=>name('categories',id)):['No current rank'],ids:p=>of(p).ranks,
      cell:p=>of(p).ranks.length?chipsOf('categories',of(p).ranks,['rank','ranks']):badge('No current rank','warn')},  // a scheduling gap (P-25)
    {key:'services',label:'Clinical eligibility',text:p=>of(p).services.map(id=>name('services',id)).join(' '),terms:p=>of(p).services.map(id=>name('services',id)),facet:p=>of(p).services.length?of(p).services.map(id=>name('services',id)):['No current eligibility'],ids:p=>of(p).services,sort:p=>of(p).services.length,
      cell:p=>of(p).services.length?clinicsOf(of(p).services):badge('No current eligibility','warn')},
    // Search reads skills, programmes and tags as related records (a picked one by id), each name on its own.
    {key:'skills',label:'Skills',text:p=>of(p).skills.map(id=>name('capabilities',id)).join(' '),search:'related',terms:p=>of(p).skills.map(id=>name('capabilities',id)),refs:{kind:'capabilities',ids:p=>of(p).skills},facet:p=>of(p).skills.map(id=>name('capabilities',id)),sort:p=>of(p).skills.length,
      cell:p=>of(p).skills.length?chipsOf('capabilities',of(p).skills,['skill','skills'],'tag-chip'):none()},
    {key:'programme',label:'Programme',text:p=>of(p).programmes.map(id=>name('programmes',id)).join(' '),search:'related',terms:p=>of(p).programmes.map(id=>name('programmes',id)),refs:{kind:'programmes',ids:p=>of(p).programmes},facet:p=>of(p).programmes.map(id=>name('programmes',id)),
      cell:p=>of(p).programmes.length?chipsOf('programmes',of(p).programmes,['programme','programmes'],'tag-chip'):none()},
    {key:'tags',label:'Tags',text:p=>(p.tags||[]).join(' '),search:'related',terms:p=>(p.tags||[]) as string[],ids:p=>tagIdsOf(p),refs:{kind:'tags',ids:p=>tagIdsOf(p)},facet:p=>(p.tags||[]) as string[],
      cell:p=>{const names=(p.tags||[]) as string[],named=new Set(names.map(n=>n.toLowerCase())),linked=tagsFor(ctx(),'people',p.id);
        // A confirmed inline edit can precede refreshed membership metadata; show its names without stale counts.
        return linked.length&&linked.length===named.size&&linked.every(t=>typeof t.name==='string'&&named.has(t.name.toLowerCase()))?tagRefs(ctx(),'people',p.id,openTag):names.length?pillList(names.map(t=>el('span',{class:'tag-chip','data-ctip':t},el('span',{class:'chip-text'},t))),{label:['tag','tags']}):none();},
      // The reply carries the person, not the tag lists it moved (members, a new tag): read them, as its pulse no longer does.
      edit:inlineField('people','tags',{kind:'multi',creatable:true,value:p=>p.tags||[],options:()=>[...new Set(rows('people').flatMap(x=>(x.tags||[]) as string[]))].sort().map(t=>({value:t,label:t})),
        afterSave:()=>refresh(true,new Set<LiveScope>(['catalogue','people']))})},
    {key:'code',label:'Short code',field:'short_code',text:p=>shortCode(p),cell:p=>el('span',{class:'mono'},p.short_code||el('span',{class:'muted'},'Automatic')),
      edit:inlineField('people','short_code',{kind:'text',maxLength:6})},
  ];
  // Build optional columns and search terms only from contacts already disclosed to this reader.
  const allContacts:VisibleContact[]=[];
  const contactTypes=new Map<string,VisibleContact>();
  const contactValues=new Map(people.map(p=>{
    const values=new Map<string,string>();
    for(const c of (p.contacts||[]) as VisibleContact[]){
      allContacts.push(c);
      if(c.legacy_field==='work_phone'||c.legacy_field==='work_extension')continue;
      contactTypes.set(c.contact_type_id,c);
      values.set(c.contact_type_id,c.value);
    }
    return [p.id,values] as const;
  }));
  const configuredContactTypes=rows('contact_types') as ContactTypeLabelSource[];
  const extraContactNames=new Set([...contactTypes.values()].map(c=>contactTypeLabel(c).toLowerCase()));
  const rawPhoneLabel=legacyContactLabel('work_phone',allContacts,configuredContactTypes);
  const phoneLabel=extraContactNames.has(rawPhoneLabel.toLowerCase())?'Work phone':rawPhoneLabel;
  const rawExtLabel=legacyContactLabel('work_extension',allContacts,configuredContactTypes);
  const extLabel=extraContactNames.has(rawExtLabel.toLowerCase())?'Work extension':rawExtLabel;
  const extraContacts:Column<Row>[]=[...contactTypes.values()]
    .sort((a,b)=>a.sort_order-b.sort_order||a.name.localeCompare(b.name)||a.contact_type_id.localeCompare(b.contact_type_id))
    .map(c=>{
      const text=(p:Row)=>contactValues.get(p.id)?.get(c.contact_type_id)||'';
      return {key:'contact_'+c.contact_type_id,label:contactTypeLabel(c),text,cell:p=>text(p)||none()};
    });
  const contact:Column<Row>[]=[
    // The title shown: the recorded one, else the current rank (display_title; the directory sends it as title).
    // The recorded title only: the rank is its own column (P-02).
    {key:'title',label:'Title',text:p=>String(p.title??''),facet:p=>String(p.title??''),cell:p=>p.title||none()},
    {key:'section',label:'Section',field:'directory_section',text:sectionLabel,facet:sectionLabel,cell:p=>sectionLabel(p)||none()},
    {key:'phone',label:phoneLabel,field:'work_phone',text:p=>String(p.work_phone||''),cell:p=>dial(p,'work_phone')},
    {key:'ext',label:extLabel,field:'work_extension',text:p=>String(p.work_extension||''),cell:p=>dial(p,'work_extension')},
    ...extraContacts,
  ];
  // Columns follow the role: contacts for everyone; ranks, eligibility and skills for planners; what a credentialer authorises.
  const hidden=!full?[]:manager?['title','section','programme','code','status','review']:cred?['title','section','rank','programme','tags','code','status','review']:['title','section','skills','programme','code','status'];  // tags show: their chips open the tag read-only
  // areasChanged waits a microtask: a rebuilt page draws the last answer while `table` below is still being built.
  const timeline=timelineOn?peopleTimeline<Row>({open:p=>personDetails(host,p),areasChanged:()=>queueMicrotask(()=>{if(table.uses('works_in_area'))table.refresh();table.fieldsChanged();}),leaveTypes:()=>rows('leave_types').map(r=>[String(r.id),String(r.name)] as [string,string])}):undefined;
  // Built-in People presets: each is gated strictly to roles permitted to read its underlying data.
  const canSeeAway=full&&!!timeline&&may('schedule.read_team');
  const canSeeAccountInvite=full&&permits(CAPABILITY.ADMIN);
  // A shared GET may outlive this day. Leave room for one replacement, coalescing further choices until a read ends.
  const startAway=()=>{
    if(!awayQueued||awayReads>=2)return;
    awayQueued=false;void awayLoading?.();
  };
  const loadAway=()=>{
    syncDay();
    const on=activeDay();
    if(!canSeeAway||(awayDay===on&&(awayPeople||awayLoading)))return;
    awayDay=on;awayPeople=null;awayFailed=null;
    const session=sessionKey(),page=pageReadSignal();
    // Returning to the same date can join its first GET. Only the latest load owns pagination and the busy state.
    const current=()=>{
      if(awayLoading!==read||page.aborted||session!==sessionKey()||!alive(table.root))return false;
      if(table.presetOn()?.onApply!==loadAway){awayLoading=null;awayDay='';return false;}
      if(!syncDay()&&on===activeDay())return true;
      awayLoading=null;table.refresh();return false;
    };
    const read=async()=>{
      if(!current())return;
      awayReads++;
      try{
        const path=`/api/timeline?start=${on}&end=${addDays(on,1)}&layers=&bucket=day&limit=200`,ids=new Set<string>();
        let url=path;
        for(;;){
          const result=await get<TimelineResponse>(url);
          if(!current())return;
          for(const p of result.people)if(p.segments?.some(g=>awayOf(g)))ids.add(p.id);
          if(!result.has_more)break;
          url=`${path}&offset=${result.offset+result.people.length}`;
        }
        awayPeople=ids;
      }catch(e){if(!current())return;awayFailed=e;}
      finally{awayReads--;startAway();}
      awayLoading=null;table.refresh();
    };
    awayLoading=read;
    if(awayQueued)return;
    awayQueued=true;
    // Let dataTable finish building its root. Group replacements made before the next paint.
    if(awayReads)requestAnimationFrame(startAway);else queueMicrotask(startAway);
  };
  let linkedPeople:Set<string>|null=null,accessLoading=false,accessFailed:unknown=null;
  const loadAccountLinks=()=>{
    if(!canSeeAccountInvite||linkedPeople||accessLoading)return;
    accessLoading=true;accessFailed=null;
    void get<{identities:Row[]}>('/api/access').then(r=>{
      linkedPeople=new Set((r.identities||[]).map(i=>i.person_id).filter(Boolean).map(String));
      accessLoading=false;if(alive(table.root))table.refresh();
    },e=>{accessFailed=e;accessLoading=false;if(alive(table.root))table.refresh();});
  };
  const isSupervisorOrLead=(p:Row)=>{syncDay();return isSup(p);};
  const peoplePresets=[
    ...(timeline?[{label:'Where is everyone',definition:{layout:'timeline' as const,group:'rank',filters:{status:['Active']},
      timeline:{one_line:true,zoom:'year' as const,bar_label:'short' as const,hidden:['short'],density:'comfortable' as const}}}]:[]),
    ...(full?[{label:'Active staff by rank',definition:{layout:'table' as const,group:'rank',filters:{status:['Active']}}}]:[]),
    ...(canSeeAway?[{label:'Currently away',definition:{layout:'table' as const,filters:{status:['Active']}},onApply:loadAway,loading:()=>!!awayLoading,failed:()=>awayFailed?readFailed('who is away',awayFailed,()=>{loadAway();table.refresh();}):null,where:(p:Row)=>{syncDay();if(awayDay!==activeDay())loadAway();return p.active!==false&&!!awayPeople?.has(p.id);}}]:[]),
    ...(full?[{label:'Supervisors and team leads',definition:{layout:'table' as const,filters:{status:['Active']}},where:isSupervisorOrLead}]:[]),
    ...(canSeeAccountInvite?[{label:'Needs account invite',definition:{layout:'table' as const,filters:{status:['Active']}},onApply:loadAccountLinks,loading:()=>accessLoading,failed:()=>accessFailed?readFailed('who has an account',accessFailed,()=>{loadAccountLinks();table.refresh();}):null,where:(p:Row)=>p.active!==false&&(linkedPeople?!linkedPeople.has(p.id):false)}]:[]),
  ];
  // SW3-D-25: rows are named by the person's name; the name column's text also holds every alias (for search).
  const table=dataTable<Row>({id:'people',noun:['person','people'],rows:people,rowId:p=>p.id,rowLabel:p=>String(p.display_name||''),...(full?{collection:'people',afterChange:()=>refresh(),asOf:()=>{if(syncDay())queueMicrotask(()=>{if(alive(table.root))table.fieldsChanged();});return false;}}:{}),
    ...(timeline?{timeline,pinned}:{}),...(peoplePresets.length?{presets:peoplePresets}:{}),
    searchLabel:'Search people',searchKey:compactSearch,searchPlaceholder:full?'Name, code, rank or tag':'Name, title, phone or extension',
    empty:manager?['No people yet','Add people, then give them a rank and clinical eligibility so they can be scheduled.']:['No people yet','Contacts appear here once people are added.'],
    columns:[
      {key:'name',label:'Person',text:p=>[p.display_name,...(p.aliases||[]),full?shortCode(p):'',...(p.tags||[])].join(' '),terms:p=>[p.display_name,...(p.aliases||[]),full?shortCode(p):''],sort:p=>String(p.display_name),
        cell:p=>el('div',{class:'person-cell'},el('div',{},full?el('span',{class:`code-chip duty-${colourOf(p)}`,'aria-label':'Short code '+shortCode(p)},shortCode(p)):null,el('strong',{},nameText(p.id,String(p.display_name)))),p.active===false?el('div',{class:'tag-row'},statusBadge('inactive','Inactive')):null)},
      ...records,
      // Works in: the areas worked over the line's window (the main one first); Group puts a person under the main one.
      ...(timeline?[{key:'works_in_area',label:'Works in',groupFirst:true,text:(p:Row)=>timeline.worksIn(p.id).join(' '),terms:(p:Row)=>timeline.worksIn(p.id),facet:(p:Row)=>timeline.worksIn(p.id),
        cell:(p:Row)=>{const a=timeline.worksIn(p.id);return a.length?pillList(a.map(x=>el('span',{class:'tag-chip','data-ctip':x},el('span',{class:'chip-text'},x))),{label:['area','areas']}):none();}}]:[]),
      ...contact,
      ...(full?[{key:'membership',label:'Department membership',hidden:true,text:membershipLabel,facet:membershipLabel,cell:membershipLabel}]:[]),
      ...(!full?[]:[{key:'status',label:'Status',field:'active',options:['Active','Inactive'],text:(p:Row)=>p.active===false?'Inactive':'Active',facet:(p:Row)=>p.active===false?'Inactive':'Active',
        cell:(p:Row)=>p.active===false?statusBadge('inactive','Inactive'):statusBadge('active','Active'),  // the one status palette (P-21)
        edit:inlineField('people','active',{kind:'toggle',value:p=>(p.configured_active??p.active)!==false})}]),
      // Details to review is for the people who can fix them (editors; credentialers for clinic eligibility).
      ...(manager||cred?[{key:'review',label:'Details to review',options:['Needs attention','Complete'],facet:(p:Row)=>of(p).gaps.length?'Needs attention':'Complete',sort:(p:Row)=>of(p).gaps.length,
        cell:(p:Row)=>of(p).gaps.length?pillList(of(p).gaps.map(([text,tip,tone])=>{const b=badge(text,tone);b.setAttribute('data-tip',tip);return b;}),{label:['detail to review','details to review']}):el('span',{class:'muted'},'Complete')}]:[]),
      {key:'order',label:'Directory order',hidden:true,cell:()=>null,sort:p=>Number(p.directory_order??1000)},
    ],
    // Active people by default (leavers stay one filter away); the directory keeps its own order.
    defaults:{hidden:[...hidden,...extraContacts.map(c=>c.key),...(timeline?['works_in_area']:[])],...(full?{filters:{status:['Active']}}:{sort:['order','asc']})},
    bulk:permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR,CAPABILITY.CREDENTIALER)?ids=>peopleBulkActions(ids):undefined,
    // The row opens the person's side panel; one visible button per row.
    onOpen:(p,position)=>personDetails(host,p,position),
    // One person editor: the side panel reviewed; its sections open the forms.
    // The keyboard's way to the row's person: focus shows their card, as the name does under the pointer.
    rowButtons:p=>manager?[describePerson(button('Open',()=>personDetails(host,p),'secondary small',{'aria-label':'Open '+p.display_name}),p.id,fullNameOf(p),true)]:[],
    // QA-043b: the row (and its Open button) opens the panel, so the ⋯ menu offers where to go in it (the panel's own
    // sections for this reader, personSections) and what this reader may do, by the contract's permissions.
    rowActions:p=>{if(!full)return [];
      const open=personSections(ctx(),p,holdsLists(catalogues)&&canLookupRules()).map(([key,label,icon])=>({label,icon,run:():void=>personDetails(host,p,table.position(p.id),key)}));
      const acts=[...(may('availability.record')?[{label:'Record leave',icon:'leave' as const,form:true,run:()=>availabilityForm(ctx(),false,{person_id:p.id})}]:[]),
        ...(may('membership.create')?[{label:'Add rank',icon:'people' as const,form:true,run:()=>relationshipForm(ctx(),'membership',p)}]:[]),
        ...(may('eligibility.create')?[{label:'Authorise eligibility',icon:'shield' as const,form:true,run:()=>relationshipForm(ctx(),'eligibility',p)}]:[]),
        ...(may('grant.create')?[{label:'Grant skill',icon:'check' as const,form:true,run:()=>relationshipForm(ctx(),'grant',p)}]:[]),
        ...(may('rule.propose')?[{label:'Add a rule for this person',icon:'rules' as const,form:true,run:()=>policyForm(ctx(),'',{person_id:p.id,title:p.display_name+' · '})}]:[])];
      return [...(open.length?[{group:'Open',items:open}]:[]),...(open.length&&acts.length?['separator' as const]:[]),...acts];},
    });
  target.append(el('section',{class:'panel'},table.root));
  // Resolve links only within this account's projection. A stale link must not open a different matching name.
  const query=host.routeQuery();
  const open=query.get('open'),person=open?people.find(p=>p.id===open):undefined;
  // DL-027: a shared link to someone this reader is not shown lands on the list with a note true either way, never
  // a blank or another person. (A link to someone since removed reads the same: the projection cannot tell them apart.)
  if(open&&!person)target.prepend(note(TERMS.personUnavailable,'info'));
  const panelNow=host.personPanel();
  if(person&&panelNow?.id!==person.id)personDetails(host,person,table.position(person.id),query.get('tab')||'overview');  // "N of M" with ↑ ↓ (P-09)
  else if(!open&&panelNow&&document.querySelector('.dock-panel.person-panel'))dockLeave();  // Back from #people?open=: the card closes (asking first if it holds changes)
  else panelNow?.redraw();
}

const exceptionDays=(r:Row)=>shortRange(r.exception.starts_on,lastIncludedDate(r.exception.ends_on));

/** Which rules apply to one person on a day (Rules › Which rule applies?, and the person's side panel). */
export function whichRuleLookup(host:PeopleHost,personId='',pickPerson=true):HTMLElement{
  const {ctx,name,navigate}=host;
  const ruleSentence=(rule:Row,definition?:Row,short=false)=>sentenceOf(rule,definition,name,short);
  const who=select('Person',peopleChoices(ctx()),personId),day=field('Day','date',departmentToday(),{required:true});
  const out=el('div',{'aria-live':'polite'});
  let request=0;
  const run=async()=>{
    const current=++request;
    const on=dateValue(day.input);
    if(!who.input.value||!on){out.replaceChildren();return;}
    out.replaceChildren(working('Finding applicable rules…'));
    try{
      const result=await get<{rules:Row[];incomplete?:Row[]}>(`/api/policies/applies?person_id=${encodeURIComponent(who.input.value)}&day=${on}&partial=true`);
      if(current!==request||!out.isConnected)return;
      // Rules that ask the same thing for the same reason read as one row with a count (a department can have hundreds).
      const same=new Map<string,{names:string[];r:Row}>();
      for(const r of result.rules){const k=String(JSON.stringify([r.applies,ruleSentence(r.rule,r),r.why,r.exception?.id]));const g=same.get(k);if(g)g.names.push(String(r.name));else same.set(k,{names:[String(r.name)],r});}
      const applying=result.rules.filter(r=>r.applies).length,excepted=result.rules.filter(r=>r.exception?.whole).length,open=openRulesWords((result.incomplete||[]).map(r=>String(r.name)));
      // Never a line silently missing: rules with too many kinds of session to try are named above what was found.
      const partial=open?el('p',{class:'notice warning',role:'note'},open):'';
      // One row per rule (P-06): its name and sentence, the numbers, a badge only when a more specific line replaces it.
      out.replaceChildren(partial,...(result.rules.length?[el('p',{class:'muted'},`${plural(applying,'rule applies','rules apply')}${result.rules.length>applying?` · ${result.rules.length-applying} replaced`:''}${excepted?` · ${excepted} with an approved exception`:''}.`),
        el('ul',{class:'ph-rows which-rule-rows'},...[...same.values()].map(({names,r})=>profileRow(el('span',{},el('strong',{},names[0]+(names.length>1?' '+moreWords(names.length-1):'')),' · ',ruleSentence(r.rule,r)),
          // An exception of the whole period the rule counts lifts it: no number stands beside it as theirs. A shorter one does not.
          String(r.why||'')+(r.exception&&!r.exception.whole?`. ${partExceptionWords(exceptionDays(r))}`:''),
          r.exception?.whole?exceptionDays(r):copyNumbers(r.rule,String(r.severity)),
          r.exception?badge(r.exception.whole?'Approved exception':'Exception for part','info'):r.applies?'':badge('Replaced','neutral'))))]:partial?[]:[empty('No rules apply','No active department rule matches this person on this day.',null,'rules')]),
        // The session decides the rest (its clinic, duty type, hours): the Schedule shows that day's sessions, and each one's Why.
        el('p',{},button('See on the Schedule',()=>{const id=who.input.value,on=dateValue(day.input);(out.closest('dialog') as HTMLDialogElement|null)?.close();
          navigate(`schedule/week/${on}?person=${encodeURIComponent(id)}`);},'',{class:'link-button'})));
    }catch(error){if(current===request&&out.isConnected&&!sessionChanged(error)){out.replaceChildren(readFailed('the rules',error,run));}}
  };
  who.input.addEventListener('change',()=>void run());day.input.addEventListener('change',()=>void run());
  // A lookup: choosing a person or a day is not an unsaved change (the dialog closes without asking).
  who.wrap.dataset.lookup='';day.wrap.dataset.lookup='';
  void run();
  return el('div',{class:'which-rule'},el('div',{class:'form-grid'},pickPerson?who.wrap:null,day.wrap),out);
}

/** New person, then their panel opens on them: rank, clinics and skills are added there with their own dates and
 *  approvals (nothing is granted here, and a rank is needed only where a duty or rule asks for one). */
export function newPerson(host:PeopleHost){
  const before=new Set(host.rows('people').map(p=>p.id));
  catalogueForm(host.ctx(),'people',undefined,undefined,{note:'',run:()=>{const made=host.rows('people').find(p=>!before.has(p.id));if(made)personDetails(host,made);}});
}

/** A person's side panel (People row, a person link anywhere): one hub with the tabs this role may read — Overview
 *  (contact, rank, clinics, skills, programmes; admins also roles), Schedule, Workload & fairness, Leave & requests, Rules,
 *  History and Access (person_profile.ts decides which). Forms
 *  opened from it stack on top; their save redraws the panel in place (same tab). Escape closes it and focus returns. */
export function personDetails(host:PeopleHost,person:Row,position?:PanelPosition,tab='overview'){
  const {ctx,rows,permits,may,zone,peopleDirectory,canLookupRules,catalogueEditable,rowEditable,sectionLabel,exceptionsTable,auditFeed,loadDetailsRecords,refresh}=host;
  const today=departmentToday();
  const stateOf=(r:Row)=>r.revoked?'Revoked':r.ends_on&&r.ends_on<=today?'Ended':r.starts_on>today?'Upcoming':'Current';
  const tone:Record<string,Tone|''>={Upcoming:'info',Ended:'',Revoked:'neutral'};
  const order=['Current','Upcoming','Ended','Revoked'];
  const span=(r:Row)=>dateUnits([formatDate(r.starts_on),'– '+(r.ends_on?formatDate(lastIncludedDate(r.ends_on)):'no end')]);
  /** One kind of dated record (rank, clinic, skill, programme): current first, then upcoming, then the history. */
  const records=(p:Row,source:Catalogues,title:string,kind:string,key:string,target:string,can:boolean,add:HTMLElement|null)=>{
    const named=(id:string)=>labelOf(source[target]?.find(r=>r.id===id));
    const entries=(source[kind]||[]).filter(r=>r.person_id===p.id).sort((a,b)=>order.indexOf(stateOf(a))-order.indexOf(stateOf(b))||String(b.starts_on).localeCompare(String(a.starts_on)));
    if(!entries.length&&!add)return null;
    const impactNotice=(message:string,result?:Impacts)=>notifyPublishedImpact(message,result,kind==='grants'?'grant':'eligibility',zone());
    const verb=kind==='grants'?'Revoke':'End',live=(r:Row)=>['Current','Upcoming'].includes(stateOf(r));
    const end=(r:Row)=>can&&kind!=='programme_memberships'&&live(r)?formButton(verb,()=>formDialog(`${verb} ${named(r[key])}`,kind==='grants'?'The skill is revoked immediately.':'',form=>{
      const day=field('Last day','date',r.starts_on>today?String(r.starts_on):today,{required:true,min:r.starts_on}),reason=area('Reason','');
      reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;form.append(day.wrap,reason.wrap);
      let result:Impacts|undefined;
      const save=configurationImpact(form,()=>({kind:kind==='memberships'?'membership.end':kind==='eligibilities'?'eligibility.end':'grant.revoke',
        payload:{ends_on:dateValue(day.input)?addDays(dateValue(day.input),1):null,reason:reason.input.value.trim()},target_id:r.id,expected_revision:r.revision}),
        {cover:true,onSaved:reply=>{result=reply;}});
      // Said before the refresh is awaited: a slow read must not let the shared fallback claim this save's Undo (dom.ts notify).
      return async()=>{await save();
        impactNotice(`${named(r[key])} ${kind==='grants'?'revoked':'ends '+formatDate(dateValue(day.input))}.`,result);await refresh();};},verb),
      'ghost small',{'aria-label':`${verb} ${named(r[key])}`}):'';
    // DL-071: Extend is folded into Change dates (a later or empty last day), one path for a clinic's dates.
    // SW3-D-06: a rank, clinic or programme that has not started yet (added by mistake) is withdrawn, keeping its history (maintenance).
    const withdrawAction=collectionAction(kind,'withdraw');
    const editProgramme=kind==='programme_memberships'&&can?rowEditable(kind):null;
    const withdrawable=(r:Row)=>can&&!!withdrawAction&&stateOf(r)==='Upcoming'&&(!editProgramme||editProgramme(r));
    const withdraw=(r:Row)=>{const action=withdrawAction!,confirm=commandConfirmation(action);
      return coverConfirmation(`Withdraw ${named(r[key])}?`,
        kind==='memberships'?'The rank will no longer apply. Published duties stay in place.':"It won't apply. Published rotas keep it.",
        action.label||'Withdraw',
        reason=>({kind:action.kind,payload:{reason},target_id:r.id,expected_revision:r.revision}),
        async result=>{impactNotice(`${named(r[key])} withdrawn.`,result);await refresh();},confirm);};
    // A skill can be limited to one clinic; the clinic is part of what it says.
    const scope=(r:Row)=>kind==='programme_memberships'?trainingYearText(r)
      :kind==='grants'?(r.service_id?labelOf(source.services?.find(s=>s.id===r.service_id)):'All clinics'):'';
    // Change dates (M1): the start and last day, by the same command and roles the Bulk editor uses (its update_dates).
    const datesCommand=['memberships','eligibilities','grants'].includes(kind)?`${kind==='memberships'?'membership':kind==='eligibilities'?'eligibility':'grant'}.update_dates`:'';
    const changeable=(r:Row)=>!!datesCommand&&permits(...(editRoles(kind)||[]))&&!r.revoked;
    const dates=(r:Row)=>formDialog(`Change dates · ${named(r[key])}`,'',form=>{
      const first=field('First day','date',String(r.starts_on),{required:true}),last=field('Last day (included, optional)','date',String(r.ends_on||''));
      lastDayIncluded(last.input);  // dateValue() stays the stored end
      const reason=area('Reason','');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;reason.wrap.classList.add('span-2');
      form.append(dateRange('Dates',first,last),reason.wrap);
      let result:Impacts|undefined;
      const change=()=>({kind:datesCommand,target_id:r.id,expected_revision:r.revision,payload:{
        ...(dateValue(first.input)!==r.starts_on?{starts_on:dateValue(first.input)}:{}),
        ...((dateValue(last.input)||null)!==(r.ends_on||null)?{ends_on:dateValue(last.input)||null}:{}),reason:reason.input.value.trim()}});
      const save=configurationImpact(form,change,
        {cover:true,onSaved:reply=>{result=reply;}});
      // Shortening asks again unless the current clinic preview found no published cover loss.
      let clearPreview='';
      form.addEventListener('impact-calculated',event=>{
        const {noPublishedCoverLoss}=(event as CustomEvent<{noPublishedCoverLoss:boolean}>).detail;
        clearPreview=noPublishedCoverLoss?JSON.stringify(change()):'';
      });
      const shortens=()=>dateValue(first.input)>String(r.starts_on)||!!dateValue(last.input)&&(!r.ends_on||dateValue(last.input)<String(r.ends_on));
      queueMicrotask(()=>{const s=form.closest('dialog')?.querySelector<HTMLButtonElement>('button[type=submit]');
        if(s)armed(s,'Confirm?',()=>shortens()&&(kind!=='eligibilities'||clearPreview!==JSON.stringify(change())));});
      return async()=>{if(Object.keys(change().payload).length===1)throw new Error('Nothing changed.');
        await save();
        impactNotice(`${named(r[key])} dates changed.`,result);await refresh();};},'Save');
    // DL-071: one visible action per row (End / Revoke); Change dates and Withdraw wait in the row's ⋯ menu.
    const more=(r:Row)=>{const what=named(r[key]),items=[...(changeable(r)?[{label:'Change dates',icon:'edit' as const,run:()=>dates(r)}]:[]),
      ...(editProgramme?.(r)?[{label:'Edit programme membership',icon:'edit' as const,run:()=>catalogueForm(ctx(),kind,r)}]:[]),
      ...(withdrawable(r)?[{label:'Withdraw',icon:'close' as const,run:()=>withdraw(r)}]:[])];
      if(!items.length)return '';
      const b:HTMLButtonElement=opens(iconButton('More for '+what,'dots',()=>menu(b,'More for '+what,items),{class:'bare','data-tip':'More'}),'menu');return b;};
    const row=(r:Row)=>profileRow(named(r[key]),scope(r),span(r),stateOf(r)==='Current'?'':badge(stateOf(r),tone[stateOf(r)]),end(r),more(r));
    // SW3-D-14: ended and revoked records wait behind "Show ended (N)": what holds now comes first, never under 20 ended.
    const now=entries.filter(live),past=entries.filter(r=>!live(r));
    const pastList=el('ul',{class:'ph-rows ph-past'},...past.map(row));pastList.hidden=true;
    const toggle:HTMLButtonElement|null=past.length?button(`Show ended (${past.length})`,()=>{pastList.hidden=!pastList.hidden;
      toggle!.textContent=pastList.hidden?`Show ended (${past.length})`:'Hide ended';toggle!.setAttribute('aria-expanded',String(!pastList.hidden));},'link-button',{'aria-expanded':'false'}):null;
    return profileSection(title,add,...(now.length?[el('ul',{class:'ph-rows'},...now.map(row))]:[emptyLine(past.length?'None now':'None')]),...(toggle?[toggle,pastList]:[]));
  };
  const sub=(p:Row)=>[p.title,sectionLabel(p)].filter(Boolean).join(' · ');
  let held:HTMLElement|null=null;  // the open card, moved into the redrawn panel: it follows its own answer (person_card.ts)
  const parts=(p:Row):ProfileParts=>({
    contact:()=>{
      // The card (person_card.ts): everything the server permits this reader, tags included.
      const card=held||personCard(ctx(),p,{tab:k=>panelTab?.(k),
        leave:may('availability.record')?()=>availabilityForm(ctx(),false,{person_id:p.id}):undefined});
      if(peopleDirectory())return card;
      const facts:[string,Child][]=[];
      for(const [label,value,shown] of [['Employee number',p.staff_number,p.staff_number],['Short code',true,shortCode(p)]] as [string,unknown,Child][])
        if(value)facts.push([label,shown]);
      // Details (P-01): the person's one Edit sits with what it edits (code, tags, directory).
      return el('div',{class:'ph'},card,profileSection('Details',permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR)?formButton('Edit',()=>catalogueForm(ctx(),'people',p),'ghost small',{'aria-label':'Edit '+fullNameOf(p)}):null,ruleFacts(facts)));
    },
    records:(source,readOnly)=>{
      const can=(...roles:string[])=>!readOnly&&permits(...roles),add=(label:string,run:()=>void,ok:boolean,name=label)=>ok?formButton(label,run,'ghost small',{'aria-label':name}):null;
      const clinical=[records(p,source,'Clinics','eligibilities','service_id','services',can(CAPABILITY.CREDENTIALER),add('Authorise',()=>relationshipForm(ctx(),'eligibility',p),can(CAPABILITY.CREDENTIALER),'Authorise eligibility')),
        records(p,source,'Skills','grants','capability_id','capabilities',can(CAPABILITY.CREDENTIALER),add('Grant',()=>relationshipForm(ctx(),'grant',p),can(CAPABILITY.CREDENTIALER),'Grant skill'))];
      const rank=[records(p,source,'Rank','memberships','category_id','categories',can(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR),add('Add rank',()=>relationshipForm(ctx(),'membership',p),can(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR))),
        records(p,source,'Programmes','programme_memberships','programme_id','programmes',!readOnly&&catalogueEditable('programme_memberships'),null)];
      // A credentialer's own work comes first for them.
      // Sign-ins and roles are on the Access tab.
      return (permits(CAPABILITY.CREDENTIALER)&&!permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR)?[...clinical,...rank]:[...rank,...clinical]).filter(Boolean) as Node[];
    },
    rules:!peopleDirectory()&&canLookupRules()?()=>{
      const own=rows('exceptions').some(r=>r.person_id===p.id);
      return el('div',{class:'ph'},whichRuleLookup(host,p.id,false),own?profileSection('Exceptions','',exceptionsTable(refresh,p.id)):'');
    }:undefined,
    team:async(t,current)=>{
      const records=await loadDetailsRecords();
      if(current())t.append(records.personTeam(p.id));
    },
    feed:events=>auditFeed(events,{details:openAuditDetail}),
  });
  let shown=tab,panelTab:((key:string)=>void)|null=null;
  const body=(p:Row)=>{const list=personProfilePanels(ctx(),p,parts(p));if(!list.some(x=>x[0]===shown))shown=list[0][0];
    // Only Overview (a colleague's contact details): no tab strip.
    return list.length>1?personTabs('About '+fullNameOf(p),list,shown,k=>{shown=k;
      // A link may open a tab (?tab=facts&fact=…); choosing another tab drops that link from the address.
      const query=host.routeQuery();
      if(host.view()==='people'&&query.has('tab')&&query.get('tab')!==k){query.delete('tab');query.delete('fact');writeAddress(routeHash(host.view(),host.routeParts(),query));}}):list[0][2]();};
  dockPanel({key:'person',className:'person-panel',title:fullNameOf(person),sub:sub(person),position,mark:rowMark(person.id),width:640,
    onClose:leaving=>{if(host.personPanel()?.id===person.id)host.setPersonPanel(null);const query=host.routeQuery();if(!leaving&&host.view()==='people'&&query.get('open')===person.id){query.delete('open');query.delete('tab');query.delete('fact');writeAddress(routeHash(host.view(),host.routeParts(),query));}},
    build:({panel:aside,body:root,close,setHead})=>{
      // DL-027: a card opened over the list is its own history entry, so Back closes it (and stays on People); moving
      // to another person (↑ ↓) or arriving by its address replaces it.
      if(host.view()==='people'){const query=host.routeQuery(),had=query.get('open');query.set('open',person.id);
        writeAddress(routeHash(host.view(),host.routeParts(),query),{push:!had});}
      // Another tab, chosen from inside a tab (the card's Rules): the tab strip's own button, so it behaves as a click.
      panelTab=key=>root.querySelector<HTMLElement>(`[role=tab][id$="-${key}-tab"]`)?.click();
      root.append(body(person));
      host.setPersonPanel({id:person.id,redraw:()=>{
        // Opened from a page without the people list (Home, the Schedule): the person it opened on stays.
        const list=peopleDirectory()?host.directoryRows():rows('people'),p=list?.find(x=>x.id===person.id)||(list&&host.view()==='people'?undefined:person);if(!p||!aside.isConnected){close();return;}
        // Another page's redraw: only its lists of records follow, and only when they say something new.
        const card=root.querySelector<HTMLElement>('.pc'),lists=(n:Element)=>[...n.querySelectorAll('.ph-section')].map(x=>x.textContent).join('|');
        if(host.view()!=='people'&&(shown!=='overview'||!card||!holdsLists(host.catalogues())))return;
        const place=el('div');held=card&&shown==='overview'?place:null;const next=body(p) as HTMLElement;held=null;
        // The card is moved, not drawn again: the browser takes the focus from a control that moves, so it is given back.
        const on=document.activeElement as HTMLElement|null,back=on&&card?.contains(on)?()=>focusQuietly(on):()=>{};
        if(host.view()!=='people'){if(lists(next)===lists(root))return;const at=root.scrollTop;swapInPanel(root,()=>{place.replaceWith(card!);root.replaceChildren(next);back();});root.scrollTop=at;setHead(fullNameOf(p),sub(p));return;}
        if(card)place.replaceWith(card);
        const inside=root.contains(document.activeElement);root.replaceChildren(next);back();setHead(fullNameOf(p),sub(p));
        // The control that opened a form may be gone: focus lost with it goes to the open tab rather than the page.
        requestAnimationFrame(()=>{const lost=!document.activeElement||document.activeElement===document.body;if(aside.isConnected&&(inside||lost)&&!root.contains(document.activeElement))(root.querySelector<HTMLElement>('[role=tab][aria-selected=true]')||root.querySelector<HTMLElement>('a,button'))?.focus();});
      }});
    }});
}
