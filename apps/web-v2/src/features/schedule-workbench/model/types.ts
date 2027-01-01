export type ScheduleViewId =
  | "week"
  | "day"
  | "month"
  | "year"
  | "people"
  | "coverage"
  | "list";
export type ScheduleStatus = "draft" | "published";
export type IssueSeverity = "info" | "warning" | "error";

export interface SchedulePerson {
  id: string;
  displayName: string;
  rankId?: string;
  rankName?: string;
  supervisorId?: string | null;
  teamId?: string;
  areaId?: string;
  unavailable?: boolean;
}

export interface ScheduleSession {
  id: string;
  startsAt: string;
  endsAt: string;
  day: string;
  dutyId: string;
  dutyName: string;
  areaId?: string;
  areaName?: string;
  locationId?: string;
  locationName?: string;
  required: number;
  status?: "open" | "filled" | "closed";
  assignmentIds: string[];
}

export interface ScheduleAssignment {
  id: string;
  sessionId: string;
  personId: string;
  role?: string;
  absent?: boolean;
  proposed?: boolean;
}

export interface ScheduleIssue {
  id: string;
  severity: IssueSeverity;
  code: string;
  message: string;
  sessionId?: string;
  personId?: string;
}

export interface ScheduleSnapshot {
  revision: number;
  status: ScheduleStatus;
  people: SchedulePerson[];
  sessions: ScheduleSession[];
  assignments: ScheduleAssignment[];
  issues?: ScheduleIssue[];
  findingsNow?: number;
  coverageNow?: number;
}

export interface DimensionProjection {
  rows: string[];
  columns: string[];
  groups: Map<string, string[]>;
  colors: Map<string, string>;
  filtered: string[];
}
