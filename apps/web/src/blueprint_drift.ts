/** Compact provenance and drift indicator for policies adopted from an organisation policy blueprint. */
import {badge,type BadgeTone} from './dom.js';
import type {OrganisationPolicyBlueprintDrift} from './generated.js';
import type {Row} from './types.js';

export type BlueprintDrift=OrganisationPolicyBlueprintDrift;

export function blueprintDriftMeta(drift:BlueprintDrift):{text:string;tone:BadgeTone;tip:string;actionable:boolean}{
  const name=drift.blueprint_name||'organisation blueprint';
  const adopted=drift.adopted_revision??1;
  const latest=drift.latest_revision??adopted;
  switch(drift.status){
    case 'update_available':
      return {
        text:`Blueprint v${latest} · Update available`,
        tone:'warn',
        tip:`Adopted from ${name} v${adopted}; v${latest} is published. Open Blueprints to opt in.`,
        actionable:true,
      };
    case 'update_available_and_locally_modified':
      return {
        text:`Blueprint v${latest} · Update & local edits`,
        tone:'warn',
        tip:`Adopted from ${name} v${adopted} with department edits; v${latest} is published.`,
        actionable:true,
      };
    case 'locally_modified':
      return {
        text:`Blueprint v${adopted} · Locally modified`,
        tone:'info',
        tip:`Copied from ${name} v${adopted} and modified for this department.`,
        actionable:true,
      };
    case 'blueprint_archived':
      return {
        text:`Blueprint v${adopted} · Archived`,
        tone:'neutral',
        tip:`${name} was archived; this department rule remains independent.`,
        actionable:false,
      };
    default:
      return {
        text:`Blueprint v${adopted}`,
        tone:'neutral',
        tip:`In sync with ${name} v${adopted}.`,
        actionable:false,
      };
  }
}

export function blueprintDriftBadge(policy:Row,onAction?:(drift:BlueprintDrift)=>void):HTMLElement|null{
  const drift=policy.blueprint_drift as BlueprintDrift|undefined;
  if(!drift||!drift.blueprint_id)return null;
  const meta=blueprintDriftMeta(drift);
  if(onAction&&meta.actionable){
    return badge(meta.text,meta.tone,'bp-drift-badge',{
      as:'button',
      tip:meta.tip,
      'data-blueprint-id':drift.blueprint_id,
      'data-blueprint-drift':drift.status,
      onclick:(e:Event)=>{e.stopPropagation();onAction(drift);},
    });
  }
  return badge(meta.text,meta.tone,'bp-drift-badge',{
    tip:meta.tip,
    'data-blueprint-id':drift.blueprint_id,
    'data-blueprint-drift':drift.status,
  });
}
