import { ArmedConfirm, Bdi, Button } from '../../../ui/primitives'
import type { ScheduleAssignment } from '../model'

export type AmendmentKind = 'replace' | 'absence' | 'withdraw'
export interface Amendment { id: string; kind: AmendmentKind; assignment: ScheduleAssignment; reason: string; state: 'staged' | 'sent' | 'ended' }
export interface AmendmentActions { replace?: (amendment: Amendment) => void; absence?: (amendment: Amendment) => void; withdraw?: (amendment: Amendment) => void; compare?: (amendment: Amendment) => void }

export function PublishedAmendments({ amendments, onUndo, onSend, actions = {} }: { amendments: Amendment[]; onUndo?: (amendment: Amendment) => void; onSend?: () => void; actions?: AmendmentActions }) {
  return <section aria-labelledby="amendments-title" className="rounded-panel border border-line bg-surface p-3"><div className="flex items-center justify-between gap-2"><h2 id="amendments-title" className="font-semibold">Published changes</h2><Button variant="primary" disabled={!amendments.some(item => item.state === 'staged')} disabledWhy="There are no staged changes." onClick={onSend}>Send for approval</Button></div>
    <ul className="mt-2 space-y-1">{amendments.map(amendment => <li key={amendment.id} className="border-b border-line py-2"><div className="flex items-center justify-between gap-2"><span><Bdi>{amendment.assignment.personId}</Bdi> · {amendment.reason}</span><span className="text-xs text-muted">{amendment.state}</span></div><div className="mt-2 flex flex-wrap gap-1">
      <Button variant="secondary" onClick={() => actions.replace?.(amendment)}>Replace</Button><Button variant="secondary" onClick={() => actions.absence?.(amendment)}>Mark absent</Button><ArmedConfirm label="Withdraw change" onConfirm={() => actions.withdraw?.(amendment)}>Withdraw</ArmedConfirm><Button variant="ghost" onClick={() => actions.compare?.(amendment)}>Compare</Button>{amendment.state === 'staged' ? <ArmedConfirm onConfirm={() => onUndo?.(amendment)}>Undo</ArmedConfirm> : null}
    </div></li>)}</ul></section>
}
