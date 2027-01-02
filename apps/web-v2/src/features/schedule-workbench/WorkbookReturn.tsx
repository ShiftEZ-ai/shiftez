import { useEffect, useId, useRef, useState } from "react";
import type { ApiPath } from "../../contracts/openapi";
import {
  LIMITS, type ContinuityPreview, type ContinuitySelection, type ContinuityStaged,
  type ContinuityStageUpload, type ContinuityUpload,
} from "../../contracts/types";
import { ApiError, getSessionSignal, request } from "../../core/api/client";
import { t } from "../../core/i18n";
import { listenForChanges } from "../../core/live/events";
import { Button, StatusBadge } from "../../ui/primitives";
import { screenPreview } from "./workbookSelection";
import { WorkbookReview, WorkbookSummary } from "./WorkbookReview";

function previewError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 401) return "rotaSignIn";
    if (error.status === 403) return "excelDenied";
    if (error.status === 413) return "excelLarge";
    if (error.status === 429) return "excelLimit";
    if (error.status === 409 || error.status === 404) return "excelWrongVersion";
    if (error.code === "INVALID_WORKBOOK" || error.status === 415) return "excelWrongFile";
  }
  return "excelFailed";
}

export function WorkbookReturn() {
  const picker = useRef<HTMLInputElement>(null);
  const result = useRef<HTMLDivElement>(null);
  const active = useRef<AbortController | null>(null);
  const submitting = useRef(false);
  const [attempt, setAttempt] = useState<{ key: string; upload: ContinuityStageUpload }>();
  const [staged, setStaged] = useState<ContinuityStaged>();
  const [file, setFile] = useState<File>();
  const [review, setReview] = useState<ContinuityPreview>();
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const help = useId();

  useEffect(() => {
    const invalidate = () => {
      // A publication pulse can be the command itself. Only the receipt resolves a submitted selection.
      if (!active.current || submitting.current) return;
      if (result.current?.contains(document.activeElement)) picker.current?.focus();
      active.current.abort();
      active.current = null;
      setReview(undefined);
      setFailure("excelMoved");
      setBusy(false);
    };
    const stop = listenForChanges(changes => {
      if (!changes || changes.some(c => !["inbox", "feedback", "jobs"].includes(c.scope))) invalidate();
    }, invalidate);
    return () => {
      stop();
      active.current?.abort();
    };
  }, []);

  async function check(next: ContinuityUpload["file"]) {
    if (submitting.current) return;
    active.current?.abort();
    active.current = null;
    setReview(undefined);
    setFile(next);
    setBusy(false);
    if (!next.size || !next.name.toLowerCase().endsWith(".xlsx")) {
      setFailure("excelWrongFile");
      return;
    }
    if (next.size > LIMITS.SCORE_CHECK_LIMITS.file_bytes) {
      setFailure("excelLarge");
      return;
    }
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    const session = getSessionSignal();
    setBusy(true);
    setFailure("");
    const body = new FormData();
    body.set("file", next);
    try {
      const preview = await request<ContinuityPreview>("/api/schedule/continuity/preview" satisfies ApiPath,
        { method: "POST", body, signal, cache: "no-store" });
      if (!preview?.source || !preview.fingerprint) throw new Error(t("excelFailed"));
      if (!signal.aborted && !session.aborted) setReview(screenPreview(preview));
    } catch (error) {
      if (signal.aborted) return;
      active.current = null;
      setFailure(previewError(error));
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  async function stage(selection: ContinuitySelection) {
    if (!file || !review?.target || review.stage_blocker || !active.current || busy ||
      (submitting.current && !attempt)) return;
    const { signal } = active.current;
    const session = getSessionSignal();
    const current = attempt ?? {
      key: crypto.randomUUID(), upload: { file, selection: JSON.stringify(selection) },
    };
    submitting.current = true;
    setAttempt(current);
    setBusy(true);
    const body = new FormData();
    body.set("file", current.upload.file);
    body.set("selection", current.upload.selection);
    try {
      const receipt = await request<ContinuityStaged>("/api/schedule/continuity/stage" satisfies ApiPath, {
        method: "POST", headers: { "Idempotency-Key": current.key }, body, signal, cache: "no-store",
      });
      if (signal.aborted || session.aborted) return;
      const expected = new Set(selection.rows.map(row => row.row));
      if (receipt?.publication_id !== review.target.id || !Array.isArray(receipt.stopping) ||
        !Array.isArray(receipt.absence_open_points) || receipt.staged_rows?.length !== expected.size ||
        !receipt.staged_rows.every(row => expected.delete(row))) return;
      active.current = null;
      setStaged(receipt);
      setAttempt(undefined);
    } catch (error) {
      if (signal.aborted || session.aborted) return;
      // After a lost response, retry only this exact command with its original key.
      if (!(error instanceof ApiError) || error.status >= 500 || !error.status) return;
      active.current = null;
      submitting.current = false;
      setAttempt(undefined);
      setReview(undefined);
      const code = previewError(error);
      setFailure(error.status === 409 ? "excelMoved" : code === "excelFailed" ? "excelRejected" : code);
    } finally {
      if (!signal.aborted && !session.aborted) setBusy(false);
    }
  }

  useEffect(() => {
    if (failure && !busy && document.activeElement === document.body) picker.current?.focus();
  }, [failure, busy]);

  const retry = !attempt && file && !["excelWrongFile", "excelDenied", "rotaSignIn", "excelWrongVersion", "excelLarge"].includes(failure);
  return <div className="my-3 grid min-w-0 gap-3 text-sm">
    {!staged && <>
      <div id={help}>
        {!attempt && <StatusBadge status="info">{t("excelPreview")}</StatusBadge>}
        <p className="mt-2 text-muted"><bdi>{t("excelHelp", { work: t("excelWork") })}</bdi></p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <label className="v2-button v2-button-primary v2-file">
          {t("excelChoose")}
          <input ref={picker} className="v2-sr-only" type="file" accept=".xlsx" autoComplete="off"
            disabled={!!attempt} aria-describedby={help} onChange={event => {
              const chosen = event.target.files?.[0];
              event.target.value = "";
              if (chosen) void check(chosen);
            }} />
        </label>
        {retry && <Button variant="secondary" aria-disabled={busy} onClick={() => {
          if (!busy) void check(file);
        }}>{t("excelAgain")}</Button>}
      </div>
      {file && <p className="min-w-0 text-muted"><bdi>{file.name}</bdi></p>}
      {failure && <p role="alert" className="text-err">{t(failure)}</p>}
    </>}
    <div ref={result} className="grid gap-2">
      {!staged && <div role="status" aria-atomic="true">
        {busy && !attempt ? t("excelChecking") : review && <WorkbookSummary data={review} />}
      </div>}
      {review && <WorkbookReview data={review} stage={stage} staged={staged}
        saving={!!attempt && busy} uncertain={!!attempt && !busy} />}
    </div>
  </div>;
}
