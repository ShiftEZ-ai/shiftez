/** Loaded only for sampled signed-in pages. No URL, performance entry or error text leaves this module. */
import {onFCP,onINP,onLCP} from 'web-vitals';
import {observeApi,onSessionChange,sampleHeaders} from './api.js';
import {RUM_LIMITS as limits,RUM_ROUTES,type RumMetric,type RumSample} from './generated.js';

const bucket=(page:string)=>RUM_ROUTES.find(name=>name===page)??'other';
let started=false,reconnects=0;
export function reconnected(){reconnects=Math.min(reconnects+1,limits.reconnects);}

// A buffered delivery may span several windows. Keep the peak after each shift, not just the last window.
function observeCLS(signal:AbortSignal,report:(score:number)=>void){
  if(!globalThis.PerformanceObserver?.supportedEntryTypes?.includes('layout-shift'))return;
  onFCP(({navigationType})=>{
    if(signal.aborted)return;
    let first=0,last=0,total=0,peak=0;
    function update(entries:PerformanceEntry[]){
      for(const {hadRecentInput,startTime,value} of entries as LayoutShift[]){
        if(hadRecentInput)continue;
        if(!total||startTime-last>=1000||startTime-first>=5000){first=startTime;total=0;}
        last=startTime;total+=value;peak=Math.max(peak,total);
      }
    }
    const shifts=new PerformanceObserver(list=>update(list.getEntries()));
    shifts.observe({type:'layout-shift',buffered:navigationType!=='back-forward-cache'});
    const done=()=>{
      if(!document.hidden)return;
      update(shifts.takeRecords());shifts.disconnect();report(peak);
      document.removeEventListener('visibilitychange',done,true);
    };
    signal.addEventListener('abort',()=>shifts.disconnect(),{once:true});
    document.addEventListener('visibilitychange',done,{capture:true,signal});
  });
}

export function start(landing:string,current:()=>string){
  if(started||!sampleHeaders())return;
  started=true;
  const events=new AbortController(),{signal}=events;
  const queue:RumMetric[]=[];
  const flush=async()=>{
    if(!queue.length)return;
    const sample:RumSample={metrics:queue.splice(0)};
    try{
      const headers=sampleHeaders();
      if(headers)await fetch('/api/telemetry/rum',{method:'POST',headers,credentials:'same-origin',keepalive:true,
        redirect:'error',referrerPolicy:'no-referrer',signal:AbortSignal.timeout(10_000),body:JSON.stringify(sample)});
    }catch{/* A failed sample must never retry, report itself or affect app health. */}
  };
  const add=(name:RumMetric['name'],value:number,page=current())=>{
    if(signal.aborted||!Number.isFinite(value)||value<0||value>limits.duration_ms||name==='cls'&&value>limits.cls)return;
    queue.push({name,value:Math.round(value*1000)/1000,route:bucket(page)});
    if(queue.length===limits.metrics)void flush();
  };

  // One final observation per vital per visit. Revisiting a hidden tab can update the same metric ID.
  const seen=new Map<string,string>();
  const vital=(name:RumMetric['name'])=>({id,value}:{id:string;value:number})=>{
    if(seen.get(name)===id)return;
    seen.set(name,id);add(name,value,landing);
  };
  onLCP(vital('lcp'));onINP(vital('inp'));observeCLS(signal,score=>add('cls',score,landing));

  // Draws already carry their completing view. A redraw of an existing screen isn't a route change.
  const renders=(entries:PerformanceEntry[])=>{
    for(const entry of entries){
      const page=/^render:([^:]+)$/.exec(entry.name)?.[1];
      if(page)add('route_render',entry.duration,page);
    }
  };
  let observer:PerformanceObserver|undefined;
  if(globalThis.PerformanceObserver?.supportedEntryTypes?.includes('measure')){
    observer=new PerformanceObserver(list=>renders(list.getEntries()));
    observer.observe({type:'measure',buffered:true});
  }
  observeApi(failed=>add('api_error_rate',Number(failed)));

  // Include healthy windows in both denominators. A hidden or departing page ends a partial window.
  let stale=false,visible=!document.hidden;
  window.addEventListener('rum-stale-bundle',()=>{stale=true;},{signal});
  const finish=()=>{
    if(observer)renders(observer.takeRecords());
    if(visible||stale||reconnects){
      add('sse_reconnects',reconnects);add('stale_bundle',Number(stale));
      stale=false;reconnects=0;
    }
    visible=!document.hidden;
    void flush();
  };
  document.addEventListener('visibilitychange',()=>{if(document.hidden)finish();else visible=true;},{signal});
  window.addEventListener('pagehide',finish,{signal});
  const interval=window.setInterval(finish,60_000);
  const off=onSessionChange(()=>{
    events.abort();window.clearInterval(interval);observer?.disconnect();observeApi();queue.length=0;off();
  });
}
