import { sendScheduleCommand } from "../api";
export type DraftAction =
  | "new"
  | "fork"
  | "share"
  | "merge"
  | "archive"
  | "restore"
  | "designate"
  | "approver-review";
export interface DraftRecord {
  id: string;
  name: string;
  revision: number;
  status: "draft" | "archived" | "baseline";
  shared: boolean;
  baselineDrift: boolean;
  approverReview?: "pending" | "approved" | "changes-requested";
}
const commandFor: Record<DraftAction, string> = {
  new: "workspace.create",
  fork: "workspace.create",
  share: "workspace.share",
  merge: "workspace.merge.apply",
  archive: "workspace.archive",
  restore: "workspace.restore",
  designate: "workspace.designate",
  "approver-review": "workspace.submit",
};
export async function changeDraft(
  action: DraftAction,
  draftId: string,
  payload: Record<string, unknown> = {},
  revision?: number,
): Promise<DraftRecord> {
  return sendScheduleCommand({
    kind: commandFor[action],
    targetId: draftId,
    expectedRevision: revision,
    payload: { workspace_id: draftId, ...payload },
  }) as Promise<DraftRecord>;
}
export function draftNotice(draft: DraftRecord): string {
  if (draft.baselineDrift)
    return "Baseline changed since this draft was created.";
  if (draft.approverReview === "pending") return "Approver review pending.";
  if (draft.approverReview === "changes-requested")
    return "Approver requested changes.";
  return draft.status === "archived"
    ? "Archived draft"
    : draft.status === "baseline"
      ? "Baseline draft"
      : "Draft";
}
export function hasBaselineDrift(draft: DraftRecord): boolean {
  return draft.baselineDrift;
}
