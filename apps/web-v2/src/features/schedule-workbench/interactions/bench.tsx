import { Bdi, Button } from "../../../ui/primitives";
import { request } from "../../../core/api/client";
import { sendScheduleCommand } from "../api";
import type { SchedulePerson, ScheduleSession } from "../model";

export interface BenchOption {
  person: SchedulePerson;
  available: boolean;
  reason?: string;
}
export interface FillOptionsResponse {
  options: BenchOption[];
  revision?: number;
  raw?: unknown;
}
interface FillOptionsInput {
  workspaceId: string;
  shiftId: string;
  revision: number;
  personId?: string;
  replaceAssignmentId?: string;
}

export async function loadFillOptions(
  input: FillOptionsInput,
  signal?: AbortSignal,
): Promise<FillOptionsResponse> {
  const result = await request<Record<string, unknown>>(
    "/api/planner/fill-options",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        workspace_id: input.workspaceId,
        shift_id: input.shiftId,
        expected_revision: input.revision,
        person_id: input.personId,
        replace_assignment_id: input.replaceAssignmentId,
      }),
      signal,
    },
  );
  const candidates = Array.isArray(result.candidates) ? result.candidates : [];
  return {
    options: candidates.map((candidateValue, index) => {
      const candidate =
        candidateValue && typeof candidateValue === "object"
          ? (candidateValue as Record<string, unknown>)
          : {};
      const personId = String(
        candidate.person_id ?? candidate.id ?? `candidate-${index}`,
      );
      return {
        person: {
          id: personId,
          displayName: String(
            candidate.display_name ?? candidate.name ?? personId,
          ),
        },
        available: candidate.available !== false,
        reason:
          typeof candidate.reason === "string" ? candidate.reason : undefined,
      };
    }),
    revision:
      typeof result.workspace_revision === "number"
        ? result.workspace_revision
        : undefined,
    raw: result,
  };
}

export function PeopleBench({
  options,
  workspaceId,
  session,
  revision,
  canWrite,
  onAssign,
  onError,
}: {
  options: BenchOption[];
  workspaceId?: string;
  session?: ScheduleSession;
  revision?: number;
  canWrite?: boolean;
  onAssign?: (person: SchedulePerson) => void;
  onError?: (error: unknown) => void;
}) {
  const assign = (person: SchedulePerson) => {
    onAssign?.(person);
    if (!workspaceId || !session || revision === undefined) return;
    void sendScheduleCommand({
      kind: "shift.update",
      targetId: session.id,
      expectedRevision: revision,
      payload: {
        workspace_id: workspaceId,
        shift_id: session.id,
        person_id: person.id,
        action: "assign",
      },
    }).catch(onError);
  };
  return (
    <aside
      aria-label="People bench"
      className="rounded-panel border border-line bg-surface p-3"
    >
      <div className="flex items-center justify-between">
        <h2 className="font-semibold">People bench</h2>
        <span className="text-xs text-muted">
          {options.filter((option) => option.available).length} available
        </span>
      </div>
      <ul className="mt-2 space-y-1">
        {options.map((option) => (
          <li
            key={option.person.id}
            className="flex items-center justify-between gap-2 rounded-control border border-line px-2 py-1"
          >
            <span>
              <Bdi>{option.person.displayName}</Bdi>
              {!option.available && option.reason ? (
                <span className="ml-2 text-xs text-muted">{option.reason}</span>
              ) : null}
            </span>
            <Button
              variant="secondary"
              disabled={!option.available || canWrite === false}
              disabledWhy={
                canWrite === false
                  ? "You need shift.update permission to assign people."
                  : (option.reason ?? "This person is unavailable.")
              }
              onClick={() => assign(option.person)}
            >
              Assign
            </Button>
          </li>
        ))}
      </ul>
      <Button
        variant="secondary"
        className="mt-2"
        disabled={
          !options.some((option) => option.available) || canWrite === false
        }
        disabledWhy={
          canWrite === false
            ? "You need shift.update permission to cover sessions."
            : "No available people."
        }
        onClick={() =>
          options
            .filter((option) => option.available)
            .forEach((option) => assign(option.person))
        }
      >
        Cover all
      </Button>
    </aside>
  );
}
