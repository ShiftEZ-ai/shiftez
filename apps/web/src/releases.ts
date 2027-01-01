/** What's new: the notes of every version that runs here, for everyone; the optional features an organisation has been
 *  given, for its administrators; and the notes and rollouts themselves, for the Developer role (releases.py). */
import {alive,area,badge,button,check,el,empty,emptyLine,field,formButton,formDialog,formatDate,multi,note,notify,plural,readFailed,reportError,sectionHead,select,type BadgeTone} from './dom.js';
import {get,request,sessionChanged} from './api.js';
import {APP_VERSION,FEATURE_FLAG_KEY_PATTERN,FEATURE_FLAG_LIMITS,RELEASE_ITEM_KINDS,RELEASE_LIMITS,RELEASE_VERSION_PATTERN,ROLLOUT_STAGES,
  type FeatureFlagList,type FeatureRolloutEntry,type FeatureRolloutInput,type FeatureRolloutList,type OfferedFeature,type ReleaseList,type ReleaseNoteEntry,type ReleaseNoteInput} from './generated.js';
import {formatBuildIdentity} from './release_seen.js';
import type {Me} from './types.js';

type Kind=typeof RELEASE_ITEM_KINDS[number];type Stage=typeof ROLLOUT_STAGES[number];
const KINDS:Record<Kind,{label:string;formLabel:string;tone:BadgeTone}>={
  new:{label:'New',formLabel:'New',tone:'ok'},
  improved:{label:'Faster',formLabel:'Faster',tone:'info'},
  fixed:{label:'Fixed',formLabel:'Fixed',tone:'neutral'},
  security:{label:'Fixed',formLabel:'Security',tone:'warn'},
};
const STAGES:Record<Stage,{label:string;tone:BadgeTone}>={off:{label:'Off',tone:'neutral'},gradual:{label:'Gradual',tone:'warn'},everyone:{label:'Everyone',tone:'ok'}};
const ORGANISATION_PAGE_SIZE=50;
async function allRolloutOrganisations():Promise<FeatureRolloutList>{
  const organisations:FeatureRolloutList['organisations']=[];let cursor:string|undefined;let first:FeatureRolloutList|undefined;
  do{
    const query=new URLSearchParams({organisation_limit:String(ORGANISATION_PAGE_SIZE)});if(cursor)query.set('organisation_cursor',cursor);
    const page=await request<FeatureRolloutList>(`/api/feature-rollouts?${query}`,{method:'GET',cache:'no-store'});first??=page;organisations.push(...page.organisations);cursor=page.organisations_next_cursor||undefined;
  }while(cursor);
  return {...first!,organisations,organisations_next_cursor:null};
}

function releaseDayGroup(iso:string|null,zone:string):{key:string;label:string}{
  if(!iso)return {key:'draft',label:'Drafts'};
  const d=new Date(iso);
  if(Number.isNaN(d.getTime()))return {key:'unknown',label:'Releases'};
  try{
    const parts=new Intl.DateTimeFormat('en-US',{timeZone:zone,year:'numeric',month:'short',day:'numeric'}).formatToParts(d);
    const numParts=new Intl.DateTimeFormat('en-CA',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(d);
    const part=(list:Intl.DateTimeFormatPart[],t:string)=>list.find(p=>p.type===t)?.value||'';
    const mon=part(parts,'month').slice(0,3),day=part(parts,'day'),year=part(parts,'year');
    const key=`${part(numParts,'year')}-${part(numParts,'month')}-${part(numParts,'day')}`;
    return {key,label:`${mon} ${day}, ${year}`};
  }catch{
    return {key:iso.slice(0,10),label:formatDate(iso,zone)};
  }
}

export interface ReleasesHost {me:Me;zone:string;/** The page shows the managing controls (not on a phone). */editing:boolean;readsFeatures:boolean;refresh:()=>unknown;onSeen?:(version:string)=>void}

export async function releasesPage(target:HTMLElement,h:ReleasesHost){
  const page=await get<ReleaseList>('/api/releases'),manage=page.can_manage&&h.editing;
  const latest=page.releases.find(r=>!!r.published_at&&!r.upcoming)?.version??h.me.latest_release_version??null;
  if(latest)h.onSeen?.(latest);
  const groups:{key:string;label:string;entries:ReleaseNoteEntry[]}[]=[];
  for(const r of page.releases){
    const g=releaseDayGroup(r.published_at,h.zone);
    const last=groups.at(-1);
    if(last&&last.key===g.key)last.entries.push(r);
    else groups.push({...g,entries:[r]});
  }
  const notes=el('div',{class:'rel-notes'},...groups.map(g=>el('section',{class:'rel-day','data-release-day':g.key},
    el('h2',{class:'rel-day-head'},g.label),
    el('div',{class:'rel-day-list'},...g.entries.map(r=>noteCard(r,page.version,manage,h))))));
  if(!page.releases.length)notes.append(empty('No release notes yet','',null,'sparkle'));
  const runningTip=h.me.deployed_release_commit?{tip:formatBuildIdentity(page.version,h.me.deployed_release_commit)}:{};
  target.append(sectionHead('Release notes','',badge(`Running ${formatBuildIdentity(page.version)}`,'neutral','',runningTip),
    manage?formButton('Write notes',()=>noteDialog(null,page,h),'primary'):null),notes);
  await Promise.all([
    h.readsFeatures?section(target,'Optional features',async box=>{
      const {offered,flags}=await get<FeatureFlagList>('/api/organisation/feature-flags');
      box.append(offered.length?el('ul',{class:'panel flush rel-list'},...offered.map(f=>featureRow(f,flags.find(x=>x.flag_key===f.flag_key)?.note??null,h))):emptyLine('No optional features are offered to your organisation yet.'));}):null,
    manage?section(target,'Feature rollouts',async(box,head)=>{
      const all=await allRolloutOrganisations();
      head.append(formButton('Add feature',()=>rolloutDialog(null,all,h),'secondary'));
      box.append(all.rollouts.length?el('ul',{class:'panel flush rel-list'},...all.rollouts.map(r=>rolloutRow(r,all,h))):emptyLine('No feature is being rolled out.'));}):null]);
}

/** Says what was saved, with an Undo that writes back what the save replaced. */
const saidWithUndo=(said:string,undo:()=>Promise<unknown>,h:ReleasesHost)=>notify(said,'success',{label:'Undo',run:async()=>{
  try{await undo();notify('Undone. The previous values are back.');await h.refresh();}catch(e){reportError(e);}}});
const saveNote=(version:string,body:ReleaseNoteInput)=>request<ReleaseNoteEntry>(`/api/releases/${encodeURIComponent(version)}`,{method:'PUT',body:JSON.stringify(body)});
const rolloutPath=(key:string)=>`/api/feature-rollouts/${encodeURIComponent(key)}`;
const saveRollout=(key:string,body:FeatureRolloutInput)=>request<FeatureRolloutEntry>(rolloutPath(key),{method:'PUT',body:JSON.stringify(body)});

/** A part of the page with a read of its own: it fails and is retried alone. */
async function section(target:HTMLElement,title:string,fill:(box:HTMLElement,actions:HTMLElement)=>Promise<void>){
  const actions=el('span',{}),box=el('div',{});
  target.append(sectionHead(title,'',actions),box);
  const draw=async():Promise<void>=>{
    try{await fill(box,actions);}
    catch(e){if(sessionChanged(e))throw e;if(alive(box))box.replaceChildren(readFailed(title.toLowerCase(),e,()=>{box.replaceChildren();actions.replaceChildren();void draw();}));}};
  await draw();
}

function noteCard(r:ReleaseNoteEntry,running:string,manage:boolean,h:ReleasesHost){
  const state=!r.published_at?badge('Draft','draft'):r.upcoming?badge('Shows after the update','info'):null;
  return el('article',{class:'panel rel-note','data-version':r.version},
    el('header',{class:'rel-head'},el('h3',{},r.title),el('span',{class:'mono muted'},r.version),
      r.version===running?badge('This version','ok'):null,state,r.published_at?el('span',{class:'muted'},formatDate(r.published_at,h.zone)):null,
      manage?formButton('Edit',()=>noteDialog(r,null,h),'ghost small',{'aria-label':`Edit the notes for ${r.version}`}):null),
    r.summary?el('p',{class:'rel-text'},r.summary):null,
    r.items.length?el('ul',{class:'rel-items'},...RELEASE_ITEM_KINDS.flatMap(k=>r.items.filter(i=>i.kind===k).map(i=>el('li',{'data-kind':k},
      badge(KINDS[k].label,KINDS[k].tone,'',k==='security'?{'aria-label':'Fixed (security)',tip:'Security fix'}:{}),
      el('span',{class:'rel-text'},i.text))))):null);
}

const lines=(text:string)=>text.split('\n').map(x=>x.trim()).filter(Boolean);
function noteDialog(r:ReleaseNoteEntry|null,page:ReleaseList|null,h:ReleasesHost){
  formDialog(r?`Notes for ${r.version}`:'Write release notes','',form=>{
    const current=page?.version||APP_VERSION;
    const free=page&&!page.releases.some(x=>x.version===current)?current:'';
    const version=field('Version','text',r?.version||free,{required:true,pattern:RELEASE_VERSION_PATTERN,title:'SemVer (e.g. 1.4.0) or CalVer (e.g. 2026.12.30.1)',readonly:!!r,maxlength:20});
    const title=field('Title','text',r?.title||'',{required:true,maxlength:RELEASE_LIMITS.title}),summary=area('Summary (optional)',r?.summary||'',3);
    summary.input.maxLength=RELEASE_LIMITS.summary;
    const kinds=RELEASE_ITEM_KINDS.map(kind=>{const f=area(`${KINDS[kind].formLabel}: one change per line`,(r?.items||[]).filter(i=>i.kind===kind).map(i=>i.text).join('\n'),3);return {kind,f};});
    const published=check('Published',!!r?.published_at,'Everyone in every organisation can read these notes once this version runs.');
    published.wrap.classList.add('span-2');
    form.append(version.wrap,title.wrap,summary.wrap,...kinds.map(k=>k.f.wrap),published.wrap);
    return async()=>{
      const body:ReleaseNoteInput={expected_revision:r?.revision??null,title:title.input.value,summary:summary.input.value,published:published.input.checked,
        items:kinds.flatMap(({kind,f})=>lines(f.input.value).map(text=>({kind,text})))};
      const saved=await saveNote(version.input.value.trim(),body),said=body.published?'Release notes published.':'Draft saved.';
      // New notes go back to a draft; a new draft replaced nothing.
      if(r||body.published)saidWithUndo(said,()=>saveNote(saved.version,{...(r?{title:r.title,summary:r.summary,items:r.items}:body),published:!!r?.published_at,expected_revision:saved.revision}),h);
      else notify(said);
      await h.refresh();
    };
  },'Save');
}

function featureRow(f:OfferedFeature,kept:string|null,h:ReleasesHost){
  const flip=async()=>{
    await request(`/api/organisation/feature-flags/${encodeURIComponent(f.flag_key)}`,{method:'PUT',body:JSON.stringify({enabled:!f.enabled,note:kept})});
    h.me.features=h.me.features.filter(k=>k!==f.flag_key).concat(f.enabled?[]:[f.flag_key]);
    notify(`${f.name} is ${f.enabled?'off':'on'} for your organisation.`);await h.refresh();};
  return el('li',{class:'rel-row','data-feature':f.flag_key},el('div',{class:'rel-about'},el('strong',{},f.name),f.description?el('p',{class:'muted rel-text'},f.description):null),
    badge(f.enabled?'On':'Off',f.enabled?'ok':'neutral'),
    h.editing&&h.me.can_edit_organisation_settings?button(f.enabled?'Turn off':'Turn on',flip,'secondary small',{'aria-label':`${f.enabled?'Turn off':'Turn on'} ${f.name}`}):null);
}

function rolloutRow(r:FeatureRolloutEntry,all:FeatureRolloutList,h:ReleasesHost){
  return el('li',{class:'rel-row','data-feature':r.flag_key},el('div',{class:'rel-about'},el('strong',{},r.name),' ',el('span',{class:'mono muted'},r.flag_key),r.description?el('p',{class:'muted rel-text'},r.description):null),
    badge(STAGES[r.stage].label,STAGES[r.stage].tone),el('span',{class:'muted'},`${r.reached} of ${plural(all.organisations.length,'organisation')}`),
    formButton('Change',()=>rolloutDialog(r,all,h),'secondary small',{'aria-label':`Change the rollout of ${r.name}`}));
}

function rolloutDialog(r:FeatureRolloutEntry|null,all:FeatureRolloutList,h:ReleasesHost){
  formDialog(r?`Rollout of ${r.name}`:'Add a feature','',form=>{
    const key=field('Key in the code','text',r?.flag_key||'',{required:true,pattern:FEATURE_FLAG_KEY_PATTERN,title:'Lower-case words joined by _, such as new_schedule',readonly:!!r,maxlength:FEATURE_FLAG_LIMITS.key});
    const name=field('Name','text',r?.name||'',{required:true,maxlength:RELEASE_LIMITS.feature_name}),description=area('Description (optional)',r?.description||'',2);
    description.input.maxLength=RELEASE_LIMITS.feature_description;
    const stage=select('Who gets it',ROLLOUT_STAGES.map(s=>({value:s,label:{off:'Nobody',gradual:'Some organisations',everyone:'Every organisation'}[s]})),r?.stage||'off');
    const percent=field('Share of all organisations (%)','number',r?.percent??0,{required:true,min:0,max:100,step:1});
    const chosen=multi('Always include',all.organisations.map(o=>({value:o.id,label:o.name})),r?.organisation_ids||[],'No organisation');
    chosen.wrap.classList.add('span-2');
    // A new rollout takes over from what each organisation chose; which ones those are is theirs to know (row security).
    const takesOver=note('An organisation that already turned this on loses it until the rollout reaches it.','warning');takesOver.classList.add('span-2');
    const sync=()=>{takesOver.hidden=!!r||stage.input.value==='everyone';percent.wrap.hidden=chosen.wrap.hidden=stage.input.value!=='gradual';percent.input.disabled=percent.wrap.hidden;};
    stage.input.addEventListener('change',sync);sync();
    form.append(key.wrap,name.wrap,description.wrap,stage.wrap,percent.wrap,chosen.wrap,takesOver);
    return async()=>{
      const body:FeatureRolloutInput={expected_revision:r?.revision??null,name:name.input.value,description:description.input.value,stage:stage.input.value as Stage,
        percent:Number(percent.input.value),organisation_ids:chosen.values()};
      const saved=await saveRollout(key.input.value.trim(),body);
      saidWithUndo(`${saved.name} reaches ${plural(saved.reached,'organisation')}.`,()=>r
        ?saveRollout(r.flag_key,{expected_revision:saved.revision,name:r.name,description:r.description,stage:r.stage,percent:r.percent,organisation_ids:r.organisation_ids})
        :request(`${rolloutPath(saved.flag_key)}?rollout_id=${saved.id}&expected_revision=${saved.revision}`,{method:'DELETE'}),h);
      await h.refresh();
    };
  },'Save');
}
