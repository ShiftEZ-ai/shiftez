import {CAPABILITY,PUBLICATION_READERS} from './dom.js';
import {recordCurrentRoute} from './feedback_context.js';

/** The last hash the router handled. A different hash may have a hashchange still to come. */
export let routeSeen='';
export function rememberAddress(){routeSeen=location.hash;}

/** The app filling in or tidying the address it was given (`#schedule?approve=R` → `#schedule` → `#schedule/week/2026-10-04?edit=R`):
 *  nothing the address named is named otherwise now. Another page, record, week or rota is not that. */
function settles(from:string,to:string):boolean{
  const [was='',asked='']=from.slice(1).split('?'),[now='',next='']=to.slice(1).split('?'),parts=now.split('/'),q=new URLSearchParams(next);
  return was.split('/').every((p,i)=>p===parts[i])&&[...new URLSearchParams(asked)].every(([k,v])=>!q.has(k)||q.get(k)===v);
}
let visit=0,visitAt='';
/** The visit the address on screen belongs to: another number once somebody went elsewhere, the same while the app only
 *  settles the address itself (lazy_part.ts opening). */
export function addressVisit():number{
  const now=globalThis.location?.hash||'';if(now!==visitAt){visitAt=now;visit++;}return visit;
}

/** Replacing an address keeps its history step unless the router assigns a new one. `asked`: somebody chose to go there. */
export function writeAddress(url?:string|URL,{push=false,state,asked=push}:{push?:boolean;state?:unknown;asked?:boolean}={}){
  const from=location.hash;addressVisit();
  if(push)history.pushState(state??null,'',url);
  else history.replaceState(state??history.state,'',url);
  if(!asked&&settles(from,location.hash))visitAt=location.hash;
  recordCurrentRoute();
  if(url!==undefined)rememberAddress();
}

/** Addresses: one place that knows every page, its tabs and every old address (SSOT for redirects).
 * An address is `#page[/tab or record…][?query]`. Old pages that were merged redirect here, so bookmarks,
 * notification links, saved links and tests that use them keep working. */

/** What an old address needs to know to say where it goes now (the Schedule's addresses carry a day and a role's view). */
export interface AliasContext {today:string;planner:boolean;publication:string}
type Alias=string|((parts:string[],c:AliasContext)=>string);

/** Old Planner layout.range (or a saved view `v.<id>`) → the Schedule view. */
export function scheduleView(shown=''):string{
  if(shown.startsWith('v.'))return shown;
  const [mode,range]=(shown||'week.week').split('.');
  return mode==='year'?'year':mode==='person'?'people':mode==='coverage'?'coverage':mode==='list'?'list':range==='month'?'month':range==='day'?'day':'week';
}

/** A lookup map built from an object literal, with no Object.prototype behind it: a key read from an address
 *  (#constructor, #__proto__, #toString…) is simply absent, never an inherited member. */
export const withoutPrototype=<T extends object>(map:T):T=>Object.setPrototypeOf(map,null);

/** Old address → current address: ONE map for every merged page. Read before routing, by navigate(), first load and the
 *  hashchange handler. A function entry also carries the old address's parts (e.g. a rota id and view) to the new page. */
export const ROUTE_ALIASES:Record<string,Alias>=withoutPrototype({
  overview:'home',today:'home',
  availability:'requests',swaps:'requests?type=swap',
  directory:'people',
  fairness:'insights/fairness',reports:'insights/workload',
  setup:'configuration/setup',
  governance:'access/routes',
  data:'system/imports',operations:'system/operations',audit:'system/audit',
  // Department settings was one page of tabs; each tab's settings now have a section of their own.
  'configuration/department/general':'configuration/department',
  'configuration/department/swaps':'configuration/swaps',
  'configuration/department/announcements':'configuration/reminders',
  'configuration/department/governance':'configuration/approvals-and-bulk-changes',
  'configuration/department/agents':'configuration/ai-and-agents',
  'configuration/department/advanced':'configuration/reminders',
  // Planner, Rota calendar, Team calendar and Published rota became the Schedule.
  // #planner/<rota>/<layout.range | v.saved> opens that draft in that view, on the draft's own days.
  planner:([rota,shown])=>rota?routeHash('schedule',[scheduleView(shown)],{edit:rota}).slice(1):'schedule/'+scheduleView(),
  timeline:(_,c)=>routeHash('schedule',['year',c.today]).slice(1),
  calendar:(_,c)=>routeHash('schedule',['people',c.today],{leave:'1'}).slice(1),
  // A publication link opens that version read-only; otherwise today's published duties (planners: the month).
  published:(_,c)=>routeHash('schedule',[c.planner?'month':'week',...(c.publication?[]:[c.today])],{source:c.publication}).slice(1),
});

/** Pages made of tabs: each tab keeps the roles of the page it replaced. A page is open to anyone who may see one tab. */
/** `phone`: the tab opens on a phone (phone scope, maintenance); a tabbed page fits a phone through its phone tabs only. */
export const PAGE_TABS:Record<string,{key:string;label:string;roles:string[];phone?:boolean}[]>=withoutPrototype({
  insights:[
    // Staff open their own hours & fairness directly on a phone (no team tabs); department-wide Insights stays desktop.
    {key:'fairness',label:'Fairness',roles:[CAPABILITY.STAFF,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.ADMIN,CAPABILITY.AUDITOR,CAPABILITY.PROGRAMME_LEAD],phone:true},
    {key:'workload',label:'Workload',roles:[CAPABILITY.STAFF,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.AUDITOR]},
    // Whoever may read published rotas (the server's publication read): a phone reaches the personal file from Home.
    {key:'exports',label:'Exports',roles:PUBLICATION_READERS},
  ],
  access:[
    {key:'people',label:'People & roles',roles:[CAPABILITY.ADMIN,CAPABILITY.ACCESS_SYSTEM_ROLES,CAPABILITY.ACCESS_INSTALLATION_ADMIN]},
    // Deciding a proposed route (Activate, Retire) is an approval: phones keep it; access administration stays desktop.
    {key:'routes',label:'Review routes',roles:[CAPABILITY.ADMIN,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.PROGRAMME_LEAD,CAPABILITY.AUDITOR],phone:true},
    {key:'history',label:'Role history',roles:[CAPABILITY.ADMIN]},
  ],
  system:[
    {key:'imports',label:'Imports',roles:[CAPABILITY.COORDINATOR,CAPABILITY.CREDENTIALER]},
    // The Bulk editor: any record type as a Sheet (the same collection, selection, preview and Undo as every list).
    {key:'bulk',label:'Bulk editor',roles:[CAPABILITY.CATALOGUE_READ]},
    {key:'operations',label:'Operations',roles:[CAPABILITY.SYSTEM_OPERATIONS]},
    // Server-wide push delivery and the calendar feed pause: the installation operator alone (never system.operations,
    // which auditors hold too); desktop-only operator editing.
    {key:'delivery',label:'Delivery',roles:[CAPABILITY.OPERATOR]},
    {key:'audit',label:'Audit log',roles:[CAPABILITY.AUDIT_READ]},
    {key:'feedback',label:'Feedback',roles:[CAPABILITY.FEEDBACK_READ_ALL]},
  ],
  // The platform operator's pages about every organisation on this deployment (platform_organisations.ts).
  console:[
    {key:'organisations',label:'Organisations',roles:[CAPABILITY.OPERATOR]},
  ],
});

export interface Route {page:string;parts:string[];query:URLSearchParams}
export type RouteRefusal=null|{kind:'restricted'}|{kind:'unavailable';reason:string};

/** One refusal decision for every page, merged-page tab and Configuration section:
 *  - Role-restricted page, tab or section -> 'restricted' ("Restricted page", never a redirect with a toast).
 *  - Feature turned off for this department (e.g. AI provider when score checking is off, for a permitted role) ->
 *    'unavailable' ("Not available", never a permission refusal or redirect).
 *  - Nonexistent tab/section -> null here (handled as unknown tab by the page). */
export function routeRefusal(o:{
  page:string;part:string;pageAllowed:boolean;planningBlocked:boolean;
  allowedTabs:readonly string[];
  configSection?:{known:boolean;allowed:boolean;unavailableReason?:string};
}):RouteRefusal{
  if(!o.pageAllowed||o.planningBlocked)return {kind:'restricted'};
  const tabs=PAGE_TABS[o.page];
  if(tabs&&o.part&&tabs.some(t=>t.key===o.part)&&!o.allowedTabs.includes(o.part))return {kind:'restricted'};
  if(o.page==='configuration'&&o.part&&o.configSection?.known){
    if(!o.configSection.allowed)return {kind:'restricted'};
    if(o.configSection.unavailableReason)return {kind:'unavailable',reason:o.configSection.unavailableReason};
  }
  return null;
}

/** Department settings' old tab written as a query (`?tab=swaps`) reads as part of its path. */
const tabInPath=(path:string,search:string)=>{const tab=path==='configuration/department'?new URLSearchParams(search).get('tab'):null;return tab?path+'/'+encodeURIComponent(tab):path;};
/** Follows aliases (at most a few hops) and splits the address. Unknown pages are left for the caller to refuse. */
export function parseRoute(hash:string,c:AliasContext={today:'',planner:false,publication:''}):Route{
  let address=hash.replace(/^#/,'');
  for(let hop=0;hop<4;hop++){
    const [asked,search='']=splitQuery(address),steps=tabInPath(asked,search).split('/').map(decodeURIComponent);
    // The most specific old address wins: a whole section and tab first, then the page alone.
    const depth=steps.length>2&&ROUTE_ALIASES[steps.slice(0,3).join('/')]?3:1,alias=ROUTE_ALIASES[steps.slice(0,depth).join('/')],rest=steps.slice(depth);
    if(!alias)break;
    // A string alias keeps the old address's remaining parts; a function alias decides what they mean on the new page.
    const target=typeof alias==='string'?alias:alias(rest,c),keep=typeof alias==='string'?rest.map(encodeURIComponent):[];
    // The old address's own query follows it to the new page.
    const [toPath,toSearch='']=splitQuery(target),merged=new URLSearchParams(toSearch);
    new URLSearchParams(search).forEach((v,k)=>{if(depth===1||k!=='tab')merged.set(k,v);});
    address=[toPath,...keep].join('/')+(merged.toString()?'?'+merged:'');
  }
  const [path,search='']=splitQuery(address),[page='',...parts]=path.split('/').map(decodeURIComponent);
  return {page,parts:parts.filter(Boolean),query:new URLSearchParams(search)};
}

/** Builds an address: `#page/part…?query` (empty parts and query are dropped). */
export function routeHash(page:string,parts:string[]=[],query?:URLSearchParams|Record<string,string>):string{
  const q=query instanceof URLSearchParams?query:new URLSearchParams(Object.entries(query||{}).filter(([,v])=>v));
  return '#'+[page,...parts.filter(Boolean)].map(encodeURIComponent).join('/')+(q.toString()?'?'+q:'');
}

/** A rule notice's words and address (maintenance), one function for the inbox item and where it leads: the rule's current
 *  name from the policies the client already holds (never a read per notice), else the name the notice was sent with
 *  (`policy_name`), and the Rules page's open-a-rule address (`?source=<policy id>`: the rule's page with its panel).
 *  Without a name it is "a rule"; without a policy id it opens Rules. A raw id is never shown; the words are text. */
export function ruleNotice(policyId:string|undefined,policy:(id:string)=>{name?:unknown}|undefined,sentName?:unknown):{text:string;hash:string}{
  const name=[policyId?policy(policyId)?.name:'',sentName].map(x=>String(x??'').trim()).find(Boolean)||'';
  return {text:`A proposal or decision on ${name||'a rule'}`,hash:policyId?routeHash('rules',[],{source:policyId}):routeHash('rules')};
}

function splitQuery(address:string):[string,string]{const i=address.indexOf('?');return i<0?[address,'']:[address.slice(0,i),address.slice(i+1)];}
