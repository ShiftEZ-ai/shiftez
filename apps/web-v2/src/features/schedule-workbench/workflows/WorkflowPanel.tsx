import { useEffect, useState } from "react";
import { Button, StatusBadge } from "../../../ui/primitives";
import {
  beginRecheck,
  canShowGreenBadge,
  fresh,
  freshnessLabel,
  type ScheduleIssue,
  type ScheduleSnapshot,
} from "../model";
import { solverStatusLabel, type SolverStatus } from "./autoSchedule";
import { issueTarget } from "./issues";

export function FreshnessBadge({
  snapshot,
  onEdit,
  editSignal = 0,
}: {
  snapshot: ScheduleSnapshot;
  onEdit?: () => void;
  editSignal?: number;
}) {
  const [state, setState] = useState(() =>
    fresh(snapshot.findingsNow ?? null, snapshot.coverageNow ?? null),
  );
  useEffect(() => {
    setState((current) =>
      current.waitMark
        ? current
        : fresh(snapshot.findingsNow ?? null, snapshot.coverageNow ?? null),
    );
  }, [snapshot.findingsNow, snapshot.coverageNow]);
  useEffect(() => {
    if (editSignal > 0) setState((current) => beginRecheck(current));
  }, [editSignal]);
  const label = freshnessLabel(state);
  const startRecheck = () => {
    setState((current) => beginRecheck(current));
    onEdit?.();
  };
  return (
    <button
      type="button"
      className="min-h-11 rounded-control px-2"
      aria-label={label}
      onClick={startRecheck}
    >
      <StatusBadge
        status={
          canShowGreenBadge(state)
            ? "ok"
            : label === "checking"
              ? "info"
              : "warn"
        }
      >
        {label === "checking"
          ? "Checking…"
          : label === "checked"
            ? "Checked"
            : label === "out-of-date"
              ? "Check out of date"
              : "Not checked"}
      </StatusBadge>
    </button>
  );
}

export function IssueList({ issues }: { issues: ScheduleIssue[] }) {
  return (
    <section
      aria-labelledby="issues-title"
      className="rounded-panel border border-line bg-surface p-3"
    >
      <h2 id="issues-title" className="font-semibold">
        Fix list
      </h2>
      <ul className="mt-2 space-y-1">
        {issues.map((issue) => (
          <li key={issue.id}>
            <a
              className="block rounded-control p-2 hover:bg-subtle"
              href={issueTarget(issue)}
            >
              <StatusBadge
                status={
                  issue.severity === "error"
                    ? "err"
                    : issue.severity === "warning"
                      ? "warn"
                      : "info"
                }
              >
                {issue.severity}
              </StatusBadge>
              <span className="ml-2">{issue.message}</span>
            </a>
          </li>
        ))}
      </ul>
      {issues.length === 0 ? (
        <p className="mt-2 text-sm text-muted">No open issues.</p>
      ) : null}
    </section>
  );
}

export function SolverReceipt({ status }: { status: SolverStatus }) {
  return (
    <div
      role="status"
      className="rounded-panel border border-line bg-surface p-3"
    >
      <span className="font-medium">Auto-schedule result</span>
      <span className="ml-2">
        <StatusBadge
          status={
            status === "OPTIMAL" ? "ok" : status === "FEASIBLE" ? "warn" : "err"
          }
        >
          {solverStatusLabel(status)}
        </StatusBadge>
      </span>
      {status === "FEASIBLE" ? (
        <p className="mt-1 text-xs text-muted">
          A feasible solution was found. It is not optimal.
        </p>
      ) : null}
    </div>
  );
}

export type DraftAction = "new" | "fork" | "share" | "archive";
export function DraftActions({
  onAction,
  canWrite = true,
  canArchive = canWrite,
  disabledWhy = "You do not have permission to change this draft.",
}: {
  onAction?: (action: DraftAction) => void;
  canWrite?: boolean;
  canArchive?: boolean;
  disabledWhy?: string;
}) {
  return (
    <div className="flex flex-wrap gap-2">
      <Button
        disabled={!canWrite}
        disabledWhy={disabledWhy}
        onClick={() => onAction?.("new")}
      >
        New draft
      </Button>
      <Button
        disabled={!canWrite}
        disabledWhy={disabledWhy}
        variant="secondary"
        onClick={() => onAction?.("fork")}
      >
        Fork
      </Button>
      <Button
        disabled={!canWrite}
        disabledWhy={disabledWhy}
        variant="secondary"
        onClick={() => onAction?.("share")}
      >
        Share
      </Button>
      <Button
        disabled={!canArchive}
        disabledWhy={
          canArchive
            ? disabledWhy
            : "You do not have workspace.archive permission."
        }
        variant="secondary"
        onClick={() => onAction?.("archive")}
      >
        Archive
      </Button>
    </div>
  );
}
