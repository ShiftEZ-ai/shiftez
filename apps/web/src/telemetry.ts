/** System › Telemetry: the errors people's browsers met and how long pages really took, for whoever runs the system.
 *  Grouped and measured by the server over the last week; nothing here says who the person was. */
import {el,badge,button,empty,footerStatus,formatDate,formatTime,healthTile,icon,notify,plural,sectionHead,type Child} from './dom.js';
import {get} from './api.js';
import {dataTable,type Column} from './table_view.js';
import {dockPanel,rowMark,type PanelPosition} from './side_panel.js';
import {interactionTimeline,pageLabel} from './feedback.js';
import {CLIENT_METRICS,type ClientErrorGroup,type ClientMetricStat,type ClientRouteMetric,type ClientTelemetrySummary} from './generated.js';

type Metric=typeof CLIENT_METRICS[number];
const METRIC_WORDS:Record<Metric,string>={LCP:'Largest paint (LCP)',INP:'Interaction (INP)',route_render:'Page drawing'};
const KIND_WORDS:Record<ClientErrorGroup['kind'],string>={uncaught_error:'Uncaught error',unhandled_rejection:'Unhandled rejection',stale_bundle:'Old version after an update'};
/** Milliseconds as people read them: "180 ms", "2.4 s". */
export const waitWords=(ms:number)=>ms<1000?`${Math.round(ms)} ms`:`${(ms/1000).toFixed(1)} s`;
const overBudget=(m:ClientMetricStat)=>m.budget_ms!==null&&m.p75>m.budget_ms;

export async function telemetryPage(target:HTMLElement,zone:string){
  const data=await get<ClientTelemetrySummary>('/api/system/telemetry');
  const when=(at:string)=>`${formatDate(at,zone)} ${formatTime(at,zone)}`,days=plural(data.window_days,'day');
  const metricTile=(name:Metric,label:string)=>{const m=data.metrics.find(x=>x.metric_name===name);
    return m?healthTile(label,waitWords(m.p75),m.budget_ms===null?'na':overBudget(m)?'warn':'ok',[m.budget_ms===null?'':`${overBudget(m)?'Over':'Within'} the ${waitWords(m.budget_ms)} budget`,plural(m.samples,'sample')].filter(Boolean).join(' · '))
      :healthTile(label,'No samples','na',`Last ${days}`);};
  target.append(el('div',{class:'ov-stats ops-stats'},
    healthTile('Browser errors, 24 hours',String(data.errors_24h),data.errors_24h?'warn':'ok',`${data.errors_window} in ${days}`),
    healthTile('Pages with errors',String(data.affected_routes),data.affected_routes?'warn':'ok',`Last ${days}`),
    metricTile('LCP','Largest paint, p75'),metricTile('INP','Interaction, p75'),metricTile('route_render','Page drawing, p75')));

  const page=(route:string)=>el('span',{class:'fb-page'},pageLabel(route),' ',el('span',{class:'mono muted'},route));
  const errors:Column<ClientErrorGroup>[]=[
    {key:'error',label:'Error',text:g=>g.message,cell:g=>el('span',{class:'mono'},g.message)},
    {key:'kind',label:'Kind',facet:g=>KIND_WORDS[g.kind],cell:g=>KIND_WORDS[g.kind]},
    {key:'count',label:'Times',num:true,sort:g=>g.count,cell:g=>String(g.count)},
    {key:'pages',label:'Pages',facet:g=>g.routes.map(pageLabel),text:g=>g.routes.join(' '),
      cell:g=>[pageLabel(g.routes[0]),g.routes_total>1?` +${g.routes_total-1}`:''].join('')},
    {key:'release',label:'Version',facet:g=>g.release,cell:g=>el('span',{class:'mono muted'},g.release)},
    {key:'last_seen',label:'Last seen',sort:g=>g.last_seen_at,text:g=>when(g.last_seen_at),cell:g=>el('span',{class:'nowrap'},when(g.last_seen_at))},
  ];
  const errorTable=dataTable<ClientErrorGroup>({id:'telemetry-errors',noun:['error','errors'],rows:data.error_groups,rowId:g=>g.fingerprint,columns:errors,
    searchLabel:'Search errors',searchPlaceholder:'Error, page or version',defaults:{sort:['last_seen','desc']},
    empty:['No browser errors',`None in the last ${days}.`],onOpen:(g,position)=>errorPanel(g,{zone,when,position})});
  const more=data.error_groups_total-data.error_groups.length;
  target.append(el('section',{class:'panel'},sectionHead('Browser errors',more>0?`The latest ${data.error_groups.length} of ${data.error_groups_total}`:''),errorTable.root));

  const metrics:Column<ClientRouteMetric>[]=[
    {key:'page',label:'Page',facet:m=>pageLabel(m.route),text:m=>`${pageLabel(m.route)} ${m.route}`,cell:m=>page(m.route)},
    {key:'measure',label:'Measure',facet:m=>METRIC_WORDS[m.metric_name],cell:m=>METRIC_WORDS[m.metric_name]},
    ...(['p50','p75','p95'] as const).map((key):Column<ClientRouteMetric>=>({key,label:key,num:true,sort:m=>m[key],
      cell:m=>key==='p75'&&overBudget(m)?badge(`${waitWords(m.p75)} · over ${waitWords(m.budget_ms!)}`,'warn'):waitWords(m[key])})),
    {key:'samples',label:'Samples',num:true,sort:m=>m.samples,cell:m=>String(m.samples)},
  ];
  target.append(el('section',{class:'panel'},sectionHead('Page performance'),dataTable<ClientRouteMetric>({id:'telemetry-pages',noun:['measure','measures'],
    rows:data.route_metrics,rowId:m=>`${m.route}|${m.metric_name}`,columns:metrics,searchLabel:'Search pages',searchPlaceholder:'Page or measure',
    defaults:{sort:['samples','desc']},empty:['No measures yet','They arrive as people use the app.']}).root),
    footerStatus(el('span',{class:'muted'},[`Last ${days}`,data.truncated?`newest ${data.rows_limit.toLocaleString('en-GB')} only`:'',`kept ${plural(data.retention_days,'day')}`].filter(Boolean).join(' · '))));
}

/** One error: where it happened, the server's references to follow it in the logs, and the steps before it. */
function errorPanel(g:ClientErrorGroup,o:{zone:string;when:(at:string)=>string;position?:PanelPosition}){
  dockPanel({key:'telemetry-error',title:KIND_WORDS[g.kind],position:o.position,mark:rowMark(g.fingerprint),build:d=>{
    const copy=button('Copy references',async()=>{const text=g.correlation_ids.join('\n');
      try{await navigator.clipboard.writeText(text);notify('References copied.');}catch{notify('Copying is blocked here. Select the references and press Ctrl+C.','info');}},'secondary small');
    copy.prepend(icon('copy'));
    const facts:[string,Child][]=[
      ['Times',String(g.count)],['Last seen',o.when(g.last_seen_at)],['Version',el('span',{class:'mono'},g.release)],
      ['Pages',el('ul',{class:'fb-list'},...g.routes.map(r=>el('li',{},pageLabel(r),' ',el('span',{class:'mono muted'},r))),
        g.routes_total>g.routes.length?el('li',{class:'muted'},`${g.routes_total-g.routes.length} more`):null)],
      ['Source',g.frames.length?el('ol',{class:'fb-list'},...g.frames.map(f=>el('li',{class:'mono'},f))):'Not reported'],
      ['Request references',g.correlation_ids.length?el('div',{},el('p',{class:'mono fb-ids'},g.correlation_ids.join(' ')),copy):'None'],
    ];
    d.body.replaceChildren(el('p',{class:'fb-message mono'},g.message),
      el('dl',{class:'request-facts fb-facts'},...facts.flatMap(([k,v])=>[el('dt',{},k),el('dd',{},v)])),
      el('h3',{class:'fb-sub'},'Interaction timeline'),
      g.breadcrumbs.length?interactionTimeline(g.breadcrumbs,o.zone):empty('No steps recorded',''));
  }});
}
