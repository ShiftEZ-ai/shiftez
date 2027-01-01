import { describe, expect, it, vi } from "vitest";
import { normalizeWindow, recordSchedulePrint } from "./api";
import { ScheduleGrid } from "./views/ScheduleGrid";
import { FreshnessBadge, SolverReceipt } from "./workflows/WorkflowPanel";
import { beginRecheck, canShowGreenBadge, fresh } from "./model/freshnessGuard";

describe("schedule workbench live contracts", () => {
  const window = {
    current_input_revision: 7,
    people: {
      supervisor: { display_name: "Supervisor", rank_name: "Supervisor" },
      trainee: { display_name: "Trainee", supervisor_person_id: "supervisor" },
    },
    shifts: [
      {
        id: "shift-1",
        start: "2026-12-30T08:00:00Z",
        end: "2026-12-30T12:00:00Z",
        assignment_type_id: "clinic",
        type_snapshot: { name: "Clinic" },
        location_id: "room",
        participants: [{ id: "assignment-1", person_id: "supervisor" }],
      },
      {
        id: "shift-2",
        start: "2026-12-31T08:00:00Z",
        end: "2026-12-31T12:00:00Z",
        assignment_type_id: "clinic",
        type_snapshot: { name: "Clinic" },
        location_id: "room",
        participants: [],
      },
      {
        id: "shift-3",
        start: "2026-12-31T13:00:00Z",
        end: "2026-12-31T16:00:00Z",
        assignment_type_id: "ward",
        type_snapshot: { name: "Ward" },
        location_id: "room",
        participants: [],
      },
      {
        id: "shift-4",
        start: "2026-12-31T17:00:00Z",
        end: "2026-12-31T19:00:00Z",
        assignment_type_id: "on-call",
        type_snapshot: { name: "On call" },
        location_id: "room",
        participants: [],
      },
    ],
    findings: [
      {
        id: "finding-1",
        severity: "warning",
        message: "Open",
        shift_id: "shift-3",
      },
    ],
  };
  it("requires a redacted receipt before printing the current view", async () => {
    const send = vi.fn().mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(new Response(null, { status: 403 }))
      .mockResolvedValueOnce(new Response("<html>Sign in</html>", { headers: { "Content-Type": "text/html" } }))
      .mockResolvedValueOnce(Object.defineProperty(new Response(null, { status: 204 }), "redirected", { value: true }));
    vi.stubGlobal("fetch", send);
    try {
      const snapshot = normalizeWindow(window);
      expect(await recordSchedulePrint(snapshot, "week", "draft")).toBe(true);
      const [path, init] = send.mock.calls[0];
      expect(path).toBe("/api/exports/record");
      expect(JSON.parse(init.body)).toEqual({ collection: "schedule", format: "pdf", workspace_id: "draft",
        team: true, row_count: 4, truncated: false, view_hash: expect.stringMatching(/^[a-f0-9]{64}$/) });
      await expect(recordSchedulePrint(snapshot, "week", "draft")).rejects.toMatchObject({status: 403});
      for (const status of [200, 204]) {
        await expect(recordSchedulePrint(snapshot, "week", "draft")).rejects.toMatchObject({status, code: "UNEXPECTED_RESPONSE"});
      }
    } finally {
      vi.unstubAllGlobals();
    }
  });
  it("normalizes live schedule payloads without demo people", () => {
    const snapshot = normalizeWindow(window);
    expect(snapshot.revision).toBe(7);
    expect(snapshot.people.map((person) => person.displayName)).toEqual([
      "Supervisor",
      "Trainee",
    ]);
    expect(snapshot.sessions).toHaveLength(4);
  });
  it("returns seven distinct layout elements", () => {
    const snapshot = normalizeWindow(window);
    const views = [
      "week",
      "day",
      "month",
      "year",
      "people",
      "coverage",
      "list",
    ] as const;
    const elements = views.map((view) => ScheduleGrid({ snapshot, view }));
    expect(
      new Set(elements.map((element) => element.props.children[2].type)).size,
    ).toBe(7);
  });
  it("keeps fresh checks hidden during recheck and preserves FEASIBLE", () => {
    expect(canShowGreenBadge(beginRecheck(fresh(0, 100)))).toBe(false);
    expect(SolverReceipt({ status: "FEASIBLE" }).props.children).toBeTruthy();
    expect(FreshnessBadge).toBeTypeOf("function");
  });
});
