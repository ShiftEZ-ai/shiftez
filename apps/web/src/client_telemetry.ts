/** The page's own errors and measured waits, sent quietly to System › Telemetry: uncaught errors, unhandled rejections,
 *  an old bundle failing after a deploy, and LCP, INP and each page's drawing time as people really have them.
 *  Nothing is sent before sign-in, and nothing here is ever shown, retried or recorded as an error of its own.
 *  Every text is already in the closed vocabulary (feedback_context.ts); the server applies it again. */
import {beacon,onSessionReset} from './api.js';
import {errorSummary,onRouteChange,recentBreadcrumbs,recentRequests,routeTemplate} from './feedback_context.js';
import {bundleStale,onStaleFault} from './stale_bundle.js';
import {APP_VERSION,CLIENT_TELEMETRY_LIMITS as LIMITS,type ClientTelemetryBatch,type ClientTelemetryEvent} from './generated.js';
import {WEB_COMMIT} from './build.js';

type ErrorKind=Exclude<ClientTelemetryEvent['kind'],'vital'>;
type Metric=NonNullable<ClientTelemetryEvent['metric_name']>;
/** How long events gather before one request, and how long one repeating error waits before it is sent again. */
const GATHER_MS=10_000,REPEAT_MS=60_000,REFUSED_MS=300_000;
const RELEASE=APP_VERSION+(/^[0-9a-f]{7,40}$/.test(WEB_COMMIT)?'+'+WEB_COMMIT:'');
const queue=new Map<string,ClientTelemetryEvent>(),sentAt=new Map<string,number>();
let signedIn=()=>false,timer=0,pausedUntil=0,vitalCount=0;
const BARE_STALE='stale_bundle';

/** The error's places in this app's own files, newest first: `app.js:120:7`. */
export function ownFrames(stack:string,origin:string):string[]{
  const out:string[]=[];
  for(const m of stack.matchAll(/(https?:\/\/[^\s/()@]+)\/[^\s()]*?([\w-]{1,60}\.js):(\d{1,7}):(\d{1,7})/g))
    if(m[1]===origin&&out.length<LIMITS.frames)out.push(`${m[2]}:${m[3]}:${m[4]}`);
  return out;
}
function add(key:string,event:ClientTelemetryEvent){
  const held=queue.get(key);
  if(held){held.count=Math.min(LIMITS.count,(held.count||1)+1);return;}
  if(queue.size>=LIMITS.events)return;  // a storm says enough in its first events
  queue.set(key,event);arm();
}
function arm(){if(!timer)timer=window.setTimeout(()=>{timer=0;void flush();},GATHER_MS);}
function fault(kind:ErrorKind,error:unknown,text='',place=''){
  const summary=errorSummary(error instanceof Error?error:text||error);
  if(/ResizeObserver loop/.test(summary))return;  // the browser's own note, not a fault
  const stack=error instanceof Error?error.stack||'':'',frames=ownFrames(stack||place,location.origin);
  if(!frames.length&&/\w+-extension:\/\//.test(stack+place))return;  // an extension's error, not this app's
  if(kind==='stale_bundle')queue.delete(BARE_STALE);  // the same fault, now with its error
  add([kind,summary,frames[0]].join('|'),{kind,route:here(),message:summary,frames,count:1,
    correlation_ids:recentRequests().filter(id=>/^[0-9a-f]{16,64}$/.test(id)).slice(-LIMITS.correlation_ids).reverse(),
    breadcrumbs:recentBreadcrumbs(LIMITS.breadcrumbs)});
}
const here=()=>routeTemplate(location.hash.length>1?location.hash:'#home');
function vital(metric_name:Metric,route:string,value:number){
  if(!(value>=0&&value<=LIMITS.value_ms))return;
  add(`vital|${++vitalCount}`,{kind:'vital',route,metric_name,value_ms:Math.round(value*10)/10});
}
/** Sends what is due. `leaving`: the page is going away, so everything goes now. */
async function flush(leaving=false){
  const now=Date.now();
  if(!queue.size||!signedIn())return;  // kept until the next event after sign-in
  if(now<pausedUntil){if(!leaving)arm();return;}
  const due=[...queue].filter(([key])=>leaving||now-(sentAt.get(key)??-Infinity)>=REPEAT_MS);
  if(due.length<queue.size)arm();
  if(!due.length)return;
  if(sentAt.size>200)sentAt.clear();
  for(const [key,event] of due){queue.delete(key);if(event.kind!=='vital')sentAt.set(key,now);}
  const events=due.map(([,event])=>event),encode=()=>JSON.stringify({release:RELEASE,events} satisfies ClientTelemetryBatch);
  let body=encode();
  while(new TextEncoder().encode(body).length>LIMITS.body_bytes&&events.length>1){events.pop();body=encode();}
  const reply=await beacon('/api/client-telemetry',body);
  if(reply&&!reply.ok)pausedUntil=Date.now()+(reply.status===429?1000*Math.min(3600,Number(reply.headers.get('Retry-After'))||60):REFUSED_MS);
}

/** One page being looked at: what its interactions and its first drawing are counted for. */
interface Visit{route:string;since:number;slow:Map<number,number>;drawn:boolean}
function measureWaits(){
  if(typeof PerformanceObserver==='undefined')return;
  const can=new Set(PerformanceObserver.supportedEntryTypes||[]);
  const visits:Visit[]=[{route:here(),since:0,slow:new Map(),drawn:false}],first=visits[0].route;
  // A page in a background tab waits for the browser, not for the app.
  let lastHidden=document.visibilityState==='hidden'?performance.now():-1,firstHidden=lastHidden<0?Infinity:0,lcp=0,lcpSent=false;
  const visitAt=(time:number)=>visits.filter(v=>v.since<=time).at(-1)||visits[0];
  const observe=(type:string,options:Record<string,unknown>,seen:(entry:PerformanceEntry)=>void)=>{
    if(!can.has(type))return null;
    try{const o=new PerformanceObserver(list=>list.getEntries().forEach(seen));o.observe({type,buffered:true,...options});return {o,seen};}catch{return null;}
  };
  const observers=[
    observe('largest-contentful-paint',{},e=>{if(e.startTime<firstHidden)lcp=e.startTime;}),
    observe('event',{durationThreshold:40},e=>{const id=(e as PerformanceEntry&{interactionId?:number}).interactionId;if(!id)return;
      const {slow}=visitAt(e.startTime);slow.set(id,Math.max(slow.get(id)||0,e.duration));}),
    // app.ts renderPage measures `render:<page>` once a page is on screen; redraws of the page already open are not its load.
    observe('measure',{},e=>{if(!/^render:[a-z]+$/.test(e.name))return;
      const visit=visitAt(e.startTime+e.duration);if(visit.drawn||visit.route.split('/')[1]!==e.name.slice(7))return;
      visit.drawn=true;if(e.startTime>lastHidden&&document.visibilityState!=='hidden')vital('route_render',visit.route,e.duration);}),
  ];
  // INP: the slowest interaction, leaving out one for every 50 (web.dev/articles/inp).
  const settleInteractions=(v:Visit)=>{const slowest=[...v.slow.values()].sort((a,b)=>b-a),at=Math.floor(slowest.length/50);v.slow.clear();if(slowest.length)vital('INP',v.route,slowest[at]);};
  const settlePaint=()=>{if(lcp&&!lcpSent){lcpSent=true;vital('LCP',first,lcp);}};
  onRouteChange(route=>{
    settlePaint();
    // The click that changed the page is reported after it: the page left settles a moment later.
    window.setTimeout(()=>{while(visits.length>1&&visits[1].since<=performance.now()-1000)settleInteractions(visits.shift()!);},1100);
    visits.push({route,since:performance.now(),slow:new Map(),drawn:false});
  });
  const leaving=()=>{
    for(const x of observers)x?.o.takeRecords().forEach(x.seen);
    settlePaint();visits.forEach(settleInteractions);void flush(true);
  };
  document.addEventListener('visibilitychange',()=>{if(document.visibilityState!=='hidden')return;leaving();lastHidden=performance.now();firstHidden=Math.min(firstHidden,lastHidden);});
  window.addEventListener('pagehide',leaving);
}

export function installClientTelemetry(o:{signedIn:()=>boolean}){
  signedIn=o.signedIn;
  onSessionReset(()=>{queue.clear();sentAt.clear();window.clearTimeout(timer);timer=pausedUntil=0;});
  window.addEventListener('error',e=>fault(bundleStale()?'stale_bundle':'uncaught_error',e.error,e.message,`${e.filename}:${e.lineno}:${e.colno}`));
  window.addEventListener('unhandledrejection',e=>{const code=(e.reason as {code?:string}|undefined)?.code;
    if(code!=='PAGE_LEFT'&&code!=='SESSION_CHANGED')fault(bundleStale()?'stale_bundle':'unhandled_rejection',e.reason);});
  onStaleFault(()=>add(BARE_STALE,{kind:'stale_bundle',route:here(),message:errorSummary(''),count:1,breadcrumbs:recentBreadcrumbs(LIMITS.breadcrumbs)}));
  measureWaits();
}
