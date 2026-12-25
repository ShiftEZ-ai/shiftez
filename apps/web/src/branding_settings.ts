/** Application-wide name and logos, including sign-in, as setting rows saved from the shared bar (settings_pages.ts).
 *  The server decides who can edit. Each save is one version with a reason, Undo and history (branding.* commands). */
import {el,field,button,formButton,note,readFailed,sectionHead,historyDialog,confirmAction,notify,withIcon,formatDate,roleLabel,probeValidity} from './dom.js';
import {background,get,request,command,sessionChanged,keptRead,type KeptReadOptions} from './api.js';
import {BRANDING_DEFAULTS} from './brand.js';
import {cssToken} from './theme.js';
import {drawnBase} from './settings_base.js';
import {SETTINGS,defOf,type SettingDef,type Values} from './settings_defs.js';
import {draw,type SettingsHost} from './settings_pages.js';
import {textControl,type SettingControl,type SettingEntry} from './settings_rows.js';
import type {Row} from './types.js';
import {BRANDING_IMAGE_FORMATS,BRANDING_IMAGE_LIMITS,INSTALLATION_ADMIN_ROLE,type BrandingImage,type BrandingSettings,type BrandingStatus} from './generated.js';

// The image types and limits POST /api/admin/branding/images accepts (its contract): checked here first, so a file it
// would refuse is never read into a preview or sent.
const IMAGE_TYPES=Object.keys(BRANDING_IMAGE_FORMATS),MB=1024*1024;
const imageProblem=`Use a ${new Intl.ListFormat('en',{type:'disjunction'}).format(Object.values(BRANDING_IMAGE_FORMATS))} image of at most ${BRANDING_IMAGE_LIMITS.file_bytes/MB} MB and ${BRANDING_IMAGE_LIMITS.image_pixels/1e6} million pixels.`;
type Logo='emblem'|'wordmark';
const SECTION='Name and logo';
const LOGOS:[Logo,string][]=[['emblem',SETTINGS.branding.emblem.label],['wordmark',SETTINGS.branding.wordmark.label]];

/** A logo as it will look: natural proportions, on the light and the dark theme (the wordmark keeps its white plate). */
const preview=(kind:Logo,url:string,alt:string)=>url?el('div',{class:`brand-preview brand-preview-${kind}`,'data-private':''},
  ...['light','dark'].map(theme=>el('span',{class:`brand-preview-tile ${theme}`},el('img',{src:url,alt:theme==='light'?alt:'',class:kind==='wordmark'?'brand-plate':''})))):null;

/** The installed app's look (BrandingInput: colours, icon background and fills): sent with every save, so a change to
 *  the name or a logo never puts it back to its defaults. */
const installLook=(st:BrandingSettings)=>Object.fromEntries((['theme_color','background_color','icon_background','icon_fill','maskable_fill'] as const)
  .filter(k=>st[k]!==undefined).map(k=>[k,st[k]]));
/** The icon backgrounds offered (mockup P7): light, accent and dark, resolved from shared :root tokens. */
const ICON_BACKGROUND_TOKENS:{token:string;label:string}[]=[{token:'--icon-bg-light',label:'White'},{token:'--icon-bg-accent',label:'Accent'},{token:'--icon-bg-dark',label:'Dark'}];

// maintenance: the linked manifest, read once and kept across rebuilds of Configuration (api.ts keptRead). It is generated
// from the branding: a branding change (live scope settings) or the person's own save reads it again.
type Manifest={icons?:{src:string;purpose?:string;sizes?:string}[]};
const MANIFEST:KeptReadOptions={scopes:['settings'],cap:1};
const manifestPath=(href:string)=>{const url=new URL(href,location.origin);return url.origin===location.origin?url.pathname+url.search:'';};
const manifest=(href:string)=>{const path=manifestPath(href);return path?keptRead<Manifest>(path,()=>get<Manifest>(path),MANIFEST).p:Promise.resolve({});};
/** On phones and computers (mockup P7): the installed app's icon as each platform shapes it, the name it shows and the
 *  opening screen, as saved. The icons are the linked manifest's own (generated from this branding), so
 *  this shows whatever a device will install. */
async function installed(status:BrandingStatus):Promise<HTMLElement>{
  const b=status.branding,short=b.short_name,app=b.app_name;
  const box=el('div',{class:'brand-installed'});
  const link=document.querySelector<HTMLLinkElement>('link[rel=manifest]');
  if(!link)return box;
  let m:Manifest;
  try{m=await manifest(link.href);}catch(e){if(sessionChanged(e))throw e;return box;}
  const icon=(purpose:string)=>{const i=(m.icons||[]).filter(x=>(x.purpose||'any')===purpose).sort((x,y)=>parseInt(y.sizes||'0')-parseInt(x.sizes||'0'))[0];return i?new URL(i.src,link.href).href:'';};
  const any=icon('any'),mask=icon('maskable')||any;if(!any)return box;
  const tile=(cls:string,src:string,name:string,where:string)=>el('figure',{},el('span',{class:`ic ${cls}`},el('img',{src,alt:''})),el('b',{},name),el('figcaption',{},where));
  box.append(el('div',{class:'brand-installed-row'},
      el('div',{class:'icon-previews'},tile('ios',any,short,'iPhone'),tile('and',mask,short,'Android'),tile('desk',any,app,'Computer')),
      el('div',{class:'splash-pair','aria-label':'Opening screen'},...['light','dark'].map(t=>el('span',{class:`splash-mini ${t}`},el('span',{class:'ic ios'},el('img',{src:any,alt:''})),app)))));
  return box;
}

/** An icon background by its name; the first one until the department chooses. */
const iconBackground=(value:string|null|undefined)=>{const v=(value||'').toLowerCase();return v?ICON_BACKGROUND_TOKENS.find(c=>cssToken(c.token).toLowerCase()===v)?.label||v:ICON_BACKGROUND_TOKENS[0].label;};
/** The icon background as swatches; a colour the department set outside them stays until another is chosen. */
function backgroundControl(current:string):SettingControl{
  const choices=ICON_BACKGROUND_TOKENS.map(c=>({...c,value:cssToken(c.token).toLowerCase()}));let chosen=current||choices[0].value;
  const swatches=choices.map(c=>{const b=el('button',{type:'button',role:'radio',class:'icon-swatch','aria-label':c.label,'data-tip':c.label});
    b.style.setProperty('--swatch',`var(${c.token})`);
    b.addEventListener('click',()=>{if(!c.value||c.value===chosen)return;chosen=c.value;paint();node.dispatchEvent(new Event('change',{bubbles:true}));});return b;});
  const node=el('div',{role:'radiogroup',class:'swatch-row',activation:'manual'},...swatches);
  const paint=()=>swatches.forEach((b,i)=>b.setAttribute('aria-checked',String(choices[i].value===chosen)));paint();
  return {node,named:node,inputs:()=>[],read:()=>chosen,write:v=>{chosen=String(v);paint();node.dispatchEvent(new Event('change',{bubbles:true}));},say:v=>iconBackground(String(v)),valid:()=>true};
}
/** A logo: as it looks now, a new file shown from this device until saved (a data: URL: the page's CSP allows no blob:
 *  images, and nothing is sent before Save), or back to the bundled default. `file()`: what to send. */
function logoControl(kind:Logo,d:SettingDef,current:string):SettingControl&{file:()=>File|null|undefined}{
  const bundled=BRANDING_DEFAULTS[`${kind}_url` as const],start=current===bundled?'default':'saved';
  let state=start,choice:File|null|undefined;
  const f=field(`${d.label} image`,'file','',{accept:IMAGE_TYPES.join(',')}),input=f.input as HTMLInputElement,shown=el('div',{class:'brand-shown'});f.wrap.querySelector('label')!.classList.add('sr-only');
  const node=el('div',{class:'brand-pick',role:'group'},shown,f.wrap);
  const show=(url:string)=>{const image=preview(kind,url,'');shown.replaceChildren(...(image?[image]:[]));};
  // A validity set outside the field's own input/change (a read that lands later, Use default) is announced as one, so
  // the shared field-error UI (dom.ts watchErrors) clears or updates its message, aria-invalid and description.
  const settled=()=>input.dispatchEvent(new Event('input',{bubbles:true}));
  // A chosen file is the field's value only once it is read and checked: until then (and when refused) the field is
  // invalid, so Save cannot go ahead without the logo asked for. A file chosen later supersedes an earlier one.
  input.addEventListener('change',()=>{const file=input.files?.[0];choice=undefined;input.setCustomValidity('');
    if(!file){state=start;show(current);return;}
    state=`file:${file.name}`;
    const refuse=()=>{if(input.files?.[0]!==file)return;input.setCustomValidity(imageProblem);input.reportValidity();};
    if(!IMAGE_TYPES.includes(file.type)||file.size>BRANDING_IMAGE_LIMITS.file_bytes){refuse();return;}
    input.setCustomValidity('Checking the image… Save once its preview shows.');
    const reader=new FileReader();reader.addEventListener('error',refuse);reader.addEventListener('load',()=>{const url=String(reader.result),img=new Image();img.src=url;
      img.decode().then(()=>img.naturalWidth*img.naturalHeight<=BRANDING_IMAGE_LIMITS.image_pixels,()=>false).then(ok=>{
        if(input.files?.[0]!==file)return;if(!ok){refuse();return;}choice=file;input.setCustomValidity('');show(url);settled();});});reader.readAsDataURL(file);});
  show(current);
  return {node,named:node,inputs:()=>[input],read:()=>state,valid:()=>probeValidity(input),
    write:v=>{state=String(v);choice=v==='default'&&start!=='default'?null:undefined;input.value='';input.setCustomValidity('');show(v==='default'?bundled:current);settled();},
    say:v=>v==='default'?'Default':v==='saved'?'Current image':`New image, ${String(v).slice(5)}`,file:()=>choice};
}
/** SW3-D-07: the shared history (newest first, who), in the server's order: each Show more continues after the last
 *  version listed (next_cursor). Restore of an older version needs a server command (branding.undo only reverses the
 *  last change, offered as Undo last change beside History). */
function brandingHistory(){
  type Version={object_revision:number;created_at:string;reason:string;actor_id:string;snapshot:{data?:{app_name?:string}}};
  let cursor='';historyDialog('Name and logo history','App name',async offset=>{
    const page=await get<{versions:Version[];has_more:boolean;next_cursor:string|null}>(`/api/admin/branding/history?limit=100${offset&&cursor?`&before=${encodeURIComponent(cursor)}`:''}`);
    cursor=page.next_cursor||'';
    return {more:page.has_more,versions:page.versions.map(v=>({version:v.object_revision,saved:formatDate(v.created_at),actor_id:v.actor_id,reason:v.reason,
      value:v.snapshot?.data?.app_name||BRANDING_DEFAULTS.app_name}))};});
}
/** Configuration › Department › Name and logo. */
export async function brandingSection(target:HTMLElement,host:SettingsHost,current:()=>boolean){
  const box=el('div',{class:'brand-settings'}),read=()=>get<BrandingStatus>('/api/admin/branding'),title=SECTION;
  let status:BrandingStatus,look:HTMLElement;
  try{status=await read();look=await installed(status);}
  catch(e){if(sessionChanged(e))throw e;if(current()){box.append(sectionHead(title,''),readFailed('the name and logo',e,()=>void host.discard()));target.append(box);}return;}
  if(!current())return;
  target.append(box);
  const b=status.branding,st=status.settings,undo=()=>confirmAction('Undo the last name and logo change','Every department shows the name and logos from before that change.',async reason=>{
    const result=await command<BrandingStatus>('branding.undo',{reason},undefined,b.revision);notify('Name and logo restored.');await host.saved(result as unknown as Row);},'Undo change');
  if(!status.can_edit){
    box.append(sectionHead(title,''),el('section',{class:'panel'},
      el('dl',{class:'brand-facts'},...(['app_name','short_name','institution_name','emblem_alt','wordmark_alt'] as const).flatMap(k=>[el('dt',{},SETTINGS.branding[k].label),el('dd',{},b[k]||'None (decorative)')]),
        el('dt',{},SETTINGS.branding.icon_background.label),el('dd',{},iconBackground(st.icon_background))),
      el('div',{class:'brand-logos'},...LOGOS.map(([k,label])=>{const image=preview(k,b[`${k}_url`],b[`${k}_alt`]);return image?el('figure',{},image,el('figcaption',{},label)):null;})),
      el('h3',{},SETTINGS.branding.icon_background.group),look,note(`Ask an ${roleLabel(INSTALLATION_ADMIN_ROLE)} to change the name and logo`)));
    return;}
  const d=(k:string)=>defOf('branding',k),logos=LOGOS.map(([kind])=>({kind,control:logoControl(kind,d(kind),b[`${kind}_url`])}));
  const saved:Values={app_name:st.app_name??b.app_name,short_name:st.short_name??b.short_name,institution_name:st.institution_name??b.institution_name,
    emblem_alt:st.emblem_alt??b.emblem_alt,wordmark_alt:st.wordmark_alt??b.wordmark_alt,icon_background:(st.icon_background||'').toLowerCase()};
  const words=(k:string,o:Record<string,unknown>={}):SettingEntry=>[k,textControl(d(k),saved[k],{maxLength:160,...o})],text=(v:unknown)=>String(v).trim();
  const entries:SettingEntry[]=[words('app_name'),words('short_name'),words('institution_name'),
    ...logos.flatMap(({kind,control}):SettingEntry[]=>[[kind,control,{fallback:'default'}],words(`${kind}_alt`,{required:false,placeholder:'None (decorative)'})]),
    ['icon_background',backgroundControl(String(saved.icon_background))]];
  draw(box,host,{kind:'branding',what:'name and logo',title:'Save name and logo',confirm:'Save settings',done:'Name and logo saved.',says:'Every department shows these, and so does the sign-in page.',
    saved,entries,leads:{[SETTINGS.branding.icon_background.group]:look},
    actions:()=>[...(status.can_undo?[withIcon(button('Undo last change',undo,'ghost small'),'undo')]:[]),withIcon(formButton('History',brandingHistory,'ghost small'),'history')],
    command:'branding.update',base:{dept:drawnBase(host.me().department)},moved:async()=>(await background<BrandingStatus>('/api/admin/branding')).branding.revision!==b.revision,
    send:async(now,reason)=>{
      const images:Record<string,string|null>={};
      for(const {kind,control} of logos){const file=control.file();if(file===undefined)continue;
        images[`${kind}_image_id`]=file&&(await request<BrandingImage>('/api/admin/branding/images',{method:'POST',body:file,headers:{'Content-Type':file.type}})).image_id;}
      return await command<BrandingStatus>('branding.update',{...Object.fromEntries(['app_name','short_name','institution_name','emblem_alt','wordmark_alt'].map(k=>[k,text(now[k])])),...installLook(st),
        ...(now.icon_background!==saved.icon_background?{icon_background:now.icon_background}:{}),...images,reason},undefined,b.revision) as unknown as Row;},
    at:[]});
}
