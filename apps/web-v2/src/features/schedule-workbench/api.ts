import { useInfiniteQuery, useQuery, type QueryKey } from "@tanstack/react-query";
import type { ApiPath } from "../../contracts/openapi";
import type { PublicationPage } from "../../contracts/types";
import { command, request, type ApiError } from "../../core/api/client";
import { bootstrapSession, can, type Session } from "../../core/auth/session";
import { queryClient, scopedKey } from "../../core/query/client";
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
  archived_at?: string | null;
  revision?: number;
  starts_on?: string;
  ends_on?: string;
}

interface WorkspaceList {
  workspaces: WorkspaceRecord[];
  has_more: boolean;
  offset: number;
}

export function isDraft(status: unknown) {
  return status === "draft" || status === "submitted" || status === "approved";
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
    status: isDraft(data.status) ? "draft" : "published",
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

export function useWorkspaces(session?: Session) {
  return useInfiniteQuery({
    queryKey: scopedKey(session?.orgId, session?.deptId, "schedule-workbench", session?.id, "workspaces"),
    enabled: can(session, "planning.read"),
    initialPageParam: 0,
    queryFn: ({ signal, pageParam }) =>
      request<WorkspaceList>(pageParam ? `/api/workspaces?offset=${pageParam}` : "/api/workspaces", { signal }),
    getNextPageParam: (page) =>
      page.has_more && page.workspaces.length ? page.offset + page.workspaces.length : undefined,
  });
}

const workspaceKey = (session: Session | undefined, id: string) =>
  scopedKey(session?.orgId, session?.deptId, "schedule-workbench", session?.id, "schedule", id);

export async function refreshDraft(session: Session, id: string, signal: AbortSignal) {
  const queryKey = workspaceKey(session, id);
  await queryClient.cancelQueries({ queryKey });
  signal.throwIfAborted();
  void queryClient.invalidateQueries({
    queryKey: scopedKey(session.orgId, session.deptId, "schedule-workbench", session.id, "workspaces"),
  });
  const data = await loadWorkspace(id, signal) as { workspace?: WorkspaceRecord };
  signal.throwIfAborted();
  const row = data?.workspace;
  if (row?.id !== id || typeof row.revision !== "number") throw new Error("Invalid workspace response");
  queryClient.setQueryData(queryKey, data);
  return row.revision;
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

export function loadPublications(signal: AbortSignal, before: number | null) {
  const path = "/api/publications" satisfies ApiPath;
  return request<PublicationPage>(before ? `${path}?before_sequence=${before}` : path, { signal });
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
    session?.id,
  );
  const window = dateWindow();
  const workspaces = useWorkspaces(session);
  const firstPage = can(session, "planning.read") ? workspaces.data?.pages[0]?.workspaces ?? [] : [];
  const activeId = workspaceId ?? firstPage[0]?.id;
  const schedule = useQuery({
    queryKey: activeId ? workspaceKey(session, activeId) : [...scope, "schedule", window.start, window.end, "published"],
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
  const raw = schedule.data ?? publishedSchedule.data;
  return {
    session,
    snapshot: raw ? normalizeWindow(raw) : undefined,
    workspaces: firstPage,
    savedViews: views.data ?? [],
    isLoading:
      sessionQuery.isLoading ||
      workspaces.isLoading ||
      schedule.isLoading ||
      publishedSchedule.isLoading,
    error:
      sessionQuery.error ??
      (workspaces.data ? null : workspaces.error) ??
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
