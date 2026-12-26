// Whose draft a rota is, in words and marks: read by every list of rotas without what shares or merges them (drafts.ts).
import {el,icon} from './dom.js';
import type {Row} from './types.js';
import type {DraftKind} from './drafts.js';

/** What a workspace is to this person, from its access facts (maintenance serialization: visibility, purpose, owner). */
export function draftKind(w:Row,me:string):DraftKind{
  if(w.purpose==='integrated')return 'rota';
  if(w.purpose!=='sandbox')return 'alternative';
  return w.visibility==='private'?'private':w.owner_identity_id===me?'mine_shared':'shared';
}
/** A sandbox only its creator edits; everyone else views and copies it (maintenance require_edit). */
export const editableDraft=(w:Row,me:string)=>w.purpose!=='sandbox'||w.owner_identity_id===me;
/** The drafts list's groups, in order (maintenance): the period's rota, your private drafts, shared drafts, other drafts, in review. */
export const DRAFT_GROUPS=['Rota','Your private drafts','Shared drafts','Drafts','In review'];
export function draftGroup(w:Row,me:string):string{
  const k=draftKind(w,me);
  return w.status!=='draft'?'In review':k==='rota'?'Rota':k==='private'?'Your private drafts':k==='alternative'?'Drafts':'Shared drafts';
}
export const draftHint=(w:Row,me:string)=>({private:'Private',mine_shared:'Yours · shared',shared:'View only',rota:'',alternative:''})[draftKind(w,me)];
export const draftGlyph=(w:Row,me:string)=>({private:'lock',mine_shared:'eye',shared:'eye',rota:undefined,alternative:undefined} as const)[draftKind(w,me)];
/** The top bar's stage pill for a sandbox: "Private draft" with a lock, "Shared draft" with an eye. */
export function sandboxPill(w:Row,me:string):HTMLElement|null{
  const k=draftKind(w,me);if(k==='rota'||k==='alternative')return null;
  return el('span',{class:'rota-status sandbox','data-tip':k==='private'?'Only you can see this draft':k==='mine_shared'?'Planners can view and copy it; only you change it':'View only · copy it to change it'},
    icon(k==='private'?'lock':'eye'),k==='private'?'Private draft':'Shared draft');
}
/** The period's shared rota a draft merges into: an integrated rota still being planned that overlaps it. */
export const rotaFor=(w:Row,list:Row[])=>list.find(r=>r.purpose==='integrated'&&r.id!==w.id&&r.status==='draft'&&!r.archived_at&&r.starts_on<w.ends_on&&w.starts_on<r.ends_on)||null;
