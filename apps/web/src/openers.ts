/** What a press opens, under the name its own module gives it: forms, checks and bulk changes. The page that offers it
 *  does not load it; app.ts warms the ones a role uses once its first page is drawn (lazy.ts). Import from the module
 *  itself only where that module is needed anyway. */
import {el,unavailableNote} from './dom.js';
import {stagedRows} from './bulk.js';
import {lazy} from './lazy.js';
import type {BulkRun} from './bulk_change.js';
import type {Context} from './forms.js';

export const forms=lazy(()=>import('./forms.js'));
export const calendarProtectionPanel=forms.opens('calendarProtectionPanel');
export const catalogueForm=forms.opens('catalogueForm');
export const excelPanel=lazy(()=>import('./schedule_excel.js')).opens('excelPanel');
export const coverConfirmation=lazy(()=>import('./configuration_impact.js')).opens('coverConfirmation');
export const draftContextForm=forms.opens('draftContextForm');
export const draftExcelPanel=lazy(()=>import('./draft_excel.js')).opens('draftExcelPanel');
export const exceptionForm=forms.opens('exceptionForm');
export const policyForm=forms.opens('policyForm');
export const programmeEligibilityForm=forms.opens('programmeEligibilityForm');
export const relationshipForm=forms.opens('relationshipForm');
export const shiftForm=forms.opens('shiftForm');
export const workspaceForm=forms.opens('workspaceForm');

export const leaveForms=lazy(()=>import('./leave_forms.js'));
export const availabilityEditForm=leaveForms.opens('availabilityEditForm');
export const availabilityForm=leaveForms.opens('availabilityForm');

const reviews=lazy(()=>import('./rule_review.js'));
export const ruleReview=reviews.opens('ruleReview');

const receipts=lazy(()=>import('./receipts.js'));
export const announcementReceipts=receipts.opens('announcementReceipts');
const email=lazy(()=>import('./email.js'));
export const emailPanel=email.opens('emailPanel');

const orgBlueprints=lazy(()=>import('./org_blueprints.js'));
export const blueprintsPanel=orgBlueprints.opens('blueprintsPanel');

export const bulkChanges=lazy(()=>import('./bulk_change.js'));
export const openChange=bulkChanges.opens('openChange');
export const openStaged=bulkChanges.opens('openStaged');
export const previewBulk=bulkChanges.call('previewBulk');
export const runBulk=bulkChanges.call('runBulk');
let sheetContext:(()=>Context)|undefined;
/** What the Sheet names records by, given once by app.ts. */
export const provideSheet=(ctx:()=>Context)=>{sheetContext=ctx;};
export const sheetCode=lazy(()=>import('./sheet.js').then(m=>{if(sheetContext)m.setSheetContext(sheetContext());return m;}));
/** A list's notice of its kept rows. The bulk code loads only for someone who has some. */
export function stagedNotice(run:Omit<BulkRun,'body'>){
  const box=el('div',{class:'bulk-staged-note',role:'status',hidden:true}),{kept,review}=stagedRows();
  const fill=()=>void bulkChanges.load().then(m=>m.fillStagedNotice(box,run),e=>{
    box.hidden=false;box.replaceChildren(unavailableNote('kept changes',e,{retry:fill,what:'kept changes',compact:true}));});
  if(kept||review)fill();
  return box;
}
