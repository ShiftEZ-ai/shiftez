import type { PrintData } from "../model";
export type ExportFormat = "print" | "xlsx" | "ics" | "html" | "csv";
export function exportFileName(data: PrintData, format: ExportFormat): string {
  const stem =
    (data.title || "Schedule").replace(/[^\w-]+/g, "-").replace(/^-|-$/g, "") ||
    "Schedule";
  return `${stem}.${format === "xlsx" ? "xlsx" : format === "ics" ? "ics" : format === "html" ? "html" : format === "csv" ? "csv" : "pdf"}`;
}
export function printRows(data: PrintData): string[][] {
  return [
    ["Day", "Duty", "People", "Places filled"],
    ...data.sessions.map((session) => [
      session.day,
      session.duty,
      session.people.join(", "),
      `${session.filled}/${session.required}`,
    ]),
  ];
}
export function csvExport(data: PrintData): string {
  return printRows(data)
    .map((row) =>
      row.map((cell) => `"${cell.replaceAll('"', '""')}"`).join(","),
    )
    .join("\n");
}
export function htmlExport(data: PrintData): string {
  return `<article><h1>${escapeHtml(data.title)}</h1><p>${escapeHtml(data.period)} · ${escapeHtml(data.status)}</p><table><tbody>${printRows(
    data,
  )
    .map(
      (row) =>
        `<tr>${row.map((cell) => `<td>${escapeHtml(cell)}</td>`).join("")}</tr>`,
    )
    .join("")}</tbody></table></article>`;
}
function escapeHtml(value: string): string {
  return value.replace(
    /[&<>"']/g,
    (character) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        character
      ] ?? character,
  );
}
