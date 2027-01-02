import { PUBLICATION_CHANGE_LIMIT, type ContinuityChoice, type ContinuityPreview, type ContinuityRow } from "../../contracts/types";

function eligible(row: ContinuityRow) {
  if (row.status !== "ready" || row.swap_id) return false;
  if (row.timing === "ended") {
    return row.action === "replace" && row.code === "worked_duty" && row.required_decision === "worked_duty" &&
      row.correction_kind === "worked_duty" && !row.changed.length && !!row.after?.trim() && !!row.before?.trim();
  }
  if (row.timing !== "future" || row.code !== "ready" || row.correction_kind != null) return false;
  return (row.action === "replace" && row.required_decision === "absence_or_not_absent") ||
    (row.action === "absent" && row.required_decision === "absence_category") ||
    (row.action === "extra" && row.required_decision === null);
}

// Keep the server's held rows and issues out of selection, even across pages.
export function screenPreview(preview: ContinuityPreview): ContinuityPreview {
  const blocked = new Set([...preview.held, ...preview.issues, ...preview.recorded].map(row => row.row));
  const available = new Set<number>();
  for (const row of preview.changed) {
    if (!eligible(row) || available.has(row.row)) blocked.add(row.row);
    available.add(row.row);
  }
  const changed: ContinuityRow[] = [];
  const held = [...preview.held];
  for (const row of preview.changed) {
    const linked = row.related_rows;
    if (blocked.has(row.row) || linked.length > PUBLICATION_CHANGE_LIMIT ||
      linked.some(id => blocked.has(id) || !available.has(id))) held.push(row);
    else changed.push(row);
  }
  return { ...preview, held, changed };
}

export function selectedRows(changed: ContinuityRow[], choices: Map<number, ContinuityChoice>) {
  const rows: ContinuityChoice[] = [];
  const missing = new Set<number>();
  for (const row of changed) {
    const choice = choices.get(row.row);
    if (!choice) continue;
    rows.push(choice);
    for (const id of row.related_rows) if (!choices.has(id)) missing.add(id);
  }
  return { rows, missing: [...missing], overLimit: rows.length > PUBLICATION_CHANGE_LIMIT };
}
