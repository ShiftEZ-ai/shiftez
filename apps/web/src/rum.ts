/** Small, sampled, content-free browser RUM collector. It sends only bounded buckets and numbers. */
import {OWN_BUILD} from './api.js';

type MetricName='lcp'|'inp'|'cls'|'route_render'|'api_error_rate'|'sse_reconnects'|'stale_bundle';
type Route='unknown'|'home'|'schedule'|'people'|'rules'|'requests'|'settings'|'billing'|'other';
const SAMPLE_RATE=10, MAX_QUEUE=20;
let active=false, queue:{name:MetricName;value:number;route:Route;status:'ok'|'error'}[]=[];
let requests=0, failures=0, sseReconnects=0;
const route=():Route=>{
  const hash=location.hash.slice(1).split(/[/?#]/,1)[0];
  return (['home','schedule','people','rules','requests','settings','billing'] as const).includes(hash as never)?hash as Route:'unknown';
};
const finite=(value:number)=>Number.isFinite(value)&&value>=0&&value<=600_000?Math.round(value*1000)/1000:null;
const add=(name:MetricName,value:number,status:'ok'|'error'='ok')=>{
  const safe=finite(value);if(!active||safe===null||queue.length>=MAX_QUEUE)return;
  queue.push({name,value:safe,route:route(),status});
  if(queue.length>=MAX_QUEUE)void flush();
};
async function flush(){
  if(!queue.length)return;
  const metrics=queue.splice(0,MAX_QUEUE);
  try{await fetch('/api/telemetry/rum',{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json'},body:JSON.stringify({build:OWN_BUILD||'unknown',sample_rate:SAMPLE_RATE,metrics}),keepalive:true});}
  catch{/* telemetry must never affect the application */}
}
const observe=()=>{
  if(typeof PerformanceObserver==='undefined')return;
  try{new PerformanceObserver(list=>{for(const entry of list.getEntries()){
    if(entry.entryType==='largest-contentful-paint')add('lcp',entry.startTime);
    else if(entry.entryType==='layout-shift'&&!('hadRecentInput' in entry&&entry.hadRecentInput))add('cls',(entry as PerformanceEntry&{value:number}).value);
    else if(entry.entryType==='event'&&'duration' in entry){const duration=(entry as PerformanceEntry&{duration:number}).duration;if(duration>=40)add('inp',duration);}
    else if(entry.entryType==='measure'&&entry.name.startsWith('render:'))add('route_render',entry.duration);
  }}).observe({type:'largest-contentful-paint',buffered:true});}catch{/* unsupported observer type */}
  for(const type of ['layout-shift','event','measure'] as const){try{new PerformanceObserver(list=>{for(const entry of list.getEntries()){
    if(type==='layout-shift'&&!('hadRecentInput' in entry&&entry.hadRecentInput))add('cls',(entry as PerformanceEntry&{value:number}).value);
    else if(type==='event'&&'duration' in entry&&entry.duration>=40)add('inp',entry.duration);
    else if(type==='measure'&&entry.name.startsWith('render:'))add('route_render',entry.duration);
  }}).observe({type,buffered:true});}catch{/* unsupported observer type */}}
};
const hookFetch=()=>{
  const original=window.fetch.bind(window);
  window.fetch=async(input:RequestInfo|URL,init?:RequestInit)=>{
    const url=typeof input==='string'?input:input instanceof URL?input.href:input.url;
    const api=url.startsWith('/api/')||url.startsWith(location.origin+'/api/');
    const response=await original(input,init);
    if(api&&!url.startsWith('/api/telemetry/rum')){requests++;if(!response.ok)failures++;if(requests%10===0)add('api_error_rate',failures/requests,'ok');}
    return response;
  };
};
export function start(){
  if(active||typeof window==='undefined'||Math.random()*100>=SAMPLE_RATE)return;
  active=true;observe();hookFetch();
  window.addEventListener('rum-sse-reconnect',()=>{sseReconnects++;add('sse_reconnects',sseReconnects);});
  window.addEventListener('rum-stale-bundle',()=>add('stale_bundle',1,'error'));
  window.addEventListener('pagehide',()=>void flush(),{once:true});
  window.setInterval(()=>void flush(),10_000);
}
