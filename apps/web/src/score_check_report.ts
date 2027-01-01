/** A script-free audit of the supplied assessment. The live screen and this file share their evidence views. */
import {download,el} from './dom.js';
import {htmlFile,usedCss} from './export_render.js';
import {pageTokens} from './page_file.js';
import {assessment,coverage,fairnessAudit,findingsAudit,gapsAudit,periodLabel,provenance,readiness,rulesAudit,
  scheduleAudit,sideLabels,solverBadge} from './score_check_audit.js';
import type {BenchmarkReport,BenchmarkSideReport} from './scoreCheckApi.js';

interface Options{departmentName:string;title?:string}
const paper=`
*{box-sizing:border-box}
body{font:15px/1.5 system-ui,sans-serif;background:var(--surface);color:var(--ink);font-variant-numeric:tabular-nums}
main{max-width:76rem;margin:auto;padding:clamp(1rem,4vw,3rem);overflow-wrap:anywhere}
h1,h2,h3,p{margin:0 0 .5rem}
h2{margin-top:2rem;border-top:1px solid var(--line);padding-top:1rem;font-size:1.25rem}
header>strong{display:block;margin:1rem 0;padding:.8rem 1rem;background:var(--accent-soft);color:var(--accent-text);font-size:1.15rem}
article{padding:1rem;border:1px solid var(--line);border-radius:var(--r-lg)}
article b{font-size:2.5rem;line-height:1.1}
progress{display:block;width:100%;height:.5rem;accent-color:var(--warn)}
.bma-filter.sessions:has(label:nth-child(2) input:checked) ~ .bma-sides :is(.bma-session,.bma-day):not(.issue),
.bma-filter.sessions:has(label:nth-child(3) input:checked) ~ .bma-sides :is(.bma-session,.bma-day):not(.mandatory),
.bma-filter.sessions:has(label:nth-child(4) input:checked) ~ .bma-sides :is(.bma-session,.bma-day):not(.open),
.bma-filter.sides:has(label:nth-child(2) input:checked) ~ .bma-sides>section:last-child,
.bma-filter.sides:has(label:nth-child(3) input:checked) ~ .bma-sides>section:first-child,
.bma-filter.rules:has(label:nth-child(2) input:checked) ~ .bma-scroll tr.warn,
.bma-filter.rules:has(label:nth-child(3) input:checked) ~ .bma-scroll tr.must,
.bma-filter.findings:has(label:nth-child(2) input:checked) ~ section .bma-finding.warn,
.bma-filter.findings:has(label:nth-child(3) input:checked) ~ section .bma-finding.must{display:none}
@media print{
 body{font-size:10pt;print-color-adjust:exact}
 main{padding:0;max-width:none}
 h1,h2,h3,h4,summary{break-after:avoid}
 article,tr,.bma-session,.bma-finding{break-inside:avoid}
 .bma-filter{display:none!important}
 .bma-scroll{overflow:visible}
 .bma-sides>section,.bma-day,.bma-session,.bma-finding{display:block!important}
 .bma-grid tr{display:table-row!important}
 details::details-content{content-visibility:visible;display:block}
}`;
function card(s:BenchmarkSideReport,label:string){
  const fact=(name:string,n:string|number)=>el('div',{},el('dt',{},name),el('dd',{},n));
  return el('article',{},el('h3',{},label),el('b',{},s.score??'—'),' / 100',el('p',{},readiness(s)),solverBadge(s),
    el('dl',{class:'bma-facts'},fact('Must fix',s.blocking),fact('Warnings',s.warnings),fact('Open places',s.not_covered),
      fact('Time spent',s.time_hours===null?'Not entered':s.time_hours+' hours')),s.time_detail?el('small',{},s.time_detail):null);
}
function components(b:BenchmarkReport,labels:string[]){
  return el('div',{class:'bma-scroll'},el('table',{class:'bma-grid'},
    el('thead',{},el('tr',{},el('th',{scope:'col'},'Component'),labels.map(label=>el('th',{scope:'col'},label+' · Points lost')))),
    el('tbody',{},b.sides[0].parts.map((part,i)=>el('tr',{},el('th',{scope:'row'},part.label),b.sides.map(s=>{
      const value=s.parts[i]?.value;
      return el('td',{},value==null?'No baseline':value,value==null?null:
        el('progress',{'aria-hidden':'true',max:100,value:Math.abs(value)}));
    }))))));
}
export function benchmarkReportHtml(b:BenchmarkReport,opts:Options):string{
  const labels=sideLabels(b),title=opts.title||(labels.length===1?'Rota audit':'Rota comparison');
  const root=el('main',{},el('header',{},opts.departmentName,el('h1',{},title),
    el('p',{},periodLabel(b.period_start,b.period_end),b.provenance?.evaluated_at?' · Evaluated '+b.provenance.evaluated_at:null),
    coverage(b),el('strong',{},assessment(b).text)),
    el('div',{class:'bma-sides'},b.sides.map((s,i)=>card(s,labels[i]))),
    el('h2',{},'Score components'),components(b,labels),el('h2',{},'Schedule'),scheduleAudit(b),
    el('h2',{},'Rule audit'),rulesAudit(b),el('h2',{},'Findings'),findingsAudit(b),
    el('h2',{},'Fairness and workload'),fairnessAudit(b),el('h2',{},'Coverage and open gaps'),gapsAudit(b),
    el('h2',{},'Provenance'),provenance(b));
  const css=usedCss(root,undefined,'.bma')+paper;
  return htmlFile(title,root,pageTokens(css)+css,{radioFilters:true});
}
export function downloadScoreReportHtml(report:BenchmarkReport,opts:Options){
  download(new Blob([benchmarkReportHtml(report,opts)],{type:'text/html;charset=utf-8'}),'score-check-'+report.period_start+'.html');
}
