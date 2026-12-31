import { Bdi, Button, Dialog } from "../../../ui/primitives";
import {
  DetailsHost,
  useDetailsHost,
  useDetailsRegistration,
} from "../../../ui/shared";
import type { ScheduleSession } from "../model";
import type { ReactNode } from "react";
export function SessionDrawer({
  session,
  onClose,
}: {
  session?: ScheduleSession;
  onClose?: () => void;
}) {
  return (
    <Dialog
      open={Boolean(session)}
      onOpenChange={(open) => {
        if (!open) onClose?.();
      }}
      title="Session details"
    >
      {session ? (
        <div className="space-y-3">
          <p>
            <Bdi>{session.dutyName}</Bdi> · {session.day}
          </p>
          <p className="text-sm text-muted">
            {session.startsAt.slice(11, 16)}–{session.endsAt.slice(11, 16)} ·{" "}
            {session.assignmentIds.length}/{session.required} places filled
          </p>
          <Button onClick={onClose}>Close</Button>
        </div>
      ) : null}
    </Dialog>
  );
}

/** A single details registry is shared by schedule cells and amendment actions. */
export function SessionPanelHost({
  sessions,
  children,
}: {
  sessions: readonly ScheduleSession[];
  children: ReactNode;
}) {
  return (
    <DetailsHost>
      <SessionDetailsRegistration sessions={sessions} />
      {children}
    </DetailsHost>
  );
}

function SessionDetailsRegistration({
  sessions,
}: {
  sessions: readonly ScheduleSession[];
}) {
  useDetailsRegistration({
    kind: "schedule-session",
    title: "Session details",
    render: (id) => {
      const session = sessions.find((item) => item.id === id);
      return session ? (
        <div className="space-y-3">
          <p>
            <Bdi>{session.dutyName}</Bdi> · {session.day}
          </p>
          <p className="text-sm text-muted">
            {session.startsAt.slice(11, 16)}–{session.endsAt.slice(11, 16)} ·{" "}
            {session.assignmentIds.length}/{session.required} places filled
          </p>
          <SessionClose />
        </div>
      ) : (
        <p className="text-sm text-muted">Session no longer exists.</p>
      );
    },
  });
  return null;
}

function SessionClose() {
  const { close } = useDetailsHost();
  return <Button onClick={close}>Close</Button>;
}

export function SessionDetailsButton({ sessionId }: { sessionId: string }) {
  const { open } = useDetailsHost();
  return (
    <button
      type="button"
      className="v2-button"
      onClick={() => open("schedule-session", sessionId)}
    >
      Details
    </button>
  );
}
