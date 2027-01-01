import { useEffect, useId, useRef, useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { DRAFT_GRID_DOWNLOAD_PATH, type DraftGridInput } from "../../contracts/types";
import { can, useSession, type Session } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { listenForChanges } from "../../core/live/events";
import { scopedKey } from "../../core/query/client";
import { Button } from "../../ui/primitives";
import { loadPublications, useWorkspaces } from "./api";
import { DraftGridDownload } from "./DraftGridDownload";
import { downloadExcel, downloadReport, downloadWorkingCopy, draftOptions, publishedOptions, reportError } from "./reportDownload";

export function canExportRota(session?: Session) {
  return !session?.supportMode && can(session, "schedule.read_team") &&
    (can(session, "planning.read") || can(session, "publications.read_team"));
}

export function canUseWorkingCopy(session?: Session) {
  return canExportRota(session) && can(session, "planning.draft") && can(session, "publications.read_team") &&
    !session?.phone && !session?.billingOnly;
}

type WorkbookScope = { mode?: "published" | "draft" };
export function RotaReport({ session: provided, schedule = false, mode }:
  WorkbookScope & { session?: Session; schedule?: boolean }) {
  const context = useSession();
  const session = provided ?? context.session;
  if (!session || !canExportRota(session)) return <p role="alert">{t("rotaDenied")}</p>;
  const working = mode !== "draft" && schedule && canUseWorkingCopy(session);
  const scope = [session.orgId, session.deptId, session.id, working, ...session.capabilities];
  return <ReportPicker key={JSON.stringify(scope)} session={session} working={working} mode={mode} />;
}

function ReportPicker({ session, working, mode }:
  WorkbookScope & { session: Session; working: boolean }) {
  const scopeId = useId();
  const workingId = useId();
  const picker = useRef<HTMLSelectElement>(null);
  const [key, setKey] = useState("");
  const [failure, setFailure] = useState("");
  const [sent, setSent] = useState(false);
  const [busy, setBusy] = useState<"report" | "working">();
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  useEffect(() => {
    if (!working && mode !== "draft") return;
    const moved = () => {
      pending.current?.abort();
      setFailure("rotaChanged");
    };
    return listenForChanges(changes => {
      if ((!changes && key) || changes?.some(change => mode === "draft" ? change.scope === "workspace" : change.scope === "publication")) moved();
    }, moved);
  }, [working, key, mode]);

  const drafts = useWorkspaces(mode === "published" ? undefined : session);
  const published = useInfiniteQuery({
    queryKey: scopedKey(session.orgId, session.deptId, "schedule-workbench", session.id, "publications"),
    enabled: mode !== "draft" && can(session, "publications.read_team"),
    initialPageParam: null as number | null,
    queryFn: ({ signal, pageParam }) => loadPublications(signal, pageParam),
    getNextPageParam: page => page.next_before_sequence,
  });
  const options = [
    ...(mode !== "published" && drafts.isSuccess && can(session, "planning.read")
      ? drafts.data.pages.flatMap(page => page.workspaces.flatMap(draftOptions)) : []),
    ...(mode !== "draft" && published.isSuccess && can(session, "publications.read_team")
      ? published.data.pages.flatMap(page => page.publications.flatMap(publishedOptions)) : []),
  ];
  const selected = options.find(option => option.key === key);
  const current = selected?.source.kind === "published" && selected.source.current ? selected.source : null;
  const loading = drafts.isFetching || (mode !== "draft" && published.isFetching);
  const error = failure || (drafts.isError || (mode !== "draft" && published.isError) ? "rotaLoadFailed"
    : key && !selected ? "rotaChanged" : "");
  const reloadRequired = ["rotaChanged", "rotaMissing", "rotaDenied", "rotaSignIn"].includes(failure);
  const empty = !options.length && !loading && !error && !drafts.hasNextPage && (mode === "draft" || !published.hasNextPage);
  const reload = () => {
    setFailure("");
    setSent(false);
    setKey("");
    const { refetch: reloadDrafts } = drafts;
    const { refetch: reloadPublished } = published;
    if (mode !== "published" && can(session, "planning.read")) void reloadDrafts();
    if (mode !== "draft" && can(session, "publications.read_team")) void reloadPublished();
  };

  async function loadOlder() {
    await published.fetchNextPage();
    if (document.activeElement === document.body) picker.current?.focus();
  }

  async function download(kind: "report" | "working", grid?: DraftGridInput) {
    if (!selected || pending.current || (kind === "working" && !grid && (!working || !current))) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(kind);
    setFailure("");
    setSent(false);
    try {
      if (grid) await downloadExcel(DRAFT_GRID_DOWNLOAD_PATH, grid, "draft-grid.xlsx", controller.signal);
      else if (kind === "working" && current) await downloadWorkingCopy(current, controller.signal);
      else await downloadReport(selected.source, controller.signal);
      setSent(true);
    } catch (reason) {
      if (controller.signal.aborted) return;
      const code = reportError(reason);
      setFailure(kind === "working" && code === "rotaFailed"
        ? grid ? "gridDownloadFailed" : "excelDownloadFailed" : code);
    } finally {
      pending.current = null;
      setBusy(undefined);
    }
  }

  return (
    <div className="my-3 grid min-w-0 max-w-xl gap-3">
      <label className="grid min-w-0 gap-1">
        {t("rotaSource")}
        <select ref={picker} className="v2-input min-w-0" aria-describedby={scopeId}
          value={selected?.key ?? ""} disabled={!!busy || reloadRequired}
          onChange={event => { setKey(event.target.value); setFailure(""); setSent(false); }}>
          <option value="">{t("rotaChoose")}</option>
          {options.map(option => <option key={option.key} value={option.key}>{option.label}</option>)}
        </select>
      </label>
      <div id={scopeId} className="text-sm text-muted">
        {selected && <p className="break-words font-medium"><bdi>{selected.label}</bdi></p>}
        {mode !== "draft" && t("rotaScope")}
      </div>
      {mode === "draft" && selected?.source.kind === "draft" && !reloadRequired &&
        (selected.editable ? <DraftGridDownload key={selected.key} source={selected.source}
          start={selected.start} end={selected.end} disabled={!!busy} busy={busy === "working"}
          onDownload={grid => download("working", grid)} /> :
          <p role="status">{t("gridClosed")}</p>)}
      {mode === "draft" && <p className="border-t border-line pt-3 text-sm text-muted">{t("rotaScope")}</p>}
      <div className="flex flex-wrap gap-2">
        <Button variant={mode === "draft" ? "secondary" : "primary"} busy={busy === "report"} disabled={!!busy || !selected || reloadRequired}
          disabledWhy={reloadRequired ? t(failure) : !selected ? t("rotaChoose") : undefined} aria-describedby={scopeId}
          onClick={() => download("report")}>{t("rotaDownload")}</Button>
        {drafts.hasNextPage && <Button variant="secondary" disabled={loading || !!busy}
          onClick={() => void drafts.fetchNextPage()}>{t("rotaMore")}</Button>}
        {mode !== "draft" && published.hasNextPage && <Button variant="secondary" disabled={loading || !!busy}
          onClick={loadOlder}>{t("excelOlder")}</Button>}
        {(error || empty) && <Button variant="secondary" disabled={loading || !!busy}
          onClick={reload}>{t("rotaReload")}</Button>}
      </div>
      {working && <section className="grid justify-items-start gap-2 border-t border-line pt-3">
        <h3 className="font-semibold">{t("excelWork")}</h3>
        <p id={workingId} className="text-sm text-muted">
          {t(current ? "excelScope" : "excelCurrent")}
        </p>
        <Button variant="secondary" busy={busy === "working"} disabled={!!busy || !current || reloadRequired}
          aria-describedby={workingId} disabledWhy={reloadRequired ? t(failure) : undefined}
          onClick={() => download("working")}>{t("excelDownload")}</Button>
      </section>}
      {error && <p role="alert" className="text-sm text-err">{t(error)}</p>}
      <span role="status" className="text-sm text-muted">
        {busy ? t(busy === "working" ? "excelBusy" : "rotaBusy") : loading ? t("rotaLoading") : empty ? t("rotaEmpty")
          : sent && !error ? t("rotaSent") : ""}
      </span>
    </div>
  );
}
