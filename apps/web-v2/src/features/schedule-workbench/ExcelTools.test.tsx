// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LIMITS, PUBLICATION_CHANGE_LIMIT } from "../../contracts/types";
import { screenPreview, selectedRows } from "./workbookSelection";
import type { ContinuityPreview, ContinuityRow, ScheduleExportPublished } from "../../contracts/types";
import { clearSession } from "../../core/api/client";
import * as auth from "../../core/auth/session";
import { startLive, stopLive } from "../../core/live/events";
import ScheduleWorkbench from "./index";
import { ExcelTools } from "./ExcelTools";

const session = {
  id: "user", orgId: "org", deptId: "dept",
  capabilities: ["schedule.read_team", "publications.read_team", "planning.draft"],
};
const source: ScheduleExportPublished = {
  kind: "published", id: "p", sequence: 2, current: true, in_force_until: "2026-10-11",
};
const row: ContinuityRow = {
  swap_id: null, action: "replace", row: 2, before: "First", after: "Third", date: "2026-10-04", duty: "Rounds",
  start: "2026-10-04T06:00:00Z", end: "2026-10-04T10:00:00Z", location: "West", services: "Team",
  related_rows: [], required_decision: "absence_or_not_absent", changed: [], timing: "future",
  status: "ready", message: null, code: "ready", reference: "ref",
};
const preview: ContinuityPreview = {
  swap_steps: null, changed: [row], held: [], recorded: [], issues: [], source, source_name: "Autumn",
  starts_on: row.date, ends_on: source.in_force_until, target: { ...source, id: "successor", sequence: 3 },
  stage_blocker: null, unchanged: 1, fingerprint: "x", timezone: "Europe/Paris",
};
const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>("button", { name });
function upload(name = "cover.xlsx") {
  fireEvent.change(screen.getByLabelText("Choose Excel file"), { target: { files: [new File(["data"], name)] } });
}
function openReturn() {
  render(<ExcelTools session={session} />);
  const open = button("Bring changes back");
  open.focus();
  fireEvent.click(open);
  expect(document.activeElement).toBe(screen.getByLabelText("Choose Excel file"));
  return upload;
}
function live(readyState = 1) {
  const stream = Object.assign(new EventTarget(), { readyState, close: vi.fn() });
  vi.stubGlobal("EventSource", Object.assign(vi.fn(() => stream), { OPEN: 1 }));
  startLive(session);
  return (scope: string) => act(() => {
    stream.dispatchEvent(new MessageEvent("pulse", { data: JSON.stringify({ changes: [{ scope }] }) }));
  });
}
afterEach(() => {
  cleanup();
  stopLive();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("loads older versions on demand and pins only a current publication for editing", async () => {
  const item = { ...source, name: "Autumn", starts_on: preview.starts_on, ends_on: preview.ends_on, archived: false };
  let older = 0;
  const requests = vi.spyOn(globalThis, "fetch").mockImplementation(async path => {
    if (path === "/api/publications") return Response.json({
      publications: [{ ...item, sequence: 4, current: false }], next_before_sequence: 4,
    });
    if (path === "/api/publications?before_sequence=4") return ++older === 1
      ? new Response(null, { status: 503 }) : Response.json({ publications: [item] });
    return Response.json({ error: { code: "STALE_REVISION" } }, { status: 409 });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><ExcelTools session={session} /></QueryClientProvider>);
  fireEvent.click(button("Export to Excel"));
  const picker = screen.getByRole<HTMLSelectElement>("combobox");
  async function choose(version: number) {
    const option = await screen.findByRole<HTMLOptionElement>("option", { name: new RegExp("version " + version) });
    fireEvent.change(picker, { target: { value: option.value } });
  }
  await choose(4);
  expect(button(/Download Excel report/).disabled).toBe(false);
  expect(button(/Download working copy/).disabled).toBe(true);
  expect(requests).toHaveBeenCalledTimes(1);
  fireEvent.click(button("Load older publications"));
  const retry = await screen.findByRole("button", { name: "Retry older publications" });
  expect(picker.selectedOptions[0].text).toMatch(/version 4/);
  retry.focus();
  fireEvent.click(retry);
  await screen.findByRole("option", { name: /version 2/ });
  expect(document.activeElement).toBe(picker);
  expect(picker.selectedOptions[0].text).toMatch(/version 4/);
  await choose(2);
  expect(screen.queryByText("Load older publications")).toBeNull();
  fireEvent.click(button(/Download working copy/));
  expect((await screen.findByRole("alert")).textContent).toMatch(/rota changed/);
  const [path, init] = requests.mock.calls[3];
  expect(path).toBe("/api/schedule/continuity/download");
  expect(JSON.parse(String(init?.body))).toEqual(source);
  expect(button(/Download working copy/).disabled).toBe(true);
  requests.mockResolvedValueOnce(new Response(null, { status: 403 }));
  fireEvent.click(button("Reload rotas"));
  expect(picker.value).toBe("");
  await screen.findByText(/Access changed/);
  expect(screen.queryByRole("combobox")).toBeNull();
});

it("shows problems first, bounds each group and discloses recorded rows separately", async () => {
  const result: ContinuityPreview = {
    ...preview, stage_blocker: "pending_review", recorded: [{ ...row, row: 50, status: "recorded" }],
    held: [{ ...row, row: 4, status: "hold", related_rows: [4, 8], changed: ["duty_type"], timing: "ended" }],
    issues: [{ row: 3, message: "Choose another name.", code: "ambiguous" }],
    changed: Array.from({ length: 21 }, (_, i) => ({ ...row, row: i + 10 })),
  };
  const switchUI = vi.spyOn(auth, "switchToClassic").mockRejectedValue(new Error("offline"));
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json(result));
  openReturn()();
  await screen.findByText("Autumn");
  const [path, init] = requests.mock.calls[0];
  expect(path).toBe("/api/schedule/continuity/preview");
  expect(init?.method).toBe("POST");
  expect([...(init?.body as FormData).keys()]).toEqual(["file"]);
  expect(screen.getByText(/Workbook version 2/).textContent).toMatch(/Current version 3/);
  expect(screen.getByText(/awaiting review/)).toBeTruthy();
  const rows = screen.getAllByRole("listitem");
  expect(rows).toHaveLength(22);
  expect(rows[0].textContent).toMatch(/Row 3.*Choose another name/);
  expect(rows[1].textContent).toMatch(/Ended.*duty type.*Linked rows · 8/);
  expect(within(rows[2]).getAllByRole("definition").map(n => n.textContent)).toEqual(["First", "Third"]);
  expect(screen.queryByText(/Row 50/)).toBeNull();
  fireEvent.click(button("Next rows"));
  expect(document.activeElement).toBe(button(/Upcoming · 21/));
  expect(screen.getAllByRole("listitem")).toHaveLength(3);
  expect(screen.getByText(/Row 30/)).toBeTruthy();
  fireEvent.click(button(/Already recorded/));
  expect(screen.getByText(/Row 50/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Save|Stage|Apply|Publish/ })).toBeNull();
  expect(switchUI).not.toHaveBeenCalled();
  fireEvent.click(button(/Switch to classic/));
  expect(switchUI).toHaveBeenCalledWith({ id: "successor", day: row.date, changes: true });
  expect((await screen.findByRole("alert")).textContent).toMatch(/Could not switch/);
  expect(screen.getByText(/Row 50/)).toBeTruthy();
});

it("flags a closed stream and keeps the review through transient refetch errors only", async () => {
  live(2);
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  let status = 200;
  vi.spyOn(globalThis, "fetch").mockImplementation(async path => Response.json(
    path === "/api/schedule/continuity/preview" ? preview : {}, { status }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><ScheduleWorkbench session={session} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Bring changes back" }));
  const input = screen.getByLabelText("Choose Excel file");
  upload();
  await screen.findByText("First");
  expect(screen.getByText(/Live updates unavailable/)).toBeTruthy();
  status = 503;
  await act(() => client.refetchQueries());
  await screen.findByText(/Could not load the schedule/);
  expect(screen.getByLabelText("Choose Excel file")).toBe(input);
  expect(screen.getByText("First")).toBeTruthy();
  status = 403;
  await act(() => client.refetchQueries());
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("rejects reports, cancels superseded uploads and retires results on live changes and logout", async () => {
  const pulse = live();
  let release!: (response: Response) => void;
  const requests = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json({ error: { code: "INVALID_WORKBOOK" } }, { status: 422 }))
    .mockImplementationOnce(() => new Promise(resolve => { release = resolve; }))
    .mockResolvedValueOnce(Response.json(preview))
    .mockResolvedValueOnce(Response.json({ ...preview, changed: [] }));
  const choose = openReturn();
  choose("invalid.csv");
  expect(requests).not.toHaveBeenCalled();
  choose("report.xlsx");
  expect((await screen.findByRole("alert")).textContent).toMatch(/Report exports/);
  choose("old.xlsx");
  choose();
  expect(requests.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await screen.findByText("First");
  await act(async () => release(Response.json({ ...preview, source_name: "Superseded" })));
  expect(screen.queryByText("Superseded")).toBeNull();
  pulse("inbox");
  button(/Upcoming · 1/).focus();
  pulse("publication");
  expect(document.activeElement).toBe(screen.getByLabelText("Choose Excel file"));
  expect(screen.queryByText("First")).toBeNull();
  expect(screen.getByRole("alert").textContent).toMatch(/Check again/);
  fireEvent.click(button("Check again"));
  await screen.findByText("No changes in this workbook");
  act(() => clearSession());
  expect(screen.queryByText("Autumn")).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("discards a pending upload when the account changes without closing Schedule", () => {
  const requests = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
  const { rerender } = render(<ExcelTools session={session} />);
  fireEvent.click(button("Bring changes back"));
  upload();
  expect(screen.getByText("Checking workbook…")).toBeTruthy();
  rerender(<ExcelTools session={{ ...session, id: "other" }} />);
  expect(requests.mock.calls[0][1]?.signal?.aborted).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.click(button("Bring changes back"));
  expect(screen.queryByText("cover.xlsx")).toBeNull();
});

it("withholds working copies from phones, support sessions and report-only readers", () => {
  const { rerender } = render(<ExcelTools session={{ ...session, phone: true }} />);
  expect(screen.queryByText("Bring changes back")).toBeNull();
  rerender(<ExcelTools session={{ ...session, supportMode: true }} />);
  expect(screen.queryByRole("button")).toBeNull();
  rerender(<ExcelTools session={{ ...session, capabilities: session.capabilities.slice(0, 2) }} />);
  expect(button("Export to Excel")).toBeTruthy();
  expect(screen.queryByText("Bring changes back")).toBeNull();
});

const worked: ContinuityRow = {
  ...row, timing: "ended", code: "worked_duty", required_decision: "worked_duty", correction_kind: "worked_duty",
};
const extra: ContinuityRow = { ...row, row: 3, action: "extra", required_decision: null };
const receipt = {
  publication_id: preview.target!.id, staged_rows: [2], unselected_rows: [], held_rows: [], issue_rows: [],
  stopping: [], absence_open_points: [],
};

it("requires individual named confirmations and submits only the selected rows with the exact workbook", async () => {
  const pulse = live();
  const switchUI = vi.spyOn(auth, "switchToClassic").mockRejectedValue(new Error("offline"));
  const result = {
    ...preview, changed: [worked, { ...worked, row: 4, after: "Fourth" }, extra,
      { ...row, row: 5, action: "absent", required_decision: "absence_category" }, { ...row, row: 6 }],
    held: [{ ...row, row: 7, status: "hold", date: "2026-10-08" }],
    issues: [{ row: 8, message: "Check this name.", code: "ambiguous" }],
  };
  let resolve!: (response: Response) => void;
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(result))
    .mockImplementationOnce(() => new Promise(done => { resolve = done; }));
  document.cookie = "rota_csrf=synthetic; path=/";
  try {
    openReturn()();
    await screen.findByText(/What happened · 2/);
    expect(button(/Upcoming · 3/)).toBeTruthy();
    const stage = button("Stage selected changes");
    expect(stage.disabled).toBe(true);
    const checks = screen.getAllByRole<HTMLInputElement>("checkbox");
    expect(checks.map(check => check.checked)).toEqual([false, false, false]);
    fireEvent.click(screen.getByRole("checkbox", { name: /Third.*worked the entire duty/ }));
    expect(checks[1].checked).toBe(false);
    fireEvent.click(screen.getByRole("checkbox", { name: /Include extra cover/ }));
    const absence = screen.getByRole("combobox", { name: /Absence category/ });
    expect(within(absence).queryByText("Not absent")).toBeNull();
    fireEvent.change(absence, { target: { value: "leave" } });
    fireEvent.change(screen.getByRole("combobox", { name: /Absence decision/ }), { target: { value: "not_absent" } });
    fireEvent.click(stage);
    fireEvent.click(stage);
    pulse("publication");
    expect(requests).toHaveBeenCalledTimes(2);
    const [path, init] = requests.mock.calls[1];
    expect(path).toBe("/api/schedule/continuity/stage");
    expect(init?.method).toBe("POST");
    const headers = new Headers(init?.headers);
    expect(headers.get("X-CSRF-Token")).toBe("synthetic");
    expect(headers.get("Idempotency-Key")).toBeTruthy();
    const form = init?.body as FormData;
    expect([...form.keys()]).toEqual(["file", "selection"]);
    expect(form.get("file")).toBe((requests.mock.calls[0][1]?.body as FormData).get("file"));
    expect(JSON.parse(String(form.get("selection")))).toEqual({
      fingerprint: preview.fingerprint,
      rows: [{ row: 2, decision: "worked_duty" }, { row: 3 }, { row: 5, decision: "leave" }, { row: 6, decision: "not_absent" }],
    });
    await act(async () => resolve(Response.json({
      ...receipt, staged_rows: [2, 3, 5, 6], held_rows: [7], issue_rows: [8], unselected_rows: [4],
      stopping: [{}], absence_open_points: [{}],
    })));
    expect(screen.getByText(/Staged · 4 · Not sent/)).toBeTruthy();
    expect(button(/Needs attention · 2/)).toBeTruthy();
    expect(button(/Left out · 1/)).toBeTruthy();
    expect(screen.getByText("Must fix · 1")).toBeTruthy();
    expect(screen.getByText("Open points · 1")).toBeTruthy();
    expect(screen.queryByText(/Preview only/)).toBeNull();
    expect(switchUI).not.toHaveBeenCalled();
    const open = button(/review or undo/);
    expect(document.activeElement).toBe(open);
    fireEvent.click(open);
    expect(switchUI).toHaveBeenCalledWith({ id: "successor", day: row.date, changes: true });
    await screen.findByRole("alert");
  } finally {
    document.cookie = "rota_csrf=; max-age=0; path=/";
  }
});

it("holds all non-whole corrections and blocked groups, including unsupported history markers", () => {
  const invalid: Partial<ContinuityRow>[] = [
    { timing: "in_progress" }, { timing: null }, { timing: "future" }, { status: "blocked" },
    { code: "historical_correction" }, { required_decision: null }, { correction_kind: null },
    { action: "absent" }, { action: "extra" }, { after: null }, { changed: ["hours"] },
    { swap_id: "existing" }, { related_rows: [999] }, { related_rows: [2] },
  ];
  const changed = invalid.map((patch, index) => ({ ...worked, row: index + 2, ...patch }));
  const screened = screenPreview({ ...preview, changed });
  expect(screened.changed).toEqual([]);
  expect(screened.held).toEqual(changed);
});

it("keeps linked rows indivisible across pages and never confirms a linked correction automatically", async () => {
  const related_rows = [2, 22];
  const changed = Array.from({ length: 21 }, (_, i) => ({
    ...worked, row: i + 2, related_rows: i === 0 || i === 20 ? related_rows : [i + 2],
  }));
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({ ...preview, changed }));
  openReturn()();
  await screen.findByText(/What happened · 21/);
  fireEvent.click(screen.getAllByRole("checkbox")[0]);
  expect(button("Stage selected changes").disabled).toBe(true);
  expect(screen.getByText(/Decide linked rows 22/)).toBeTruthy();
  fireEvent.click(button("Next rows"));
  const next = screen.getByRole<HTMLInputElement>("checkbox");
  expect(next.checked).toBe(false);
  fireEvent.click(next);
  expect(button("Stage selected changes").disabled).toBe(false);
  fireEvent.click(button("Previous rows"));
  expect(screen.getAllByRole<HTMLInputElement>("checkbox")[0].checked).toBe(true);
  fireEvent.click(screen.getAllByRole("checkbox")[0]);
  expect(button("Stage selected changes").disabled).toBe(true);
});

it("locks uncertain submissions to the same idempotency key and selection, then clears stale choices", async () => {
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(preview))
    .mockRejectedValueOnce(new TypeError("connection lost"))
    .mockResolvedValueOnce(Response.json({ error: { code: "CONTINUITY_STALE" } }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ ...preview, fingerprint: "new" }))
    .mockResolvedValueOnce(Response.json(receipt));
  openReturn()();
  const field = await screen.findByRole<HTMLSelectElement>("combobox");
  fireEvent.change(field, { target: { value: "sick" } });
  fireEvent.click(button("Stage selected changes"));
  expect((await screen.findByRole("alert")).textContent).toMatch(/Retry the same selection/);
  expect(field.disabled).toBe(true);
  expect(document.activeElement).toBe(button("Retry same selection"));
  fireEvent.click(button("Retry same selection"));
  await screen.findByText(/schedule may have changed/);
  const key = (index: number) => new Headers(requests.mock.calls[index][1]?.headers).get("Idempotency-Key");
  expect(key(1)).toBeTruthy();
  expect(key(2)).toBe(key(1));
  const form = (index: number) => requests.mock.calls[index][1]?.body as FormData;
  expect(form(2).get("selection")).toBe(form(1).get("selection"));
  expect(form(2).get("file")).toBe(form(1).get("file"));
  fireEvent.click(button("Check again"));
  const next = await screen.findByRole<HTMLSelectElement>("combobox");
  expect(next.value).toBe("");
  expect(button("Stage selected changes").disabled).toBe(true);
  fireEvent.change(next, { target: { value: "other" } });
  fireEvent.click(button("Stage selected changes"));
  await screen.findByText(/Staged · 1/);
  expect(key(4)).not.toBe(key(1));
  expect(JSON.parse(String(form(4).get("selection"))).fingerprint).toBe("new");
});

it("rejects oversized files and aborts a pending stage on access loss", async () => {
  const pulse = live();
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(preview))
    .mockImplementationOnce(() => new Promise(() => {}));
  const choose = openReturn();
  const file = new File(["x"], "big.xlsx");
  Object.defineProperty(file, "size", { value: LIMITS.SCORE_CHECK_LIMITS.file_bytes + 1 });
  fireEvent.change(screen.getByLabelText("Choose Excel file"), { target: { files: [file] } });
  expect(requests).not.toHaveBeenCalled();
  expect(screen.getByRole("alert").textContent).toMatch(/review limit/);
  choose();
  fireEvent.change(await screen.findByRole("combobox"), { target: { value: "emergency" } });
  expect(screen.getByText("Selected · 1 of " + PUBLICATION_CHANGE_LIMIT)).toBeTruthy();
  fireEvent.click(button("Stage selected changes"));
  pulse("access");
  expect(requests.mock.calls[1][1]?.signal?.aborted).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("links only an exact held swap and offers instructions without staging or inferring agreement", async () => {
  const switchUI = vi.spyOn(auth, "switchToClassic").mockRejectedValue(new Error("offline"));
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({
    ...preview, changed: [], swap_steps: "Ask the other person to check Requests.",
    held: [{ ...row, status: "pending", code: "swap_confirmation", swap_id: "match" },
      { ...row, row: 3, status: "hold", code: "swap_unconfirmed" }],
  }));
  openReturn()();
  fireEvent.click(await screen.findByText("Swap steps for staff"));
  expect(screen.getByText(/Ask the other person/)).toBeTruthy();
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.queryByText("Stage selected changes")).toBeNull();
  expect(switchUI).not.toHaveBeenCalled();
  fireEvent.click(button(/open swap for row 2/));
  expect(switchUI).toHaveBeenCalledWith({ swapId: "match" });
  await screen.findByRole("alert");
});

it("accepts exactly the generated row limit and holds a group too large to fit", () => {
  const changed = Array.from({ length: PUBLICATION_CHANGE_LIMIT + 1 }, (_, i) => ({ ...extra, row: i + 2 }));
  const choices = new Map(changed.map(({ row }) => [row, { row }]));
  expect(selectedRows(changed, choices).overLimit).toBe(true);
  choices.delete(2);
  expect(selectedRows(changed, choices).overLimit).toBe(false);
  const related_rows = changed.map(item => item.row);
  const large = changed.map(item => ({ ...item, related_rows }));
  expect(screenPreview({ ...preview, changed: large }).changed).toHaveLength(0);
});
