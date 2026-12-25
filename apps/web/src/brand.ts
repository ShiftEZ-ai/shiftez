/** The application's names and logos: one applied state for every screen (navigation, sign-in, start-up, account links,
 *  page titles). The app name is its full name (titles, navigation); the short name is how its own words name the
 *  product (About, start-up failure, Compare your rota with …). It is the deployment's public branding (GET
 *  /api/branding, application-wide), never a department's and never kept on this device. Until that read answers, or when
 *  it cannot, the generated names apply. No logo is drawn until the organisation's own is here (its place is kept: the
 *  bundled emblem would flash before it); when it cannot be read or loaded, the bundled one stands in. */
import {BRANDING_DEFAULTS as defaults,type BrandingPublic} from './generated.js';

export const BRANDING_DEFAULTS={...defaults,emblem_url:new URL(defaults.emblem_url,import.meta.url).pathname,
  wordmark_url:defaults.wordmark_url?new URL(defaults.wordmark_url,import.meta.url).pathname:''};

// The bundled assets' pixel sizes (apps/web/public/assets/brand), reserving their space before they load.
const SIZES:Record<string,[number,number]>={[BRANDING_DEFAULTS.emblem_url]:[160,160]};
let current:BrandingPublic={...BRANDING_DEFAULTS,revision:0};
let titleStem='';

/** The branding now shown. */
export const brand=():Readonly<BrandingPublic>=>current;
type Logo='emblem'|'wordmark';
/** The logos whose first answer is still on its way: nothing is drawn in their place yet. */
const waiting=new Set<Logo>(['emblem','wordmark']);
let known=false;
/** The deployment's branding has been read: until then `brand()` is the generated default. */
export const brandKnown=()=>known;
/** A logo the server supplied, not the bundled one: drawn exactly as supplied (no circular crop). */
const suppliedLogo=(url:string)=>url!==BRANDING_DEFAULTS.emblem_url&&url!==BRANDING_DEFAULTS.wordmark_url;

/** Only this site's own paths are used as logos (CSP img-src 'self'): never another origin or a data/script URL. */
const ownPath=(v:unknown):v is string=>typeof v==='string'&&/^\/(?!\/)[^\\\s]*$/.test(v);
const text=(v:unknown,max=160):v is string=>typeof v==='string'&&v.length<=max;
/** The server's answer read field by field: a missing or unusable field keeps its generated default. */
export function parseBranding(v:unknown):BrandingPublic{
  const o=(v&&typeof v==='object'&&!Array.isArray(v)?v:{}) as Record<string,unknown>,d=BRANDING_DEFAULTS;
  const name=(k:'short_name'|'app_name'|'institution_name')=>text(o[k])&&(o[k] as string).trim()?o[k] as string:d[k];
  return {short_name:name('short_name'),app_name:name('app_name'),institution_name:name('institution_name'),
    emblem_url:ownPath(o.emblem_url)?o.emblem_url:d.emblem_url,wordmark_url:ownPath(o.wordmark_url)?o.wordmark_url:d.wordmark_url,
    emblem_alt:text(o.emblem_alt)?o.emblem_alt:d.emblem_alt,wordmark_alt:text(o.wordmark_alt)?o.wordmark_alt:d.wordmark_alt,
    revision:Number.isInteger(o.revision)&&(o.revision as number)>0?o.revision as number:0};
}

/** A page's title: "<page> · <app name>", kept up to date when the branding changes. */
export function documentTitle(stem:string){titleStem=stem;document.title=stem?`${stem} · ${current.app_name}`:current.app_name;}

/** Loads a logo before it is shown; one that fails keeps the logo already shown. */
async function loaded(url:string){
  if(!url||SIZES[url])return true;
  const img=new Image();img.src=url;
  try{await img.decode();SIZES[url]=[img.naturalWidth,img.naturalHeight];return true;}catch{return false;}
}
function paintImage(img:HTMLImageElement,url:string,alt:string){
  img.src=url;img.alt=alt;img.classList.toggle('brand-supplied',suppliedLogo(url));
  const size=SIZES[url];if(size){img.width=size[0];img.height=size[1];}
}
function paintEmblem(img:HTMLImageElement){if(!waiting.has('emblem'))paintImage(img,current.emblem_url,current.emblem_alt);}
/** The one logo of start-up and every signed-out screen: the wordmark when there is one, else the emblem, in one box.
 *  While it is on its way the image keeps what it shows (startup.ts may have drawn it already). */
function paintLogo(img:HTMLImageElement){
  const wordmark=!!current.wordmark_url;
  if(waiting.has('wordmark')||!wordmark&&waiting.has('emblem'))return;
  img.classList.toggle('brand-wordmark',wordmark);
  if(wordmark)paintImage(img,current.wordmark_url,current.wordmark_alt);else paintEmblem(img);
}
function logoImage(cls:string,paint:(img:HTMLImageElement)=>void){
  const img=document.createElement('img');
  img.className=cls;img.decoding='async';img.alt='';
  paint(img);
  return img;
}
export const emblemImage=(cls:string)=>logoImage(cls+' brand-emblem',paintEmblem);
export const brandLogo=()=>logoImage('brand-logo',paintLogo);
/** The branding or a logo cannot be read, or takes too long: what is here stands in (the bundled emblem at worst). */
export function bundledLogos(){if(waiting.size){waiting.clear();paint();}}
function paint(){
  for(const img of document.querySelectorAll<HTMLImageElement>('img.brand-emblem'))paintEmblem(img);
  for(const img of document.querySelectorAll<HTMLImageElement>('img.brand-logo'))paintLogo(img);
  // The browser tab's icon is the same emblem (SW3-C-11): a static file, never a server read per page load.
  // The import is also used by the small Node word/branding checks, whose DOM only exposes querySelectorAll.
  document.querySelector?.<HTMLLinkElement>('link[rel=icon]')?.setAttribute('href',current.emblem_url);
  for(const n of document.querySelectorAll('[data-brand-name]'))n.textContent=current.app_name;
  for(const n of document.querySelectorAll('[data-brand-short]'))n.textContent=current.short_name;
  for(const n of document.querySelectorAll('[data-brand-home]'))n.setAttribute('aria-label','Home · '+current.app_name);
  documentTitle(titleStem);
}
let asked=0;
/** Shows new branding everywhere it is drawn. The names apply at once; each logo swaps in only once it has loaded, so a
 *  slow or failing logo keeps the one shown and holds up nothing else (no caller waits for it). An older revision than
 *  the one shown is ignored, and a logo that loads after newer branding was asked for is dropped. The promise settles
 *  when both logos have settled (tests). */
export function applyBranding(next:BrandingPublic):Promise<void>{
  if(next.revision&&next.revision<current.revision)return Promise.resolve();
  const mine=++asked;known=true;
  current={...next,emblem_url:current.emblem_url,emblem_alt:current.emblem_alt,wordmark_url:current.wordmark_url,wordmark_alt:current.wordmark_alt};
  paint();
  return Promise.all((['emblem','wordmark'] as const).map(async kind=>{
    const url=next[`${kind}_url`],ok=await loaded(url);
    if(mine!==asked)return;
    waiting.delete(kind);
    if(ok)current={...current,[`${kind}_url`]:url,[`${kind}_alt`]:next[`${kind}_alt`]};
    paint();})).then(()=>{});
}
