import { useEffect, useId, useRef, useState } from "react";
import type { ApiPath } from "../../contracts/openapi";
import type { ContinuityPreview, ContinuityUpload } from "../../contracts/types";
import { ApiError, getSessionSignal, request } from "../../core/api/client";
import { t } from "../../core/i18n";
import { listenForChanges } from "../../core/live/events";
import { Button, StatusBadge } from "../../ui/primitives";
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
  const [file, setFile] = useState<File>();
  const [review, setReview] = useState<ContinuityPreview>();
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const help = useId();

  useEffect(() => {
    const invalidate = () => {
      if (!active.current) return;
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
    active.current?.abort();
    active.current = null;
    setReview(undefined);
    setFile(next);
    setBusy(false);
    if (!next.size || !next.name.toLowerCase().endsWith(".xlsx")) {
      setFailure("excelWrongFile");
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
      if (!signal.aborted && !session.aborted) setReview(preview);
    } catch (error) {
      if (signal.aborted) return;
      active.current = null;
      setFailure(previewError(error));
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  const retry = file && !["excelWrongFile", "excelDenied", "rotaSignIn", "excelWrongVersion", "excelLarge"].includes(failure);
  return <div className="my-3 grid min-w-0 gap-3 text-sm">
    <div id={help}>
      <StatusBadge status="info">{t("excelPreview")}</StatusBadge>
      <p className="mt-2 text-muted"><bdi>{t("excelHelp", { work: t("excelWork") })}</bdi></p>
    </div>
    <div className="flex flex-wrap items-center gap-2">
      <label className="v2-button v2-button-primary v2-file">
        {t("excelChoose")}
        <input ref={picker} className="v2-sr-only" type="file" accept=".xlsx" autoComplete="off"
          aria-describedby={help} onChange={event => {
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
    <div ref={result} className="grid gap-2">
      <div role="status" aria-atomic="true">
        {busy ? t("excelChecking") : review && <WorkbookSummary data={review} />}
      </div>
      {review && <WorkbookReview data={review} />}
    </div>
  </div>;
}
