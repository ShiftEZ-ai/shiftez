import { useQuery, type QueryKey } from "@tanstack/react-query";
import type { ExportRecordInput } from "../../contracts/types";
import { command, request, getSessionGeneration, type ApiError } from "../../core/api/client";
import { bootstrapSession, type Session } from "../../core/auth/session";
import { scopedKey } from "../../core/query/client";
import type {
  ScheduleAssignment,
  ScheduleIssue,
  SchedulePerson,
  ScheduleSession,
  ScheduleSnapshot,
  SavedScheduleView,
} from "./model";

export interface WorkspaceRecord {
  id: string;
  name?: string;
  status?: string;
  revision?: number;
  starts_on?: string;
  ends_on?: string;
}

interface WorkspaceList {
  workspaces?: WorkspaceRecord[];
}
interface PublicationList {
  publications?: Array<Record<string, unknown>>;
}

function stringValue(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function numberValue(value: unknown, fallback = 0): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function dateWindow(): { start: string; end: string } {
  const now = new Date();
  const start = new Date(
    Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()),
  );
  const end = new Date(start);
  end.setUTCDate(end.getUTCDate() + 42);
  return {
    start: start.toISOString().slice(0, 10),
    end: end.toISOString().slice(0, 10),
  };
}

function personFrom(value: unknown, id: string): SchedulePerson {
  const row =
    value && typeof value === "object"
      ? (value as Record<string, unknown>)
      : {};
  return {
    id,
    displayName: stringValue(row.display_name ?? row.name ?? row.label, id),
    rankId: stringValue(row.rank_id ?? row.category_id) || undefined,
    rankName: stringValue(row.rank_name ?? row.rank) || undefined,
    supervisorId:
      stringValue(row.supervisor_person_id ?? row.supervisor_id) || null,
    teamId: stringValue(row.team_id) || undefined,
    areaId: stringValue(row.area_id) || undefined,
  };
}

export function normalizeWindow(value: unknown): ScheduleSnapshot {
  const root =
    value && typeof value === "object"
      ? (value as Record<string, unknown>)
      : {};
  const nested = [root.schedule, root.snapshot, root.workspace].find(
    (item) => item && typeof item === "object",
  );
  const data =
    nested && typeof nested === "object"
      ? { ...root, ...(nested as Record<string, unknown>) }
      : root;
  const peopleMap =
    data.people && typeof data.people === "object"
      ? (data.people as Record<string, unknown>)
      : {};
  const people = Object.entries(peopleMap).map(([id, row]) =>
    personFrom(row, id),
  );
  const shifts = Array.isArray(data.shifts) ? data.shifts : [];
  const assignments: ScheduleAssignment[] = [];
  const sessions: ScheduleSession[] = shifts.map((shiftValue, index) => {
    const shift =
      shiftValue && typeof shiftValue === "object"
        ? (shiftValue as Record<string, unknown>)
        : {};
    const id = stringValue(shift.id, `shift-${index}`);
    const startsAt = stringValue(shift.start ?? shift.starts_at);
    const endsAt = stringValue(shift.end ?? shift.ends_at);
    const participants = Array.isArray(shift.participants)
      ? shift.participants
      : [];
    const assignmentIds: string[] = [];
    participants.forEach((participantValue, participantIndex) => {
      const participant =
        participantValue && typeof participantValue === "object"
          ? (participantValue as Record<string, unknown>)
          : {};
      const personId = stringValue(participant.person_id);
      if (!personId) return;
      const assignmentId = stringValue(
        participant.id,
        `${id}-assignment-${participantIndex}`,
      );
      assignmentIds.push(assignmentId);
      assignments.push({
        id: assignmentId,
        sessionId: id,
        personId,
        role:
          stringValue(participant.role_on_duty ?? participant.participation) ||
          undefined,
        absent: participant.absent === true,
      });
      if (!peopleMap[personId]) people.push(personFrom(participant, personId));
    });
    const typeSnapshot =
      shift.type_snapshot && typeof shift.type_snapshot === "object"
        ? (shift.type_snapshot as Record<string, unknown>)
        : {};
    const location =
      data.locations && typeof data.locations === "object"
        ? (data.locations as Record<string, unknown>)[
            stringValue(shift.location_id)
          ]
        : undefined;
    const locationRow =
      location && typeof location === "object"
        ? (location as Record<string, unknown>)
        : {};
    const day =
      startsAt.slice(0, 10) ||
      stringValue(shift.occurrence_on, stringValue(data.starts_on));
    const required = numberValue(
      (shift.staffing as Record<string, unknown> | undefined)?.required ??
        (shift.staffing as Record<string, unknown> | undefined)
          ?.places_required,
      participants.length,
    );
    return {
      id,
      startsAt,
      endsAt,
      day,
      dutyId: stringValue(shift.assignment_type_id, id),
      dutyName: stringValue(
        typeSnapshot.name ?? typeSnapshot.label ?? shift.name,
        id,
      ),
      areaId: stringValue(shift.location_id) || undefined,
      areaName: stringValue(locationRow.name ?? locationRow.code) || undefined,
      locationId: stringValue(shift.location_id) || undefined,
      locationName:
        stringValue(locationRow.name ?? locationRow.code) || undefined,
      required,
      status:
        shift.cancelled === true
          ? "closed"
          : participants.length >= required
            ? "filled"
            : "open",
      assignmentIds,
    };
  });
  const findings = Array.isArray(data.findings) ? data.findings : [];
  const issues: ScheduleIssue[] = findings.map((findingValue, index) => {
    const finding =
      findingValue && typeof findingValue === "object"
        ? (findingValue as Record<string, unknown>)
        : {};
    const severity = stringValue(finding.severity ?? finding.level, "info");
    return {
      id: stringValue(finding.id, `finding-${index}`),
      severity:
        severity === "error" || severity === "warning" ? severity : "info",
      code: stringValue(finding.code ?? finding.key, "finding"),
      message: stringValue(
        finding.message ?? finding.title,
        "Schedule finding",
      ),
      sessionId:
        stringValue(finding.shift_id ?? finding.session_id) || undefined,
      personId: stringValue(finding.person_id) || undefined,
    };
  });
  const coverage = Array.isArray(data.coverage) ? data.coverage : [];
  const required = coverage.reduce(
    (sum, row) => sum + numberValue((row as Record<string, unknown>)?.required),
    0,
  );
  const scheduled = coverage.reduce(
    (sum, row) =>
      sum + numberValue((row as Record<string, unknown>)?.scheduled),
    0,
  );
  return {
    revision: numberValue(data.current_input_revision ?? data.revision, 1),
    status: "published",
    people,
    sessions,
    assignments,
    issues,
    findingsNow: issues.length,
    coverageNow: required
      ? Math.round((scheduled / required) * 100)
      : sessions.length
        ? Math.round(
            (sessions.filter((session) => session.status === "filled").length /
              sessions.length) *
              100,
          )
        : 0,
  };
}

export async function recordSchedulePrint(snapshot: ScheduleSnapshot, view: string, workspace_id?: string) {
  const generation = getSessionGeneration();
  const definition = { view, workspace_id, revision: snapshot.revision, sessions: snapshot.sessions.map(s => s.id) };
  const bytes = new TextEncoder().encode(JSON.stringify(definition));
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  const receipt: ExportRecordInput = {
    collection: "schedule", format: "pdf", workspace_id, team: true,
    view_hash: Array.from(hash, b => b.toString(16).padStart(2, "0")).join(""),
    row_count: snapshot.sessions.length, truncated: false,
  };
  if (generation !== getSessionGeneration()) return false;
  await request<void>("/api/exports/record", {
    method: "POST", redirect: "error", body: JSON.stringify(receipt),
    headers: { "Content-Type": "application/json", "X-Export-Idempotency-Key": crypto.randomUUID() },
  }, 204);
  return generation === getSessionGeneration();
}

export function loadScheduleWindow(
  start: string,
  end: string,
  signal?: AbortSignal,
): Promise<unknown> {
  return request(
    `/api/schedule/sessions?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&include_colleagues=true`,
    { signal },
  );
}

export function loadWorkspaces(signal?: AbortSignal): Promise<WorkspaceList> {
  return request<WorkspaceList>("/api/workspaces", { signal });
}

export function loadWorkspace(
  workspaceId: string,
  signal?: AbortSignal,
): Promise<unknown> {
  return request(
    `/api/workspaces/${encodeURIComponent(workspaceId)}?view=schedule`,
    { signal },
  );
}

export function loadPlannerViews(
  signal?: AbortSignal,
): Promise<SavedScheduleView[]> {
  return request<SavedScheduleView[]>("/api/planner/views", { signal }).then(
    (value) => (Array.isArray(value) ? value : []),
  );
}

export function loadPublications(
  signal?: AbortSignal,
): Promise<PublicationList> {
  return request<PublicationList>("/api/publications", { signal });
}

export function useScheduleData(sessionProp?: Session, workspaceId?: string) {
  const sessionQuery = useQuery({
    queryKey: ["v2", "session"] as QueryKey,
    queryFn: ({ signal }) => bootstrapSession().then((value) => value),
    enabled: !sessionProp,
  });
  const session = sessionProp ?? sessionQuery.data;
  const scope = scopedKey(
    session?.orgId,
    session?.deptId,
    "schedule-workbench",
  );
  const window = dateWindow();
  const workspaces = useQuery({
    queryKey: [...scope, "workspaces"],
    queryFn: ({ signal }) => loadWorkspaces(signal),
    enabled: Boolean(session),
  });
  const activeId = workspaceId ?? workspaces.data?.workspaces?.[0]?.id;
  const schedule = useQuery({
    queryKey: [
      ...scope,
      "schedule",
      window.start,
      window.end,
      activeId ?? "published",
    ],
    queryFn: ({ signal }) =>
      activeId
        ? loadWorkspace(activeId, signal)
        : loadScheduleWindow(window.start, window.end, signal),
    enabled: Boolean(session),
  });
  const publishedSchedule = useQuery({
    queryKey: [...scope, "published-schedule", window.start, window.end],
    queryFn: ({ signal }) =>
      loadScheduleWindow(window.start, window.end, signal),
    enabled: Boolean(session) && !activeId,
  });
  const views = useQuery({
    queryKey: [...scope, "planner-views"],
    queryFn: ({ signal }) => loadPlannerViews(signal),
    enabled: Boolean(session),
  });
  const publications = useQuery({
    queryKey: [...scope, "publications"],
    queryFn: ({ signal }) => loadPublications(signal),
    enabled: Boolean(session),
  });
  const raw = schedule.data ?? publishedSchedule.data;
  return {
    session,
    snapshot: raw ? normalizeWindow(raw) : undefined,
    workspaces: workspaces.data?.workspaces ?? [],
    savedViews: views.data ?? [],
    publications: publications.data?.publications ?? [],
    isLoading:
      sessionQuery.isLoading ||
      workspaces.isLoading ||
      schedule.isLoading ||
      publishedSchedule.isLoading,
    error:
      sessionQuery.error ??
      workspaces.error ??
      schedule.error ??
      publishedSchedule.error,
    revision: numberValue(
      (raw as Record<string, unknown> | undefined)?.current_input_revision,
      1,
    ),
  };
}

export interface CommandInput {
  kind: string;
  targetId?: string;
  expectedRevision?: number;
  payload?: Record<string, unknown>;
}
export function sendScheduleCommand(
  input: CommandInput,
  invalidate: readonly unknown[][] = [],
) {
  return command(
    "/api/commands",
    {
      kind: input.kind,
      target_id: input.targetId,
      expected_revision: input.expectedRevision,
      payload: input.payload ?? {},
    },
    invalidate,
  );
}

export function isStaleRevision(error: unknown): boolean {
  const value = error as ApiError | undefined;
  return Boolean(
    value && (value.code === "STALE_REVISION" || value.status === 409),
  );
}
