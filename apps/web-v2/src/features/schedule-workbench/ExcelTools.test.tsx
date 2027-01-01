// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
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
  action: "replace", row: 2, before: "First", after: "Third", date: "2026-10-04", duty: "Rounds",
  start: "2026-10-04T06:00:00Z", end: "2026-10-04T10:00:00Z", location: "West", services: "Team",
  related_rows: [], required_decision: "absence_or_not_absent", changed: [], timing: "future",
  status: "ready", message: null, code: "ready", reference: "ref",
};
const preview: ContinuityPreview = {
  changed: [row], held: [], recorded: [], issues: [], source, source_name: "Autumn",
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
  expect(document.activeElement).toBe(button(/Changed · 21/));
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
  button(/Changed · 1/).focus();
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
