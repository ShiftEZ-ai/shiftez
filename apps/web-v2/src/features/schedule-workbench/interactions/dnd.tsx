import { useState } from "react";
import { Bdi, Button } from "../../../ui/primitives";
import { sendScheduleCommand } from "../api";
import type { SchedulePerson, ScheduleSession } from "../model";
export type MoveSwapMode = "move" | "swap";
export function MoveSwapInteraction({
  person,
  sessions,
  workspaceId,
  revision,
  onMove,
  onSwap,
  onError,
}: {
  person: SchedulePerson;
  sessions: readonly ScheduleSession[];
  workspaceId?: string;
  revision?: number;
  onMove?: (session: ScheduleSession) => void;
  onSwap?: (session: ScheduleSession) => void;
  onError?: (error: unknown) => void;
}) {
  const [mode, setMode] = useState<MoveSwapMode>("move");
  const [dragging, setDragging] = useState(false);
  const activate = (session: ScheduleSession) => {
    if (mode === "move") onMove?.(session);
    else onSwap?.(session);
    if (!workspaceId || revision === undefined) return;
    void sendScheduleCommand({
      kind: "draft.move",
      targetId: session.id,
      expectedRevision: revision,
      payload: {
        workspace_id: workspaceId,
        person_id: person.id,
        session_id: session.id,
        mode,
      },
    }).catch(onError);
  };
  return (
    <div
      className="rounded-control border border-line bg-subtle px-2 py-1"
      draggable
      onDragStart={() => setDragging(true)}
      onDragEnd={() => setDragging(false)}
      aria-grabbed={dragging}
    >
      <div className="flex items-center gap-2">
        <Bdi>{person.displayName}</Bdi>
        <Button
          variant={mode === "move" ? "secondary" : "ghost"}
          aria-pressed={mode === "move"}
          onClick={() => setMode("move")}
        >
          Move
        </Button>
        <Button
          variant={mode === "swap" ? "secondary" : "ghost"}
          aria-pressed={mode === "swap"}
          onClick={() => setMode("swap")}
        >
          Swap
        </Button>
      </div>
      <div
        className="mt-1 flex flex-wrap gap-1"
        role="list"
        aria-label={`${mode} targets`}
      >
        {sessions.map((session) => (
          <button
            key={session.id}
            type="button"
            role="listitem"
            className="v2-button"
            onDragOver={(event) => event.preventDefault()}
            onDrop={() => activate(session)}
            onClick={() => activate(session)}
          >
            {session.dutyName}
          </button>
        ))}
      </div>
    </div>
  );
}
