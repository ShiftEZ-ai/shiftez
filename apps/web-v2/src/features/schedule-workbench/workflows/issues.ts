import type { ScheduleIssue } from "../model";
export const issueListPath = "/schedule/issues";
export function issueTarget(issue: ScheduleIssue): string {
  return issue.sessionId
    ? `#session-${issue.sessionId}`
    : issue.personId
      ? `#person-${issue.personId}`
      : "#schedule-grid";
}
