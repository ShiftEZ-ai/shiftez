import { describe, expect, it } from "vitest";
import {
  beginRecheck,
  canShowGreenBadge,
  completeRecheck,
  fresh,
  freshnessLabel,
} from "./freshnessGuard";
import { rollupIssues } from "./issueRollup";
import {
  actionForRevisionRefusal,
  buildPrintData,
  canDropMoveTarget,
  supervisorFirstTeamOrder,
} from "./editReducer";
import { createViewStore, viewFromUrl, viewUrl } from "./viewStore";
import { solverStatusLabel } from "../workflows/autoSchedule";

describe("schedule workbench clinical model", () => {
  it("hides an old green badge while a changed session is rechecking", () => {
    const checked = fresh(0, 100);
    expect(canShowGreenBadge(checked)).toBe(true);
    const checking = beginRecheck(checked);
    expect(freshnessLabel(checking)).toBe("checking");
    expect(canShowGreenBadge(checking)).toBe(false);
    expect(completeRecheck(checking, 0, 100)).toEqual(fresh(0, 100));
  });
  it("carries the worst hidden issue severity on +N", () => {
    const rolled = rollupIssues(
      [
        { id: "1", severity: "warning", code: "a", message: "a" },
        { id: "2", severity: "error", code: "b", message: "b" },
        { id: "3", severity: "info", code: "c", message: "c" },
      ],
      1,
    );
    expect(rolled.overflow).toBe(2);
    expect(rolled.carryIssues).toBe("error");
  });
  it("preserves solver status verbatim so FEASIBLE cannot become OPTIMAL", () => {
    expect(solverStatusLabel("FEASIBLE")).toBe("FEASIBLE");
    expect(solverStatusLabel("OPTIMAL")).toBe("OPTIMAL");
  });
  it("orders supervisors before their team", () => {
    const ordered = supervisorFirstTeamOrder([
      { id: "t", displayName: "Trainee", supervisorId: "s" },
      { id: "s", displayName: "Supervisor", supervisorId: null },
    ]);
    expect(ordered.map((person) => person.id)).toEqual(["s", "t"]);
  });
  it("rejects a closed, full, unavailable, or duplicate move target", () => {
    const sessions = [
      {
        id: "open",
        startsAt: "",
        endsAt: "",
        day: "",
        dutyId: "",
        dutyName: "",
        required: 1,
        assignmentIds: [],
      },
      {
        id: "closed",
        startsAt: "",
        endsAt: "",
        day: "",
        dutyId: "",
        dutyName: "",
        required: 1,
        assignmentIds: [],
        status: "closed" as const,
      },
    ];
    expect(canDropMoveTarget("p", "open", sessions, [])).toBe(true);
    expect(canDropMoveTarget("p", "closed", sessions, [])).toBe(false);
    expect(canDropMoveTarget("p", "open", sessions, [], ["p"])).toBe(false);
    expect(
      canDropMoveTarget("p", "open", sessions, [
        { id: "a", sessionId: "open", personId: "p" },
      ]),
    ).toBe(false);
  });
  it("keeps URL look compatibility and view state", () => {
    expect(viewFromUrl("?look=coverage")).toBe("coverage");
    expect(viewFromUrl("?look=unknown")).toBeUndefined();
    expect(viewUrl("?foo=bar", "people")).toContain("look=people");
    expect(createViewStore({ active: "month" }).active).toBe("month");
  });
  it("turns a 409 stale revision into a blocking edit action", () => {
    expect(
      actionForRevisionRefusal({ status: 409, message: "Changed" }),
    ).toEqual({ type: "stale", message: "Changed" });
    expect(actionForRevisionRefusal({ code: "STALE_REVISION" })?.type).toBe(
      "stale",
    );
    expect(actionForRevisionRefusal({ status: 422 })).toBeUndefined();
  });
  it("builds deterministic print rows without absent assignments", () => {
    const result = buildPrintData(
      "Rota",
      "Week 1",
      "Draft, not published",
      [
        {
          id: "s",
          startsAt: "",
          endsAt: "",
          day: "2026-12-30",
          dutyId: "d",
          dutyName: "Clinic",
          required: 2,
          assignmentIds: [],
        },
      ],
      [
        { id: "a", sessionId: "s", personId: "p" },
        { id: "b", sessionId: "s", personId: "q", absent: true },
      ],
      [
        { id: "p", displayName: "Pat" },
        { id: "q", displayName: "Quinn" },
      ],
    );
    expect(result.sessions[0]).toMatchObject({
      people: ["Pat"],
      filled: 1,
      required: 2,
    });
  });
});
