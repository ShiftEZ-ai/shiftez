import type { ApiPath } from "../../contracts/openapi";
import type { DraftGridInput, ScheduleExportInput, ScheduleExportPublished } from "../../contracts/types";
import { ApiError, getSessionGeneration, requestResponse } from "../../core/api/client";
import { t } from "../../core/i18n";
import { isDraft, type WorkspaceRecord } from "./api";

type Source = ScheduleExportInput["source"];
export type RotaOption = { key: string; label: string; source: Source; start: string; end: string; editable: boolean };

function option(row: WorkspaceRecord | Record<string, unknown>, source: Source, end: unknown, status: string): RotaOption[] {
  const { name, starts_on: start } = row;
  if (!source.id || typeof name !== "string" || typeof start !== "string" ||
      typeof end !== "string" || end <= start) return [];
  // Rota boundaries are civil dates. Display the last included day in every time zone.
  const dates = rotaDates(start, end);
  if (!dates) return [];
  const label = `${status} · ${name} · ${dates}`;
  // Pin the exact version the planner chose, even across a background list refresh.
  return [{ key: JSON.stringify(source), label, source, start, end, editable: row.status === "draft" }];
}

export function rotaDates(start: string, end: string) {
  const last = civilDay(end, -1);
  return last ? `${start} – ${last}` : "";
}

export function civilDay(end: string, offset: number) {
  const last = new Date(end);
  if (!Number.isFinite(last.getTime())) return "";
  last.setUTCDate(last.getUTCDate() + offset);
  return last.toISOString().slice(0, 10);
}

export function draftOptions(row: WorkspaceRecord) {
  const { id, revision } = row;
  if (!isDraft(row.status) || row.archived_at || typeof id !== "string" ||
      typeof revision !== "number" || !Number.isSafeInteger(revision) || revision < 1) return [];
  return option(row, { kind: "draft", id, revision }, row.ends_on, t("rotaRevision", { version: revision }));
}

export function publishedOptions(row: Record<string, unknown>) {
  const { id, sequence, current, effective_until, ends_on } = row;
  const until = effective_until ?? ends_on;
  if (row.archived !== false || typeof id !== "string" || typeof current !== "boolean" ||
      typeof sequence !== "number" || !Number.isSafeInteger(sequence) || sequence < 1 ||
      typeof until !== "string") return [];
  return option(row, { kind: "published", id, sequence, current, in_force_until: until }, until,
    t(current ? "rotaPublished" : "rotaPrevious", { version: sequence }));
}

const xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

export async function downloadReport(source: Source, signal: AbortSignal) {
  const body: ScheduleExportInput = { format: "xlsx", source };
  return downloadExcel("/api/schedule/export", body, `rota-${source.kind}.xlsx`, signal);
}

export function downloadWorkingCopy(source: ScheduleExportPublished, signal: AbortSignal) {
  return downloadExcel("/api/schedule/continuity/download", source, "working-rota.xlsx", signal);
}

export async function downloadExcel(path: ApiPath, body: ScheduleExportInput | ScheduleExportPublished | DraftGridInput,
  fallback: string, signal: AbortSignal) {
  const generation = getSessionGeneration();
  const response = await requestResponse(path, {
    method: "POST",
    cache: "no-store",
    headers: { Accept: xlsx, "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (response.headers.get("Content-Type")?.split(";")[0] !== xlsx) throw new Error(t("rotaFailed"));
  const blob = await response.blob();
  signal.throwIfAborted();
  if (generation !== getSessionGeneration()) throw new ApiError(401, { code: "SESSION_CHANGED", message: t("rotaSignIn") });
  if (!blob.size) throw new Error(t("rotaFailed"));
  const anchor = document.createElement("a");
  const filename = response.headers.get("Content-Disposition")?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  anchor.download = filename ? decodeURIComponent(filename) : fallback;
  const url = URL.createObjectURL(blob);
  try {
    anchor.href = url;
    anchor.click();
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

export function reportError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 401) return "rotaSignIn";
    if (error.status === 403) return "rotaDenied";
    if (error.status === 404) return "rotaMissing";
    if (error.status === 409 || error.code === "STALE_REVISION") return "rotaChanged";
    if (error.status === 429) return "rotaLimit";
    if (error.code === "EXPORT_LIMIT") return "rotaTooLarge";
  }
  return "rotaFailed";
}
