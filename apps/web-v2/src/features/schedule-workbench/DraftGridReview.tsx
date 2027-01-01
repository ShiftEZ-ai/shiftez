import { useEffect, useRef, useState } from "react";
import type { BulkApply, BulkApplyResult, Command, DraftGridChange, DraftGridIssue, DraftGridPreview } from "../../contracts/types";
import { ApiError, command, getSessionSignal, UnconfirmedSave } from "../../core/api/client";
import type { Session } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { Button, Checkbox, StatusBadge } from "../../ui/primitives";
import { refreshDraft } from "./api";
import { rotaDates } from "./reportDownload";
import { WorkbookGroup } from "./WorkbookGroup";

const actions = { replace: "excelReplace", add: "gridAdd", remove: "gridRemove" };
function change(row: DraftGridChange) {
  return <>
    <strong><bdi>{row.cell_ref}</bdi> · {t(actions[row.action])}</strong>
    <p><bdi>{row.date} · {row.hours}</bdi></p>
    <p className="text-muted"><bdi>{[row.duty, row.location, row.services].filter(Boolean).join(" · ")}</bdi></p>
    <dl className="grid grid-cols-2 gap-2 bg-subtle p-2">
      <div><dt className="text-muted">{t("excelBefore")}</dt><dd><bdi>{row.before ?? t("gridOpen")}</bdi></dd></div>
      <div><dt className="text-muted">{t("excelAfter")}</dt><dd><bdi>{row.after ?? t("gridOpen")}</bdi></dd></div>
    </dl>
  </>;
}
function issue(row: DraftGridIssue) {
  return <>
    <strong><bdi>{row.cell_ref ?? t("excelWorkbook")}</bdi></strong>
    <p><bdi>{row.message}</bdi></p>
  </>;
}

type Receipt = { undone: boolean; undo?: Command | null; revision?: number };
export function DraftGridReview({ data, session, onSaving, onStale }: {
  data: DraftGridPreview; session: Session; onSaving: (busy: boolean) => void; onStale: () => void;
}) {
  const { source, range, issues, warnings, changed, command: batch } = data;
  const cells = t(changed.length === 1 ? "gridCell" : "gridCells", { count: changed.length });
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState<Receipt>();
  const [failure, setFailure] = useState("");
  const [uncertain, setUncertain] = useState<UnconfirmedSave>();
  const result = useRef<HTMLDivElement>(null);
  const saving = useRef(false);
  const grid = (batch?.payload as Partial<BulkApply> | undefined)?.draft_grid;
  const ready = !issues.length && changed.length > 0 && batch?.kind === "bulk.apply" &&
    batch.expected_fingerprint && grid?.source?.id === source.id && grid.source.revision === source.revision &&
    grid.range?.start === range.start && grid.range.end === range.end && grid.edits?.length === changed.length &&
    changed.every((row, index) => grid.edits[index]?.reference === row.reference);
  useEffect(() => {
    if (receipt || failure || busy) result.current?.focus();
  }, [receipt, failure, busy]);

  async function readBack(saved: Receipt, signal: AbortSignal) {
    try {
      const revision = await refreshDraft(session, source.id, signal);
      if (revision <= (receipt?.revision ?? source.revision)) throw new Error(t("gridReadFailed"));
      setReceipt({ ...saved, revision });
    } catch {
      if (!signal.aborted) setFailure("gridReadFailed");
    }
  }

  async function save(input?: Command) {
    if (saving.current || (!input && !uncertain)) return;
    saving.current = true;
    onSaving(true);
    setBusy(true);
    const signal = getSessionSignal();
    const undoing = !!receipt;
    try {
      const reply = input
        ? await command<Command, BulkApplyResult | null>("/api/commands", input, [], signal)
        : await uncertain?.checkReceipt() as BulkApplyResult | null | undefined;
      if (signal.aborted) return;
      if (!reply?.batch_id) {
        setFailure("gridUnconfirmed");
        return;
      }
      setFailure("");
      setUncertain(undefined);
      const saved = { undone: undoing, undo: !undoing && reply.undo?.payload?.undo_of === reply.batch_id
        ? reply.undo : null };
      setReceipt(saved);
      await readBack(saved, signal);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof UnconfirmedSave) {
        setUncertain(error);
        setFailure("gridUnconfirmed");
      } else if (error instanceof ApiError && [401, 403].includes(error.status)) {
        setFailure("excelDenied");
      } else if (!undoing && input && error instanceof ApiError && error.status === 409 &&
          !error.refusal.inferredCode && ["STALE_REVISION", "STALE_PREVIEW", "STALE_INPUTS"].includes(error.code)) {
        onStale();
      } else {
        setFailure(undoing ? "gridUndoFailed" : "gridApplyFailed");
      }
    } finally {
      saving.current = false;
      if (!signal.aborted) {
        setBusy(false);
        onSaving(false);
      }
    }
  }

  return <div className="grid min-w-0 gap-2">
    <div role="status" aria-atomic="true">
      <strong><bdi>{data.source_name}</bdi></strong> · <bdi>{rotaDates(range.start, range.end)}</bdi>
      <p className="text-muted">{t("rotaRevision", { version: source.revision })} · <bdi>{data.timezone}</bdi></p>
      {!receipt && !failure && <div className="mt-2 flex flex-wrap gap-2">
        {!!issues.length && <StatusBadge status="err">{t("gridBlocking")} · {issues.length}</StatusBadge>}
        {!!warnings.length && <StatusBadge status="warn">{t("gridWarnings")} · {warnings.length}</StatusBadge>}
        <StatusBadge status="neutral">{t("excelChanged")} · {changed.length}</StatusBadge>
        {!issues.length && <StatusBadge status="neutral">{t("excelUnchanged")} · {data.unchanged}</StatusBadge>}
      </div>}
    </div>
    {receipt || failure || busy ? <div ref={result} tabIndex={-1} className="grid justify-items-start gap-2">
      <div role="status">
        {receipt && <p>{t(receipt.undone ? "gridUndone" : "gridSaved", { cells })}</p>}
        {busy ? t("gridSaving") : receipt?.revision && t("gridRead", { version: receipt.revision })}
      </div>
      {failure && <p role="alert" className="text-err">{t(failure)}</p>}
      {failure === "gridReadFailed" && receipt &&
        <Button disabled={busy} onClick={() => { setFailure(""); void readBack(receipt, getSessionSignal()); }}>
          {t("gridRefresh")}
        </Button>}
      {uncertain && <Button disabled={busy} onClick={() => void save()}>
        {t("gridCheckReceipt")}
      </Button>}
      {receipt?.revision && !receipt.undone && !busy && !failure && (receipt.undo?.kind === "bulk.apply"
        ? <Button onClick={() => void save(receipt.undo ?? undefined)}>{t("gridUndo")}</Button>
        : <p role="alert">{t("gridUndoFailed")}</p>)}
    </div> : <>
      {!!issues.length && <p role="alert" className="text-err">{t("gridBlocked")}</p>}
      <WorkbookGroup title={t("gridBlocking")} rows={issues} renderRow={issue} />
      <WorkbookGroup title={t("gridWarnings")} rows={warnings} renderRow={issue} />
      <WorkbookGroup title={t("excelChanged")} rows={changed} renderRow={change} />
      {!issues.length && !changed.length && <p>{t("excelNone")}</p>}
      {ready && batch ? <>
        <Checkbox checked={checked} onCheckedChange={setChecked}
          label={<bdi>{t(warnings.length ? "gridReviewedWarnings" : "gridReviewed")}</bdi>} />
        <div><Button variant="primary" disabled={!checked} onClick={() => void save(batch)}>
          {t("gridApply", { cells })}
        </Button></div>
      </> : !issues.length && !!changed.length && <p role="alert">{t("gridBlocked")}</p>}
    </>}
  </div>;
}
