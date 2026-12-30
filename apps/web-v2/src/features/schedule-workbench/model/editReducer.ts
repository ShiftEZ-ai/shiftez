import type {
  ScheduleAssignment,
  SchedulePerson,
  ScheduleSession,
} from "./types";
export interface DraftEditDelta {
  id: string;
  kind: "move" | "swap" | "assign" | "remove" | "absence";
  fromSessionId?: string;
  toSessionId?: string;
  personId: string;
  secondPersonId?: string;
  revision: number;
}
export interface EditState {
  revision: number;
  assignments: ScheduleAssignment[];
  pending: DraftEditDelta[];
  stale: boolean;
  error?: string;
}
export type EditAction =
  | { type: "apply"; delta: DraftEditDelta }
  | { type: "ack"; revision: number }
  | { type: "stale"; message?: string }
  | { type: "recover"; revision: number; assignments: ScheduleAssignment[] };
export const STALE_REVISION = "STALE_REVISION" as const;
export interface RevisionRefusal {
  code?: string;
  status?: number;
  message?: string;
}
export function actionForRevisionRefusal(
  error: RevisionRefusal,
): EditAction | undefined {
  return error.code === STALE_REVISION || error.status === 409
    ? { type: "stale", message: error.message }
    : undefined;
}
export function canDropMoveTarget(
  personId: string,
  sessionId: string,
  sessions: readonly ScheduleSession[],
  assignments: readonly ScheduleAssignment[],
  unavailable: readonly string[] = [],
): boolean {
  const target = sessions.find((session) => session.id === sessionId);
  if (!target || unavailable.includes(personId) || target.status === "closed")
    return false;
  const filled = assignments.filter(
    (item) => item.sessionId === sessionId && !item.absent,
  ).length;
  return (
    filled < target.required &&
    !assignments.some(
      (item) =>
        item.sessionId === sessionId &&
        item.personId === personId &&
        !item.absent,
    )
  );
}
export function supervisorFirstTeamOrder(
  people: readonly SchedulePerson[],
): SchedulePerson[] {
  const bySupervisor = new Map<string, SchedulePerson[]>();
  const roots: SchedulePerson[] = [];
  for (const person of people) {
    if (!person.supervisorId) roots.push(person);
    else
      bySupervisor.set(person.supervisorId, [
        ...(bySupervisor.get(person.supervisorId) ?? []),
        person,
      ]);
  }
  const order: SchedulePerson[] = [];
  const visit = (person: SchedulePerson) => {
    order.push(person);
    for (const member of [...(bySupervisor.get(person.id) ?? [])].sort((a, b) =>
      a.displayName.localeCompare(b.displayName),
    ))
      visit(member);
  };
  for (const root of roots.sort((a, b) =>
    a.displayName.localeCompare(b.displayName),
  ))
    visit(root);
  // Preserve records whose supervisor is outside the current scoped result.
  for (const person of people)
    if (!order.some((item) => item.id === person.id)) order.push(person);
  return order;
}
function applyDelta(
  assignments: ScheduleAssignment[],
  delta: DraftEditDelta,
): ScheduleAssignment[] {
  const next = assignments.filter(
    (item) =>
      !(
        item.personId === delta.personId &&
        item.sessionId === delta.fromSessionId
      ) &&
      !(
        delta.secondPersonId &&
        item.personId === delta.secondPersonId &&
        item.sessionId === delta.fromSessionId
      ),
  );
  if (delta.kind === "remove" || delta.kind === "absence")
    return delta.kind === "absence"
      ? next.concat({
          id: delta.id,
          personId: delta.personId,
          sessionId: delta.fromSessionId ?? "",
          absent: true,
        })
      : next;
  if (delta.toSessionId)
    next.push({
      id: delta.id,
      personId: delta.personId,
      sessionId: delta.toSessionId,
      proposed: true,
    });
  if (
    delta.kind === "swap" &&
    delta.secondPersonId &&
    delta.fromSessionId &&
    delta.toSessionId
  )
    next.push({
      id: `${delta.id}-second`,
      personId: delta.secondPersonId,
      sessionId: delta.fromSessionId,
      proposed: true,
    });
  return next;
}
export function editReducer(state: EditState, action: EditAction): EditState {
  if (action.type === "apply")
    return {
      ...state,
      assignments: applyDelta(state.assignments, action.delta),
      pending: [...state.pending, action.delta],
      stale: false,
      error: undefined,
    };
  if (action.type === "ack")
    return { ...state, revision: action.revision, pending: [] };
  if (action.type === "stale")
    return {
      ...state,
      stale: true,
      error:
        action.message ??
        "This schedule changed. Reload it before saving again.",
    };
  return {
    ...state,
    revision: action.revision,
    assignments: action.assignments,
    pending: [],
    stale: false,
    error: undefined,
  };
}
export interface PrintData {
  title: string;
  period: string;
  status: "Draft, not published" | "Published";
  sessions: Array<{
    id: string;
    day: string;
    duty: string;
    people: string[];
    filled: number;
    required: number;
  }>;
}
export function buildPrintData(
  title: string,
  period: string,
  status: PrintData["status"],
  sessions: readonly ScheduleSession[],
  assignments: readonly ScheduleAssignment[],
  people: readonly SchedulePerson[],
): PrintData {
  const names = new Map(
    people.map((person) => [person.id, person.displayName]),
  );
  return {
    title,
    period,
    status,
    sessions: sessions.map((session) => ({
      id: session.id,
      day: session.day,
      duty: session.dutyName,
      people: assignments
        .filter((item) => item.sessionId === session.id && !item.absent)
        .map((item) => names.get(item.personId) ?? item.personId),
      filled: assignments.filter(
        (item) => item.sessionId === session.id && !item.absent,
      ).length,
      required: session.required,
    })),
  };
}
