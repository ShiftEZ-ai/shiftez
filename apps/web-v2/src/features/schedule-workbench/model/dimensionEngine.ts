import type {
  DimensionProjection,
  ScheduleAssignment,
  SchedulePerson,
  ScheduleSession,
} from "./types";

export type Dimension = "person" | "rank" | "area" | "duty" | "day" | "status";
export const TOKEN_HUES = [
  "coral",
  "amber",
  "teal",
  "sky",
  "indigo",
  "violet",
  "pink",
  "slate",
] as const;
export type TokenHue = (typeof TOKEN_HUES)[number];
const hueFor = (dimension: Dimension, id: string): TokenHue => {
  const table: Record<Dimension, TokenHue[]> = {
    rank: ["coral", "amber", "teal", "sky", "indigo", "violet"],
    area: ["sky", "teal", "indigo", "violet", "amber"],
    duty: [...TOKEN_HUES],
    person: ["slate"],
    day: ["slate"],
    status: ["teal", "amber", "coral"],
  };
  const values = table[dimension] ?? ["slate"];
  const index =
    [...id].reduce((sum, character) => sum + character.codePointAt(0)!, 0) %
    values.length;
  return values[index];
};

export interface DimensionInput {
  people: readonly SchedulePerson[];
  sessions: readonly ScheduleSession[];
  assignments: readonly ScheduleAssignment[];
  rowBy: Dimension;
  columnBy: Dimension;
  groupBy?: Dimension;
  colorBy?: Dimension;
  query?: string;
}

function labelFor(
  dimension: Dimension,
  id: string,
  people: Map<string, SchedulePerson>,
  sessions: Map<string, ScheduleSession>,
): string {
  if (dimension === "person") return people.get(id)?.displayName ?? id;
  if (dimension === "duty") return sessions.get(id)?.dutyName ?? id;
  if (dimension === "area") return sessions.get(id)?.areaName ?? id;
  if (dimension === "day") return id;
  return id;
}

function valuesFor(dimension: Dimension, input: DimensionInput): string[] {
  const people = input.people
    .map((person) =>
      dimension === "person"
        ? person.id
        : dimension === "rank"
          ? person.rankId
          : dimension === "area"
            ? person.areaId
            : undefined,
    )
    .filter((id): id is string => Boolean(id));
  const sessions = input.sessions
    .map((session) =>
      dimension === "duty"
        ? session.dutyId
        : dimension === "area"
          ? session.areaId
          : dimension === "day"
            ? session.day
            : dimension === "status"
              ? (session.status ?? "open")
              : undefined,
    )
    .filter((id): id is string => Boolean(id));
  return [...new Set([...people, ...sessions])];
}

export function projectDimensions(input: DimensionInput): DimensionProjection {
  const people = new Map(input.people.map((item) => [item.id, item]));
  const sessions = new Map(input.sessions.map((item) => [item.id, item]));
  const search = input.query?.trim().toLocaleLowerCase() ?? "";
  const rows = valuesFor(input.rowBy, input).filter(
    (id) =>
      !search ||
      labelFor(input.rowBy, id, people, sessions)
        .toLocaleLowerCase()
        .includes(search),
  );
  const columns = valuesFor(input.columnBy, input);
  const groups = new Map<string, string[]>();
  if (input.groupBy)
    valuesFor(input.groupBy, input).forEach((id) =>
      groups.set(
        id,
        rows.filter(
          (row) =>
            row === id ||
            input.assignments.some(
              (a) =>
                a.personId === row &&
                (input.groupBy === "person" || a.sessionId === id),
            ),
        ),
      ),
    );
  const colors = new Map<string, string>();
  if (input.colorBy)
    valuesFor(input.colorBy, input).forEach((id) =>
      colors.set(id, hueFor(input.colorBy!, id)),
    );
  return { rows, columns, groups, colors, filtered: rows };
}

export function tokenClass(hue: string): string {
  return `schedule-hue-${hue}`;
}
