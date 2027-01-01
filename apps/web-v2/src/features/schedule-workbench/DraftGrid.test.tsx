// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DRAFT_GRID_DOWNLOAD_PATH, DRAFT_GRID_PREVIEW_PATH, type DraftGridPreview } from "../../contracts/types";
import { clearSession } from "../../core/api/client";
import { queryClient } from "../../core/query/client";
import { ExcelTools } from "./ExcelTools";

const session = { id: "planner", deptId: "team", orgId: "org", capabilities: [
  "planning.read", "planning.draft", "schedule.read_team", "shift.update", "shift.undo_batch", "publications.read_team",
] };
const source = { kind: "draft", id: "from-file", revision: 4 } as const;
const range = { start: "2026-10-01", end: "2026-11-01" };
const batch = { kind: "bulk.apply", expected_fingerprint: "checked", payload: { draft_grid: { source, range, edits: [{ reference: "ref", covering_id: "third" }] } } };
const undo = { kind: "bulk.apply", payload: { undo_of: "batch", items: [{ item_kind: "shift.undo_batch" }] } };
const review: DraftGridPreview = {
  source, range, source_name: "Autumn", timezone: "Europe/Paris", unchanged: 2, command: batch, issues: [],
  warnings: [{ cell_ref: "Assignments!I2", code: "UNAVAILABLE", message: "Unavailable on this day." }],
  changed: [{ action: "replace", before: "First", after: "Third", cell_ref: "Assignments!I2", reference: "ref",
    date: range.start, duty: "Rounds", hours: "08:00–12:00", location: "North", services: "Clinic", item_index: 0 }],
};
const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>("button", { name });
function upload() {
  const input = screen.getByLabelText("Choose Excel file");
  fireEvent.change(input, { target: { files: [new File(["data"], "edits.xlsx")] } });
}
function open() {
  const rendered = render(<ExcelTools session={session} activeDraft />);
  fireEvent.click(button("Bring changes back"));
  expect(document.activeElement).toBe(screen.getByLabelText("Choose Excel file"));
  upload();
  return rendered;
}
afterEach(() => {
  cleanup();
  queryClient.clear();
  vi.restoreAllMocks();
});

it("requires explicit inclusive dates for long drafts and sends exactly the requested month", async () => {
  const row = { ...source, name: "Autumn", status: "draft", starts_on: range.start, ends_on: "2026-12-01" };
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({ workspaces: [row] }))
    .mockResolvedValueOnce(Response.json({}, { status: 409 }));
  render(<QueryClientProvider client={queryClient}><ExcelTools session={session} activeDraft /></QueryClientProvider>);
  fireEvent.click(button("Export to Excel"));
  const option = await screen.findByRole<HTMLOptionElement>("option", { name: /Autumn/ });
  expect(button(/Download Excel report/).disabled).toBe(true);
  fireEvent.change(screen.getByRole("combobox"), { target: { value: option.value } });
  const end = await screen.findByLabelText<HTMLInputElement>("Last day (included)");
  const download = button(/Download draft grid/);
  expect(end.value).toBe("");
  expect(download.disabled).toBe(true);
  fireEvent.change(end, { target: { value: "2026-11-01" } });
  expect(download.disabled).toBe(true);
  fireEvent.change(end, { target: { value: "2026-10-31" } });
  fireEvent.click(download);
  expect((await screen.findByRole("alert")).textContent).toMatch(/rota changed/);
  expect(requests.mock.calls[1][0]).toBe(DRAFT_GRID_DOWNLOAD_PATH);
  expect(JSON.parse(String(requests.mock.calls[1][1]?.body))).toEqual({ source, range });
  expect(screen.queryByText(/Download draft grid/)).toBeNull();
});

it("uses only the file, requires review of warnings and reads the file’s draft after Apply and one Undo", async () => {
  const read = (revision: number) => Response.json({ workspace: { id: source.id, revision } });
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(review))
    .mockResolvedValueOnce(Response.json({ batch_id: "batch", undo })).mockResolvedValueOnce(read(5))
    .mockResolvedValueOnce(Response.json({ batch_id: "reverted", undo: batch })).mockResolvedValueOnce(read(6));
  open();
  await screen.findByText("Unavailable on this day.");
  expect(screen.getAllByRole("definition").map(d => d.textContent)).toEqual(["First", "Third"]);
  expect(screen.getByText("2026-10-01 – 2026-10-31")).toBeTruthy();
  expect(requests.mock.calls[0][0]).toBe(DRAFT_GRID_PREVIEW_PATH);
  expect([...(requests.mock.calls[0][1]?.body as FormData).keys()]).toEqual(["file"]);
  const apply = button(/Apply to draft/);
  expect(apply.disabled).toBe(true);
  fireEvent.click(screen.getByRole("checkbox", { name: /warnings/ }));
  fireEvent.click(apply);
  await screen.findByText("Current revision 5");
  fireEvent.click(button("Undo all changes"));
  await screen.findByText("Current revision 6");
  expect(screen.queryByText("Undo all changes")).toBeNull();
  expect(requests.mock.calls.slice(1).map(([url]) => url)).toEqual([
    "/api/commands", "/api/workspaces/from-file?view=schedule", "/api/commands", "/api/workspaces/from-file?view=schedule",
  ]);
  const writes = [1, 3].map(i => requests.mock.calls[i][1]!);
  expect(writes.map(init => JSON.parse(String(init.body)))).toEqual([batch, undo]);
  const keys = writes.map(init => new Headers(init.headers).get("Idempotency-Key"));
  expect(keys.every(Boolean)).toBe(true);
  expect(new Set(keys).size).toBe(2);
});

it("shows every blocking issue before the changes and never offers partial apply", async () => {
  const issues = Array.from({ length: 21 }, (_, i) => ({ cell_ref: null, code: "EDIT_INVALID", message: "Problem " + i }));
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({ ...review, issues }));
  open();
  await screen.findByText("Problem 0");
  expect(screen.queryByRole("checkbox")).toBeNull();
  expect(screen.queryByText(/Apply to draft/)).toBeNull();
  expect(screen.getByText("Showing 1–20 of 21")).toBeTruthy();
  fireEvent.click(button("Next rows"));
  expect(screen.getByText("Problem 20")).toBeTruthy();
  expect(document.activeElement).toBe(button(/Blocking issues/));
});

const conflict = (code?: string) => Response.json({ error: { code } }, { status: 409 });
it.each(["STALE_PREVIEW", "STALE_REVISION", "STALE_INPUTS"])("rechecks the same file after %s and requires fresh confirmation", async code => {
  let resolve!: (response: Response) => void;
  const latest = { ...source, revision: 5 };
  const fresh = { ...batch, expected_fingerprint: "fresh", payload: {
    draft_grid: { ...batch.payload.draft_grid, source: latest },
  } };
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(review))
    .mockImplementationOnce(() => new Promise(done => { resolve = done; }))
    .mockResolvedValueOnce(Response.json({ ...review, command: fresh, source: latest, warnings: [] }))
    .mockResolvedValueOnce(Response.json({ batch_id: "batch", undo }))
    .mockResolvedValueOnce(Response.json({ workspace: { id: source.id, revision: 6 } }))
    .mockResolvedValueOnce(conflict(code));
  open();
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(button(/Apply to draft/));
  fireEvent.keyDown(document, { key: "Escape" });
  expect(button("Published rota").disabled).toBe(true);
  expect(button("Close").disabled).toBe(true);
  await act(async () => resolve(conflict(code)));
  expect(screen.getByRole("alert").textContent).toMatch(/Check again/);
  expect(screen.queryByText(/Apply to draft/)).toBeNull();
  expect(screen.queryByText("Autumn")).toBeNull();
  expect(document.activeElement).toBe(button("Check again"));
  expect(requests).toHaveBeenCalledTimes(2);
  fireEvent.click(button("Check again"));
  const check = await screen.findByRole<HTMLInputElement>("checkbox");
  expect(check.checked).toBe(false);
  expect(button(/Apply to draft/).disabled).toBe(true);
  expect(document.activeElement).toBe(screen.getByLabelText("Choose Excel file"));
  expect(requests.mock.calls.map(([url]) => url)).toEqual([DRAFT_GRID_PREVIEW_PATH, "/api/commands", DRAFT_GRID_PREVIEW_PATH]);
  const file = (i: number) => (requests.mock.calls[i][1]?.body as FormData).get("file");
  expect(file(2)).toBe(file(0));
  fireEvent.click(check);
  fireEvent.click(button(/Apply to draft/));
  fireEvent.click(await screen.findByText("Undo all changes"));
  await screen.findByText(/Could not undo/);
  expect(screen.queryByText("Check again")).toBeNull();
  expect(screen.queryByLabelText("Choose Excel file")).toBeNull();
  expect(requests.mock.calls.filter(([url]) => url === "/api/commands")
    .map(([, init]) => JSON.parse(String(init?.body)))).toEqual([batch, fresh, undo]);
});

it("only recommends copying edits when the new preview cannot establish the original draft", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(review))
    .mockResolvedValueOnce(conflict("STALE_REVISION")).mockResolvedValueOnce(conflict("STALE_REVISION"));
  open();
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(button(/Apply to draft/));
  fireEvent.click(await screen.findByText("Check again"));
  await screen.findByText(/copy over/);
  expect(screen.queryByText("Check again")).toBeNull();
  expect(screen.queryByRole("checkbox")).toBeNull();
  expect(screen.getByLabelText("Choose Excel file")).toBeTruthy();
});

it.each([undefined, "WORKFLOW_STATE"])("does not infer stale Apply from a 409 with code %s", async code => {
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(review)).mockResolvedValueOnce(conflict(code));
  open();
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(button(/Apply to draft/));
  expect((await screen.findByRole("alert")).textContent).not.toMatch(/copy over|Check again/);
  expect(screen.queryByLabelText("Choose Excel file")).toBeNull();
});

it("checks only the original receipt after an unconfirmed save", async () => {
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(review))
    .mockRejectedValue(new TypeError("offline"));
  open();
  fireEvent.click(await screen.findByRole("checkbox"));
  vi.useFakeTimers();
  try {
    fireEvent.click(button(/Apply to draft/));
    await act(async () => { await vi.runAllTimersAsync(); });
  } finally {
    vi.useRealTimers();
  }
  expect(screen.queryByText("Check again")).toBeNull();
  expect(screen.queryByLabelText("Choose Excel file")).toBeNull();
  requests.mockResolvedValueOnce(Response.json({ status: "committed", result: { batch_id: "batch", undo } }))
    .mockResolvedValueOnce(Response.json({ workspace: { id: source.id, revision: 5 } }));
  fireEvent.click(button("Check receipt"));
  await screen.findByText("Undo all changes");
  const key = new Headers(requests.mock.calls[1][1]?.headers).get("Idempotency-Key");
  expect(requests.mock.calls.slice(2, -1).every(([url]) => url === "/api/commands/" + key)).toBe(true);
  expect(requests.mock.calls.filter(([url]) => url === "/api/commands")).toHaveLength(1);
});

it("aborts superseded files on a mode or account switch and withholds draft grids without edit permission", async () => {
  const requests = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
  const { rerender } = open();
  fireEvent.click(button("Published rota"));
  expect(requests.mock.calls[0][1]?.signal?.aborted).toBe(true);
  fireEvent.click(button("Draft grid"));
  upload();
  rerender(<ExcelTools session={{ ...session, id: "other" }} />);
  expect(requests.mock.calls[1][1]?.signal?.aborted).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
  rerender(<ExcelTools session={{ ...session, capabilities: session.capabilities.filter(p => p !== "shift.update") }} />);
  fireEvent.click(button("Bring changes back"));
  expect(screen.queryByText("Draft grid")).toBeNull();
  act(() => clearSession());
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("refuses an incomplete returned command even when the server lists no blocking issues", async () => {
  const incomplete = { ...batch, payload: { draft_grid: { source, range, edits: [] } } };
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({ ...review, command: incomplete }));
  open();
  await screen.findByText("Third");
  expect(screen.getByRole("alert").textContent).toMatch(/Nothing saved/);
  expect(screen.queryByRole("checkbox")).toBeNull();
});

it("keeps the saved batch when readback fails and retries only the draft read", async () => {
  const requests = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(review))
    .mockResolvedValueOnce(Response.json({ batch_id: "batch", undo }))
    .mockResolvedValueOnce(Response.json({ workspace: { id: "other", revision: 5 } }))
    .mockResolvedValueOnce(Response.json({ workspace: { id: source.id, revision: 5 } }));
  open();
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(button(/Apply to draft/));
  await screen.findByText("Reload draft");
  expect(screen.getByText("Applied to draft · 1 cell")).toBeTruthy();
  expect(screen.queryByText(/Apply to draft/)).toBeNull();
  fireEvent.click(button("Reload draft"));
  await screen.findByText("Undo all changes");
  expect(requests.mock.calls.filter(([url]) => url === "/api/commands")).toHaveLength(1);
});
