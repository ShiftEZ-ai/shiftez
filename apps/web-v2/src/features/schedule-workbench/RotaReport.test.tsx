// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import ScheduleWorkbench from "./index";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("keeps printing separate and cancels a pending Schedule report on Escape", async () => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(),
  }));
  const print = vi.spyOn(window, "print").mockImplementation(() => {});
  const workspace = {
    id: "w", name: "Spring", status: "draft", revision: 12,
    starts_on: "2026-03-01", ends_on: "2026-04-01",
  };
  const requests = vi.spyOn(globalThis, "fetch").mockImplementation(async (path, init) => {
    if (path === "/api/workspaces") return Response.json({ workspaces: [workspace] });
    if (path === "/api/workspaces/w?view=schedule") return Response.json({ workspace, current_input_revision: 97 });
    if (path === "/api/planner/views") return Response.json([]);
    if (String(path).startsWith("/api/schedule/sessions?")) return Response.json({ shifts: [] });
    if (path === "/api/schedule/export") {
      return new Promise<Response>((_, reject) => {
        init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
      });
    }
    throw new Error("Unexpected route");
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const session = { id: "user", orgId: "org", capabilities: ["schedule.read_team", "planning.read"] };
  render(<QueryClientProvider client={client}><ScheduleWorkbench session={session} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Print" }));
  expect(print).toHaveBeenCalledOnce();
  expect(screen.queryByRole("dialog")).toBeNull();
  const opener = screen.getByRole("button", { name: "Export to Excel" });
  opener.focus();
  fireEvent.click(opener);
  const dialog = within(screen.getByRole("dialog", { name: "Export to Excel" }));
  const picker = dialog.getByRole("combobox", { name: "Rota version" });
  const option = dialog.getByRole<HTMLOptionElement>("option", { name: /revision 12 · Spring/ });
  fireEvent.change(picker, { target: { value: option.value } });
  const download = dialog.getByRole<HTMLButtonElement>("button", { name: /Download Excel/ });
  fireEvent.click(download);
  expect(download.disabled).toBe(true);
  expect(print).toHaveBeenCalledOnce();
  const posts = requests.mock.calls.filter(([url]) => url === "/api/schedule/export");
  expect(posts).toHaveLength(1);
  expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
    format: "xlsx", source: { kind: "draft", id: "w", revision: 12 },
  });
  fireEvent.keyDown(document, { key: "Escape" });
  expect(posts[0][1]?.signal?.aborted).toBe(true);
  expect(document.activeElement).toBe(opener);
});
