import { useEffect, useId, useRef, useState } from "react";
import { DRAFT_GRID_PREVIEW_PATH, LIMITS, type DraftGridPreview } from "../../contracts/types";
import { ApiError, getSessionSignal, request } from "../../core/api/client";
import type { Session } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { listenForChanges } from "../../core/live/events";
import { Button } from "../../ui/primitives";
import { DraftGridReview } from "./DraftGridReview";
import { ExcelFilePicker } from "./ExcelFilePicker";

function gridError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 401) return "rotaSignIn";
    if (error.status === 403) return "excelDenied";
    if (error.status === 413) return "excelLarge";
    if (error.status === 429) return "excelLimit";
    if (error.status === 409 && error.code === "STALE_REVISION" && !error.refusal.inferredCode) return "gridStale";
    if (error.status === 404 || error.code === "WORKFLOW_STATE") return "gridClosed";
    if ([415, 422].includes(error.status)) return "gridWrongFile";
  }
  return "excelFailed";
}

export function DraftGridReturn({ session, onSaving }: { session: Session; onSaving: (busy: boolean) => void }) {
  const help = useId();
  const picker = useRef<HTMLInputElement>(null);
  const retry = useRef<HTMLButtonElement>(null);
  const active = useRef<AbortController | null>(null);
  const [file, setFile] = useState<File>();
  const [review, setReview] = useState<DraftGridPreview>();
  const [failure, setFailure] = useState("");
  const [checking, setChecking] = useState(false);
  const [committing, setCommitting] = useState(false);

  useEffect(() => {
    if (failure === "gridRecheck") retry.current?.focus();
  }, [failure]);

  useEffect(() => {
    function invalidate() {
      if (!active.current) return;
      active.current.abort();
      active.current = null;
      setChecking(false);
      setReview(undefined);
      setFailure("excelMoved");
      picker.current?.focus();
    }
    const stop = listenForChanges(changes => {
      if (!changes || changes.some(c => !["inbox", "feedback", "jobs"].includes(c.scope))) invalidate();
    }, invalidate);
    return () => {
      stop();
      active.current?.abort();
    };
  }, []);

  async function check(next: File) {
    active.current?.abort();
    active.current = null;
    setReview(undefined);
    setFile(next);
    setChecking(false);
    if (!next.size || !next.name.toLowerCase().endsWith(".xlsx")) {
      setFailure("gridWrongFile");
      return;
    }
    if (next.size > LIMITS.SCORE_CHECK_LIMITS.file_bytes) {
      setFailure("excelLarge");
      return;
    }
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    const account = getSessionSignal();
    setChecking(true);
    setFailure("");
    const body = new FormData();
    body.set("file", next);
    try {
      const data = await request<DraftGridPreview>(DRAFT_GRID_PREVIEW_PATH,
        { method: "POST", body, signal, cache: "no-store" });
      if (data?.source?.kind !== "draft" || !data.source.id || !data.range || !Array.isArray(data.changed) ||
          !Array.isArray(data.issues) || !Array.isArray(data.warnings)) throw new Error(t("excelFailed"));
      if (!signal.aborted && !account.aborted) setReview(data);
    } catch (error) {
      if (signal.aborted) return;
      active.current = null;
      setFailure(gridError(error));
    } finally {
      if (!signal.aborted) setChecking(false);
    }
  }

  return <div className="my-3 grid min-w-0 gap-3 text-sm">
    {!committing && <>
      <p id={help} className={review ? "v2-sr-only" : "text-muted"}><bdi>{t("gridHelp")}</bdi></p>
      <div className="flex flex-wrap items-center gap-2">
        <ExcelFilePicker picker={picker} help={help} onChoose={check} />
        {file && <p className="min-w-0 text-muted"><bdi>{file.name}</bdi></p>}
        {file && ["gridRecheck", "excelFailed", "excelMoved", "excelLimit"].includes(failure) &&
          <Button ref={retry} onClick={() => {
            picker.current?.focus();
            void check(file);
          }}>{t("excelAgain")}</Button>}
      </div>
    </>}
    {failure && <p role="alert" className="text-err"><bdi>{t(failure)}</bdi></p>}
    {checking && <p role="status">{t("excelChecking")}</p>}
    {review && <DraftGridReview data={review} session={session} onStale={() => {
      setReview(undefined);
      setCommitting(false);
      setFailure("gridRecheck");
    }} onSaving={busy => {
      // Our own save also sends a live pulse. Never discard its receipt or Undo.
      if (busy) {
        active.current = null;
        setCommitting(true);
      }
      onSaving(busy);
    }} />}
  </div>;
}
