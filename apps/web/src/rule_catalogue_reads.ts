/** Reads the Rules list can start before its renderer arrives. */
import {ApiError,background,get,keptRead,keptAnswers,forgetRead,forgetInflight,sessionChanged,type KeptReadOptions} from './api.js';
import {departmentToday} from './dom.js';
import type {Context} from './forms.js';
import type {Catalogue} from './rule_catalogue.js';
import {catalogueVersion} from './rule_words.js';
import {departmentRules,RULE_SCOPES} from './rules_explained.js';
import {fetchViews} from './table_view.js';

/** Catalogue v2 reads every line, ended ones too (a proposal is the whole rule); the list hides what is not current. */
export const catalogueUrl=(version:number|undefined)=>version===2?'/api/rules/catalogue?version=2&include_hidden=true':'/api/rules/catalogue';
// Live rule catalogue reads are shared by tenant + URL across Rules list/detail navigation and redraws (api.ts keptRead),
// dropped on rule/list/people/settings/access/workspace changes, writes, explicit invalidation, or session reset.
const LIVE_CATALOGUE:KeptReadOptions={scopes:[...RULE_SCOPES,'workspace'],cap:4};
export const tenantScope=(ctx:Context)=>`${ctx.me.organisation?.id??''}|${ctx.me.department.id}|${ctx.me.identity_id}`;
const liveCatalogueKey=(ctx:Context,version:number|undefined)=>`${tenantScope(ctx)}|${catalogueUrl(version)}`;
export function readRuleCatalogue(ctx:Context,o:{version?:number;read?:(path:string)=>Promise<Catalogue>;fresh?:boolean}={}):Promise<Catalogue>{
  const version=o.version??catalogueVersion(ctx),url=catalogueUrl(version),key=liveCatalogueKey(ctx,version);
  if(o.fresh){forgetRead(key,LIVE_CATALOGUE);forgetInflight(url);}
  const reader=o.read??((path:string)=>get<Catalogue>(path,{fresh:true}));
  return keptRead(key,()=>reader(url),LIVE_CATALOGUE).p;
}
export function forgetRuleCatalogue(ctx:Context,version=catalogueVersion(ctx)){
  const url=catalogueUrl(version);
  forgetRead(liveCatalogueKey(ctx,version),LIVE_CATALOGUE);
  forgetInflight(url);
}
export function knownRuleCatalogue(ctx:Context,version:number|undefined){
  return keptAnswers(LIVE_CATALOGUE).get(liveCatalogueKey(ctx,version))?.data as Catalogue|undefined;
}
export const ruleTreeViews=()=>fetchViews('rule-tree');

export function readRulesDisplay(ctx:Context,current=()=>true){
  const first=readRuleCatalogue(ctx,{read:background});
  // A refusal belongs to this draw, even though failed answers are evicted. A cancelled or
  // invalidated read instead rejoins the current entry from the first page's own read scope.
  let failed=false;
  first.catch(e=>{if(!sessionChanged(e))failed=true;});
  departmentRules(departmentToday(),background).catch(()=>undefined);
  ruleTreeViews().catch(()=>undefined);
  return ()=>{
    // Workbench styles and the selected view can finish later than the Rules module.
    if(!current())throw new ApiError('PAGE_LEFT','The page that asked for this was left.',0);
    return failed?first:readRuleCatalogue(ctx);
  };
}
