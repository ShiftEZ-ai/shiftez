import { useMemo, useState, type ComponentProps } from "react";
import { Bdi, Legend, StatusBadge } from "../../../ui/primitives";
import { SessionDetailsButton } from "../interactions/sessionDrawer";
import { rollupIssues } from "../model/issueRollup";
import { supervisorFirstTeamOrder } from "../model/editReducer";
import type {
  SavedScheduleView,
  ScheduleAssignment,
  SchedulePerson,
  ScheduleSession,
  ScheduleSnapshot,
  ScheduleViewId,
} from "../model";

export const VIEW_LABELS: Record<ScheduleViewId, string> = {
  week: "Week",
  day: "Day",
  month: "Month",
  year: "Year",
  people: "People × days",
  coverage: "Coverage",
  list: "List",
};

function time(value: string): string {
  return value ? value.slice(11, 16) : "—";
}
function dateLabel(day: string): string {
  return day
    ? new Intl.DateTimeFormat(undefined, {
        weekday: "short",
        month: "short",
        day: "numeric",
      }).format(new Date(`${day}T12:00:00Z`))
    : "Unknown day";
}
function peopleFor(
  session: ScheduleSession,
  assignments: readonly ScheduleAssignment[],
  people: readonly SchedulePerson[],
): SchedulePerson[] {
  const ids = new Set(
    assignments
      .filter((item) => item.sessionId === session.id && !item.absent)
      .map((item) => item.personId),
  );
  return people.filter((person) => ids.has(person.id));
}
function issueFor(snapshot: ScheduleSnapshot, session: ScheduleSession) {
  return (snapshot.issues ?? []).filter(
    (issue) => issue.sessionId === session.id,
  );
}

export function ViewTabs({
  active,
  onChange,
  saved = [],
}: {
  active: ScheduleViewId;
  onChange: (view: ScheduleViewId) => void;
  saved?: readonly SavedScheduleView[];
}) {
  const tabs = Object.keys(VIEW_LABELS) as ScheduleViewId[];
  return (
    <div className="space-y-2">
      <div
        role="tablist"
        aria-label="Schedule layouts"
        className="flex flex-wrap gap-1 border-b border-line"
      >
        {tabs.map((view, index) => (
          <button
            key={view}
            id={`schedule-tab-${view}`}
            type="button"
            role="tab"
            aria-selected={view === active}
            tabIndex={view === active ? 0 : -1}
            className="rounded-control px-3 py-2 text-sm hover:bg-subtle"
            onClick={() => onChange(view)}
            onKeyDown={(event) => {
              const next =
                event.key === "ArrowRight"
                  ? tabs[(index + 1) % tabs.length]
                  : event.key === "ArrowLeft"
                    ? tabs[(index - 1 + tabs.length) % tabs.length]
                    : undefined;
              if (next) {
                event.preventDefault();
                onChange(next);
                document.getElementById(`schedule-tab-${next}`)?.focus();
              }
            }}
          >
            {VIEW_LABELS[view]}
          </button>
        ))}
      </div>
      {saved.length > 0 ? (
        <div className="flex flex-wrap gap-1" aria-label="Saved schedule views">
          {saved.map((item) => (
            <button
              key={item.id}
              type="button"
              className="v2-button"
              onClick={() => onChange(item.view)}
            >
              {item.name}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function SessionCard({
  session,
  snapshot,
  onSelect,
}: {
  session: ScheduleSession;
  snapshot: ScheduleSnapshot;
  onSelect?: (id: string) => void;
}) {
  const assigned = peopleFor(session, snapshot.assignments, snapshot.people);
  return (
    <button
      type="button"
      className="rounded-control border border-line p-3 text-left hover:bg-subtle"
      onClick={() => onSelect?.(session.id)}
    >
      <span className="block font-medium">
        <Bdi>{session.dutyName}</Bdi>
      </span>
      <span className="block text-xs text-muted">
        {time(session.startsAt)}–{time(session.endsAt)} ·{" "}
        <Bdi>
          {session.areaName ?? session.locationName ?? "Unspecified area"}
        </Bdi>
      </span>
      <span className="mt-1 block text-xs">
        {assigned.length}/{session.required} filled
      </span>
      {assigned.length > 0 ? (
        <span className="mt-1 block text-xs text-muted">
          {assigned.map((person) => (
            <Bdi key={person.id}>{person.displayName} </Bdi>
          ))}
        </span>
      ) : null}
    </button>
  );
}

function WeekView({ snapshot, onSelect }: GridProps) {
  const days = [
    ...new Set(snapshot.sessions.map((session) => session.day)),
  ].sort();
  return (
    <div
      className="grid gap-2 md:grid-cols-2 xl:grid-cols-7"
      data-layout="week"
    >
      {days.map((day) => {
        const sessions = snapshot.sessions.filter(
          (session) => session.day === day,
        );
        const filled = sessions.filter(
          (session) => session.status === "filled",
        ).length;
        return (
          <section
            key={day}
            className="rounded-panel border border-line bg-surface p-2"
          >
            <header className="mb-2 border-b border-line pb-2">
              <h3 className="font-semibold">{dateLabel(day)}</h3>
              <p className="text-xs text-muted">
                {filled}/{sessions.length} covered
              </p>
            </header>
            <div className="space-y-2">
              {sessions.map((session) => (
                <SessionCard
                  key={session.id}
                  session={session}
                  snapshot={snapshot}
                  onSelect={onSelect}
                />
              ))}
            </div>
          </section>
        );
      })}
      {days.length === 0 ? (
        <p className="p-4 text-sm text-muted">No sessions in this week.</p>
      ) : null}
    </div>
  );
}

function DayView({ snapshot, onSelect }: GridProps) {
  const sessions = [...snapshot.sessions].sort((a, b) =>
    a.startsAt.localeCompare(b.startsAt),
  );
  return (
    <div className="space-y-2" data-layout="day">
      <h3 className="font-semibold">Daily timeline</h3>
      {sessions.map((session) => (
        <article
          key={session.id}
          className="flex gap-3 rounded-panel border border-line bg-surface p-3"
        >
          <time className="w-24 shrink-0 text-sm font-medium">
            {time(session.startsAt)}–{time(session.endsAt)}
          </time>
          <div className="min-w-0 flex-1">
            <h4 className="font-medium">
              <Bdi>{session.dutyName}</Bdi>
            </h4>
            <p className="text-xs text-muted">
              <Bdi>
                {session.areaName ?? session.locationName ?? "Unspecified area"}
              </Bdi>
            </p>
            <p className="mt-1 text-xs">
              {peopleFor(session, snapshot.assignments, snapshot.people).map(
                (person) => (
                  <Bdi key={person.id}>{person.displayName} </Bdi>
                ),
              )}
            </p>
          </div>
          <button
            type="button"
            className="v2-button"
            onClick={() => onSelect?.(session.id)}
          >
            Open
          </button>
        </article>
      ))}
    </div>
  );
}

function MonthView({ snapshot, onSelect }: GridProps) {
  const days = [
    ...new Set(snapshot.sessions.map((session) => session.day)),
  ].sort();
  const issues = snapshot.issues ?? [];
  return (
    <div className="grid grid-cols-2 gap-2 md:grid-cols-7" data-layout="month">
      {days.map((day) => {
        const sessions = snapshot.sessions.filter(
          (session) => session.day === day,
        );
        const visible = sessions.slice(0, 3);
        const hiddenSessions = sessions.slice(3);
        const rolled = rollupIssues(
          issues.filter((issue) =>
            hiddenSessions.some((session) => session.id === issue.sessionId),
          ),
          0,
        );
        return (
          <section
            key={day}
            className="min-h-28 rounded-panel border border-line bg-surface p-2"
          >
            <h3 className="text-sm font-semibold">{dateLabel(day)}</h3>
            <div className="mt-2 space-y-1">
              {visible.map((session) => (
                <button
                  key={session.id}
                  type="button"
                  className="block w-full truncate rounded-control bg-subtle px-2 py-1 text-left text-xs"
                  onClick={() => onSelect?.(session.id)}
                >
                  <Bdi>{session.dutyName}</Bdi>
                </button>
              ))}
              {hiddenSessions.length > 0 ? (
                <span
                  className={`block rounded-control px-2 py-1 text-xs schedule-issue-${rolled.carryIssues ?? "info"}`}
                >
                  +{hiddenSessions.length} {rolled.carryIssues ?? "info"}
                </span>
              ) : null}
            </div>
          </section>
        );
      })}
    </div>
  );
}

function YearView({ snapshot }: GridProps) {
  const year =
    snapshot.sessions[0]?.day.slice(0, 4) ??
    String(new Date().getUTCFullYear());
  const months = Array.from({ length: 12 }, (_, index) => {
    const month = `${year}-${String(index + 1).padStart(2, "0")}`;
    return [
      month,
      snapshot.sessions.filter((session) => session.day.startsWith(month)),
    ] as const;
  });
  return (
    <div
      className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3"
      data-layout="year"
    >
      {months.map(([month, sessions]) => (
        <section
          key={month}
          className="rounded-panel border border-line bg-surface p-3"
        >
          <h3 className="font-semibold">
            {new Intl.DateTimeFormat(undefined, {
              month: "long",
              year: "numeric",
            }).format(new Date(`${month}-15T12:00:00Z`))}
          </h3>
          <p className="mt-2 text-sm">{sessions.length} sessions</p>
          <p className="text-xs text-muted">
            {
              (snapshot.issues ?? []).filter((issue) =>
                sessions.some((session) => session.id === issue.sessionId),
              ).length
            }{" "}
            open issues
          </p>
        </section>
      ))}
    </div>
  );
}

function PeopleView({ snapshot, onSelect }: GridProps) {
  const people = supervisorFirstTeamOrder(snapshot.people);
  const days = [
    ...new Set(snapshot.sessions.map((session) => session.day)),
  ].sort();
  return (
    <div className="overflow-auto" data-layout="people">
      <table className="w-full min-w-max border-collapse text-sm">
        <thead>
          <tr>
            <th className="border border-line p-2 text-left">Person</th>
            {days.map((day) => (
              <th key={day} className="border border-line p-2 text-left">
                {dateLabel(day)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {people.map((person) => (
            <PeopleRow
              key={person.id}
              person={person}
              days={days}
              snapshot={snapshot}
              onSelect={onSelect}
            />
          ))}
        </tbody>
      </table>
    </div>
  );
}
function PeopleRow({
  person,
  days,
  snapshot,
  onSelect,
}: {
  person: SchedulePerson;
  days: string[];
  snapshot: ScheduleSnapshot;
  onSelect?: (id: string) => void;
}) {
  const [focus, setFocus] = useState(0);
  return (
    <tr>
      <th scope="row" className="border border-line p-2 text-left">
        <Bdi>{person.displayName}</Bdi>
      </th>
      {days.map((day, index) => {
        const sessions = snapshot.sessions.filter(
          (session) =>
            session.day === day &&
            snapshot.assignments.some(
              (assignment) =>
                assignment.sessionId === session.id &&
                assignment.personId === person.id,
            ),
        );
        return (
          <td key={day} className="border border-line p-2 align-top">
            <button
              type="button"
              className="min-w-12 rounded-control p-1 text-left focus:outline-none"
              tabIndex={index === focus ? 0 : -1}
              onFocus={() => setFocus(index)}
              onKeyDown={(event) => {
                const next =
                  event.key === "ArrowRight"
                    ? Math.min(days.length - 1, index + 1)
                    : event.key === "ArrowLeft"
                      ? Math.max(0, index - 1)
                      : undefined;
                if (next !== undefined) {
                  event.preventDefault();
                  setFocus(next);
                  const element =
                    event.currentTarget.parentElement?.parentElement?.querySelectorAll(
                      "td button",
                    )[next] as HTMLElement | undefined;
                  element?.focus();
                }
              }}
              onClick={() => sessions[0] && onSelect?.(sessions[0].id)}
            >
              {sessions.length
                ? sessions.map((session) => (
                    <Bdi key={session.id}>{session.dutyName} </Bdi>
                  ))
                : "—"}
            </button>
          </td>
        );
      })}
    </tr>
  );
}

function CoverageView({ snapshot }: GridProps) {
  const days = [
    ...new Set(snapshot.sessions.map((session) => session.day)),
  ].sort();
  const duties = [
    ...new Set(snapshot.sessions.map((session) => session.dutyName)),
  ].sort();
  return (
    <div className="overflow-auto" data-layout="coverage">
      <table className="w-full min-w-max border-collapse text-sm">
        <thead>
          <tr>
            <th className="border border-line p-2 text-left">Duty</th>
            {days.map((day) => (
              <th key={day} className="border border-line p-2 text-left">
                {dateLabel(day)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {duties.map((duty) => (
            <tr key={duty}>
              <th className="border border-line p-2 text-left">
                <Bdi>{duty}</Bdi>
              </th>
              {days.map((day) => {
                const session = snapshot.sessions.find(
                  (item) => item.day === day && item.dutyName === duty,
                );
                if (!session)
                  return (
                    <td key={day} className="border border-line p-2">
                      —
                    </td>
                  );
                const filled = session.assignmentIds.length;
                return (
                  <td key={day} className="border border-line p-2">
                    <span
                      className={
                        filled < session.required
                          ? "rounded-control bg-subtle px-2 py-1 text-xs"
                          : "text-xs"
                      }
                    >
                      {filled}/{session.required}
                      {filled < session.required ? " open" : ""}
                    </span>
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ListView({ snapshot, onSelect }: GridProps) {
  const [ascending, setAscending] = useState(true);
  const sessions = [...snapshot.sessions].sort((a, b) =>
    ascending
      ? a.startsAt.localeCompare(b.startsAt)
      : b.startsAt.localeCompare(a.startsAt),
  );
  return (
    <div className="overflow-auto" data-layout="list">
      <table className="w-full min-w-max border-collapse text-sm">
        <thead>
          <tr>
            {[
              ["Day", () => setAscending((value) => !value)],
              ["Time", () => setAscending((value) => !value)],
              ["Duty", () => setAscending((value) => !value)],
              ["Location", () => undefined],
              ["People", () => undefined],
              ["Status", () => undefined],
              ["Details", () => undefined],
            ].map(([label, action]) => (
              <th
                key={label as string}
                className="border border-line p-2 text-left"
              >
                <button type="button" onClick={action as () => void}>
                  {label as string}
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {sessions.map((session) => (
            <tr key={session.id}>
              <td className="border border-line p-2">
                {dateLabel(session.day)}
              </td>
              <td className="border border-line p-2">
                {time(session.startsAt)}–{time(session.endsAt)}
              </td>
              <td className="border border-line p-2">
                <Bdi>{session.dutyName}</Bdi>
              </td>
              <td className="border border-line p-2">
                <Bdi>{session.locationName ?? session.areaName ?? "—"}</Bdi>
              </td>
              <td className="border border-line p-2">
                {peopleFor(session, snapshot.assignments, snapshot.people).map(
                  (person) => (
                    <Bdi key={person.id}>{person.displayName} </Bdi>
                  ),
                )}
              </td>
              <td className="border border-line p-2">
                <StatusBadge
                  status={session.status === "filled" ? "ok" : "warn"}
                >
                  {session.status ?? "open"}
                </StatusBadge>
              </td>
              <td className="border border-line p-2">
                <SessionDetailsButton sessionId={session.id} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ScheduleGrid({
  snapshot,
  view,
  onSelect,
}: {
  snapshot: ScheduleSnapshot;
  view: ScheduleViewId;
  onSelect?: (sessionId: string) => void;
}) {
  const content = {
    week: <WeekView snapshot={snapshot} onSelect={onSelect} />,
    day: <DayView snapshot={snapshot} onSelect={onSelect} />,
    month: <MonthView snapshot={snapshot} onSelect={onSelect} />,
    year: <YearView snapshot={snapshot} onSelect={onSelect} />,
    people: <PeopleView snapshot={snapshot} onSelect={onSelect} />,
    coverage: <CoverageView snapshot={snapshot} onSelect={onSelect} />,
    list: <ListView snapshot={snapshot} onSelect={onSelect} />,
  }[view];
  return (
    <div className="mt-3 rounded-panel border border-line bg-surface p-3">
      <div className="mb-3 flex items-center justify-between">
        <div>
          <h2 className="font-semibold">{VIEW_LABELS[view]}</h2>
          <p className="text-xs text-muted">
            {snapshot.sessions.length} sessions
          </p>
        </div>
        <StatusBadge status={snapshot.status === "published" ? "ok" : "warn"}>
          {snapshot.status}
        </StatusBadge>
      </div>
      <Legend items={[]} />
      {content}
    </div>
  );
}

type GridProps = Omit<ComponentProps<typeof ScheduleGrid>, "view">;
export {
  WeekView,
  DayView,
  MonthView,
  YearView,
  PeopleView,
  CoverageView,
  ListView,
};
