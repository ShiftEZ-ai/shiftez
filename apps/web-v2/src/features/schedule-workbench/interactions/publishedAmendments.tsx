import { ArmedConfirm, Bdi, Button } from "../../../ui/primitives";
import { sendScheduleCommand } from "../api";
import type { ScheduleAssignment } from "../model";
export type AmendmentKind = "replace" | "absence" | "withdraw";
export interface Amendment {
  id: string;
  kind: AmendmentKind;
  assignment: ScheduleAssignment;
  reason: string;
  state: "staged" | "sent" | "ended";
}
export interface AmendmentActions {
  replace?: (amendment: Amendment) => void;
  absence?: (amendment: Amendment) => void;
  withdraw?: (amendment: Amendment) => void;
  compare?: (amendment: Amendment) => void;
}
export function PublishedAmendments({
  amendments,
  workspaceId,
  revision,
  onUndo,
  onSend,
  actions = {},
  onError,
}: {
  amendments: Amendment[];
  workspaceId?: string;
  revision?: number;
  onUndo?: (amendment: Amendment) => void;
  onSend?: () => void;
  actions?: AmendmentActions;
  onError?: (error: unknown) => void;
}) {
  const change = (
    kind: string,
    amendment: Amendment,
    callback?: (item: Amendment) => void,
  ) => {
    callback?.(amendment);
    if (!workspaceId || revision === undefined) return;
    void sendScheduleCommand({
      kind: `publication.change.${kind}`,
      targetId: amendment.id,
      expectedRevision: revision,
      payload: {
        workspace_id: workspaceId,
        assignment_id: amendment.assignment.id,
        reason: amendment.reason,
      },
    }).catch(onError);
  };
  return (
    <section
      aria-labelledby="amendments-title"
      className="rounded-panel border border-line bg-surface p-3"
    >
      <div className="flex items-center justify-between gap-2">
        <h2 id="amendments-title" className="font-semibold">
          Published changes
        </h2>
        <Button
          variant="primary"
          disabled={!amendments.some((item) => item.state === "staged")}
          disabledWhy="There are no staged changes."
          onClick={onSend}
        >
          Send for approval
        </Button>
      </div>
      <ul className="mt-2 space-y-1">
        {amendments.map((amendment) => (
          <li key={amendment.id} className="border-b border-line py-2">
            <div className="flex items-center justify-between gap-2">
              <span>
                <Bdi>{amendment.assignment.personId}</Bdi> · {amendment.reason}
              </span>
              <span className="text-xs text-muted">{amendment.state}</span>
            </div>
            <div className="mt-2 flex flex-wrap gap-1">
              <Button
                variant="secondary"
                onClick={() => change("replace", amendment, actions.replace)}
              >
                Replace
              </Button>
              <Button
                variant="secondary"
                onClick={() => change("absence", amendment, actions.absence)}
              >
                Mark absent
              </Button>
              <ArmedConfirm
                label="Withdraw change"
                onConfirm={() =>
                  change("withdraw", amendment, actions.withdraw)
                }
              >
                Withdraw
              </ArmedConfirm>
              <Button
                variant="ghost"
                onClick={() => actions.compare?.(amendment)}
              >
                Compare
              </Button>
              {amendment.state === "staged" ? (
                <ArmedConfirm onConfirm={() => onUndo?.(amendment)}>
                  Undo
                </ArmedConfirm>
              ) : null}
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}
