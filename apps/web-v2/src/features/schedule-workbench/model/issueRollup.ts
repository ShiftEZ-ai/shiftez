import type { IssueSeverity, ScheduleIssue } from "./types";
export const SEVERITY_ORDER: Record<IssueSeverity, number> = {
  info: 0,
  warning: 1,
  error: 2,
};
export function worstSeverity(
  issues: readonly ScheduleIssue[],
): IssueSeverity | null {
  return issues.length
    ? issues.reduce(
        (worst, issue) =>
          SEVERITY_ORDER[issue.severity] > SEVERITY_ORDER[worst]
            ? issue.severity
            : worst,
        issues[0].severity,
      )
    : null;
}
export interface IssueRollup {
  visible: ScheduleIssue[];
  hidden: ScheduleIssue[];
  overflow: number;
  carryIssues: IssueSeverity | null;
}
export function rollupIssues(
  issues: readonly ScheduleIssue[],
  visibleCount = 3,
): IssueRollup {
  const visible = [...issues].slice(0, visibleCount);
  const hidden = [...issues].slice(visibleCount);
  return {
    visible,
    hidden,
    overflow: hidden.length,
    carryIssues: worstSeverity(hidden),
  };
}
