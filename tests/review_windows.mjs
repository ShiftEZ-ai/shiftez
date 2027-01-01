// The real windows of app.js (publishDialog, rotaReviewSummary) and governance.js (approvalDialog), on made-up lists.
import fs from 'node:fs';import {pathToFileURL} from 'node:url';import {settle,body} from './window_page.mjs';
const folder=process.env.CLIENT;export const mod=f=>import(new URL(f,pathToFileURL(folder+'/')));
const source=fs.readFileSync(folder+'/app.js','utf8');
const main=document.createElement('main');main.id='main';body.append(main);
export const api=await mod('api.js'),dom=await mod('dom.js'),kept=await mod('kept_answers.js'),governance=await mod('governance.js');
await (await mod('page_code.js')).plannerCode.load();  // as on the Schedule, where these windows open
const imported={};
for(const m of source.matchAll(/^import \{([^}]*)\} from '\.\/([\w.]+)';/gm)){let from;try{from=await mod(m[2]);}catch(e){throw new Error(m[2]+' '+e.message);}
  for(const n of m[1].split(',').map(x=>x.trim()).filter(Boolean)){const [a,b]=n.split(' as ');imported[b||a]=from[a];}}
const fn=name=>{const m=source.match(new RegExp(`^(?:async )?function ${name}\\([\\s\\S]*?\\n\\}\\n`,'m'));if(!m)throw new Error('no '+name);return m[0];};
export const went=[],sent=[],said=[];export const state={read:null,status:'draft'};
export const me={identity_id:'i1',person_id:'p1',roles:['coordinator','approver'],organisation:{timezone:'Etc/UTC',week_start:0},department:{name:'Dept'}};
const stubs={me,view:'schedule',rotaInView:()=>'w1',checkAccessEpoch:0,checkGeneration:()=>1,checkObserved:()=>false,manualRequests:new Map(),refuseStep:(w,words)=>said.push(words),stepBlockAction:()=>undefined,
  readRotaReview:async()=>state.read,rotaOutdated:()=>false,knowRevision(){},checkSuperseded:()=>false,manualAllowed:()=>true,refresh:async()=>{},redraw:async()=>{went.push('compare');},ctx:()=>ctx,
  zone:()=>'Etc/UTC',permits:()=>true,may:()=>true,name:(k,id)=>k+' '+id,find:()=>undefined,openIssues:()=>went.push('fix list'),shiftForm:()=>went.push('add session'),proposalNote:()=>null,openNotice:()=>went.push('notice'),
  fixHooks:()=>({}),closedSessionReview:()=>[],rotaMeta:async()=>({workspace:state.w}),applyOverlap:async(w,v)=>{sent.push(['fit',v]);},command:async(kind,payload)=>{sent.push([kind,payload]);return {workspace:{status:'approved'}};},
  compareId:'',layerMode:'',readJobs:async()=>{},area:dom.area,notify:t=>said.push(t)};
export const ctx={me,catalogues:{},permits:()=>true,refresh:async()=>{},ready:async()=>{},navigate(){}};
const scope=new Proxy({},{has:(_,k)=>typeof k==='string'&&(k in stubs||k in imported||!(k in globalThis)),get:(_,k)=>{if(k===Symbol.unscopables)return undefined;if(k in stubs)return stubs[k];if(k in imported)return imported[k];throw new Error('app.js needs '+String(k));},set:(_,k,v)=>{stubs[k]=v;return true;}});
export const app=new Function('scope',`with(scope){${fn('submittedFacts')}${fn('rotaReviewSummary')}${fn('publishDialog')}return {rotaReviewSummary,publishDialog};}`)(scope);
const cause=(id,o={})=>({id,evidence_hash:'e1',level:'must',sentence:'Gap '+id,acknowledgeable:true,safety:false,checks:1,rule_lines:[],person_ids:[],shift_ids:[],evidence:[],...o});
/** One situation: what the server says now. */
export function now(o={}){const {id='w1',revision=4,check='c1',gaps=[['a','e1'],['b','e1']],published=['pub1'],conflict=false,drafts=[],status='draft',items=[]}=o;
  const w={id,name:'Rota '+id,revision,status,starts_on:'2026-10-04',ends_on:'2026-11-01',validation:{fingerprint:check},created_by:'x',last_edited_by:'x'};
  const causes=gaps.map(([gid,evidence_hash,more])=>cause(gid,{evidence_hash,...more}));
  return {w,data:{workspace:w,shifts:[],current_fingerprint:check,review_items:items,reviewer_involved:false,review_progress:{can_decide:true,can_decide_as_self:true,decision_delegations:o.delegations||[],pending_step:null,steps:[]}},
    read:{o:{starts_on:w.starts_on,ends_on:w.ends_on,conflict,publications:published.map(p=>({id:p,name:'Pub '+p,workspace_id:'wp',relation:conflict?'conflict':'amends',starts_on:'2026-09-01',ends_on:'2026-10-20',effective_until:null,overlap:{starts_on:'2026-10-04',ends_on:'2026-10-20'}})),
      drafts:drafts.map(d=>typeof d==='string'?{id:d}:d).map(d=>({name:'Draft '+d.id,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11',...d,overlap:{starts_on:'2026-10-04',ends_on:'2026-10-11'}})),
      options:conflict?[{choice:'start_after',default:true,available:true,starts_on:'2026-10-20',ends_on:'2026-11-01',why:null},{choice:'replace_from',default:false,available:true,publication_id:'pub1',starts_on:'2026-10-04',earliest:'2026-09-02',latest:'2026-10-19',ends_on:'2026-11-01',why:null},{choice:'amend',default:false,available:true,publication_id:'pub1',starts_on:'2026-09-01',ends_on:'2026-10-20',why:null}]:[]},
      fix:{fingerprint:check,revision,causes,summary:{must:gaps.length,could:0,places_total:0,places_filled:0,score:null,check_status:'done'},review_items:items},now:null}};}
export async function open(mode,s,opt){state.read=s.read;state.w=s.w;
  if(mode==='approve')governance.approvalDialog(ctx,s.data,form=>app.rotaReviewSummary(form,s.data,s.read,'approve'));
  else await app.publishDialog(s.data,opt);
  await settle();const d=document.querySelectorAll('dialog[open]').at(-1);if(!d)throw new Error('no window: '+said.join(' | '));return d;}
export const field=(d,name)=>d.querySelectorAll('[data-answer]').find(n=>n.dataset.answer===name);
export const button=(d,words)=>d.querySelectorAll('button').find(b=>b.textContent===words);
export const primary=d=>d.querySelector('button[type=submit]');
export const show=d=>Object.fromEntries(d.querySelectorAll('[data-answer]').map(n=>[n.dataset.answer,n.tagName==='BUTTON'?n.getAttribute('aria-pressed')==='true':['checkbox','radio'].includes(n.type)?n.checked:n.value]));
export const closeAll=()=>dom.closeDialogs();
