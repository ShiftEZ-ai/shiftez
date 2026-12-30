import { command } from '../../../core/api/client'
export type DraftAction = 'new' | 'fork' | 'share' | 'merge' | 'archive' | 'restore' | 'designate' | 'approver-review'
export interface DraftRecord { id: string; name: string; revision: number; status: 'draft' | 'archived' | 'baseline'; shared: boolean; baselineDrift: boolean; approverReview?: 'pending' | 'approved' | 'changes-requested' }
export async function changeDraft(action: DraftAction, draftId: string, payload: Record<string, unknown> = {}): Promise<DraftRecord> { return command(`/api/schedule/drafts/${encodeURIComponent(draftId)}/${action}`, payload) }
export function draftNotice(draft: DraftRecord): string { if (draft.baselineDrift) return 'Baseline changed since this draft was created.'; if (draft.approverReview === 'pending') return 'Approver review pending.'; if (draft.approverReview === 'changes-requested') return 'Approver requested changes.'; return draft.status === 'archived' ? 'Archived draft' : draft.status === 'baseline' ? 'Baseline draft' : 'Draft' }
export function hasBaselineDrift(draft: DraftRecord): boolean { return draft.baselineDrift }
