/** Lazy panel for browsing organisation policy blueprints, previewing adoption and proposing opt-in re-syncs. */
import {CAPABILITY,badge,bidi,button,byLabel,el,emptyLine,notify,readFailed,reportError,statusBadge} from './dom.js';
import {get,request,sessionChanged} from './api.js';
import {skeleton,working} from './loading.js';
import {dockPanel} from './side_panel.js';
import {blueprintDriftMeta,type BlueprintDrift} from './blueprint_drift.js';
import type {Context} from './forms.js';

export interface BlueprintAdoptionSummary{
  policy_id:string;
  policy_name:string;
  policy_status:string;
  adopted_revision:number|null;
  adopted_content_hash:string|null;
  drift_status:BlueprintDrift['status']|null;
  pending_proposal_id:string|null;
}

export interface PolicyBlueprintRow{
  id:string;
  name:string;
  description:string;
  rule_kind:string;
  status:'draft'|'published'|'archived';
  revision:number;
  published_revision:number|null;
  content_hash:string;
  published_content_hash:string|null;
  department_adoption:BlueprintAdoptionSummary|null;
}

interface PreviewAdoptReply{
  blueprint_id:string;
  blueprint_name:string;
  blueprint_revision:number;
  blueprint_content_hash:string;
  already_adopted:boolean;
  compatible:boolean;
  issues:Array<{message?:string}>;
  preview_policy:{name:string;kind:string;starts_on:string;status:string};
}

export function renderBlueprintList(
  rows:PolicyBlueprintRow[],
  options:{
    canAdopt:boolean;
    focusId?:string;
    onPreview:(bp:PolicyBlueprintRow,slot:HTMLElement)=>Promise<void>;
    onAdopt:(bp:PolicyBlueprintRow)=>Promise<void>;
    onResync:(bp:PolicyBlueprintRow)=>Promise<void>;
  },
):HTMLElement{
  const sorted=[...rows].map(bp=>({bp,label:bp.name})).sort(byLabel).map(item=>item.bp);
  if(!sorted.length)return emptyLine('No published organisation policy blueprints.');
  const list=el('div',{class:'bp-list',role:'list'});
  for(const bp of sorted){
    const adoption=bp.department_adoption;
    const rev=bp.published_revision??bp.revision;
    const previewSlot=el('div',{class:'bp-preview-slot'});
    const drift=adoption?.drift_status?blueprintDriftMeta({
      status:adoption.drift_status,
      blueprint_id:bp.id,
      blueprint_name:bp.name,
      blueprint_status:bp.status,
      adopted_revision:adoption.adopted_revision,
      latest_revision:bp.published_revision,
      adopted_content_hash:adoption.adopted_content_hash,
      current_content_hash:null,
      latest_content_hash:bp.published_content_hash,
    }):null;
    const actions:HTMLElement[]=[];
    if(options.canAdopt&&bp.status==='published'){
      if(!adoption){
        actions.push(button('Preview & adopt',()=>void options.onPreview(bp,previewSlot),'secondary small'));
      }else if(adoption.pending_proposal_id){
        actions.push(badge('Proposal waiting','info','bp-pending'));
      }else if(adoption.policy_status==='active'&&adoption.drift_status&&adoption.drift_status!=='in_sync'){
        actions.push(button('Propose re-sync',()=>void options.onResync(bp),'primary small'));
      }
    }
    const card=el('article',{
      class:'bp-row'+(options.focusId===bp.id?' is-focused':''),
      role:'listitem',
      'data-blueprint-id':bp.id,
    },
      el('div',{class:'bp-head'},
        el('div',{class:'bp-title'},
          el('strong',{},bidi(bp.name)),
          badge(`v${rev}`,'neutral','bp-rev'),
          statusBadge(bp.status),
          drift?badge(drift.text,drift.tone,'bp-drift-badge',{tip:drift.tip,'data-blueprint-drift':adoption!.drift_status!}):null,
        ),
        el('div',{class:'bp-actions'},...actions),
      ),
      bp.description?el('div',{class:'bp-desc muted'},bidi(bp.description)):null,
      previewSlot,
    );
    list.append(card);
  }
  return list;
}

export function blueprintsPanel(ctx:Context,refresh:()=>Promise<void>,focusId?:string){
  const canAdopt=ctx.permits(CAPABILITY.COORDINATOR,CAPABILITY.ADMIN);
  dockPanel({
    key:'org-blueprints',
    title:'Policy blueprints',
    width:640,
    build:({body})=>{
      const container=el('div',{class:'bp-panel'});
      body.append(container);
      const load=async()=>{
        container.replaceChildren(skeleton('panel','Loading blueprints…'));
        try{
          const reply=await get<{blueprints:PolicyBlueprintRow[];can_manage:boolean}>('/api/organisation/policy-blueprints',{fresh:true});
          if(!container.isConnected)return;
          const onAdopt=async(bp:PolicyBlueprintRow)=>{
            try{
              await request(`/api/organisation/policy-blueprints/${encodeURIComponent(bp.id)}/adopt`,{method:'POST',body:JSON.stringify({})});
              notify(`Adopted "${bp.name}" as a proposed department rule.`,'success');
              await refresh();
              await load();
            }catch(e){
              if(!sessionChanged(e))reportError(e);
            }
          };
          const onResync=async(bp:PolicyBlueprintRow)=>{
            try{
              await request(`/api/organisation/policy-blueprints/${encodeURIComponent(bp.id)}/resync`,{method:'POST',body:JSON.stringify({})});
              notify(`Proposed re-sync to "${bp.name}" v${bp.published_revision??bp.revision}.`,'success');
              await refresh();
              await load();
            }catch(e){
              if(!sessionChanged(e))reportError(e);
            }
          };
          const onPreview=async(bp:PolicyBlueprintRow,slot:HTMLElement)=>{
            slot.replaceChildren(working('Checking compatibility…'));
            try{
              const preview=await request<PreviewAdoptReply>(`/api/organisation/policy-blueprints/${encodeURIComponent(bp.id)}/preview-adopt`,{method:'POST',body:JSON.stringify({})});
              if(!slot.isConnected)return;
              slot.replaceChildren(el('div',{class:'bp-preview'},
                el('div',{class:'bp-preview-meta'},
                  badge(preview.compatible?'Compatible':'Needs adjustment',preview.compatible?'ok':'err'),
                  el('span',{class:'muted'},`Starts ${preview.preview_policy.starts_on} · Proposed`),
                ),
                ...(preview.issues.length?[el('ul',{class:'bp-issues'},...preview.issues.map(i=>el('li',{},i.message||'Incompatible rule')))]:[]),
                el('div',{class:'bp-actions'},
                  preview.compatible?button('Adopt as proposal',()=>void onAdopt(bp),'primary small'):null,
                  button('Dismiss',()=>slot.replaceChildren(),'ghost small'),
                ),
              ));
            }catch(e){
              if(!sessionChanged(e))slot.replaceChildren(readFailed('blueprint preview',e,()=>void onPreview(bp,slot)));
            }
          };
          container.replaceChildren(renderBlueprintList(reply.blueprints,{canAdopt,focusId,onPreview,onAdopt,onResync}));
        }catch(e){
          if(!sessionChanged(e))container.replaceChildren(readFailed('policy blueprints',e,()=>void load()));
        }
      };
      void load();
    },
  });
}
