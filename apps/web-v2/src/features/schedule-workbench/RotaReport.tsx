import { useEffect, useId, useRef, useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { can, useSession, type Session } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { listenForChanges } from "../../core/live/events";
import { scopedKey } from "../../core/query/client";
import { Button } from "../../ui/primitives";
import { accessRefused, loadPublications, useWorkspaces } from "./api";
import { downloadReport, downloadWorkingCopy, draftOptions, publishedOptions, reportError } from "./reportDownload";

export function canExportRota(session?: Session) {
  return !session?.supportMode && can(session, "schedule.read_team") &&
    (can(session, "planning.read") || can(session, "publications.read_team"));
}

export function canUseWorkingCopy(session?: Session) {
  return canExportRota(session) && can(session, "planning.draft") && can(session, "publications.read_team") &&
    !session?.phone && !session?.billingOnly;
}

export function RotaReport({ session: provided, schedule = false }: { session?: Session; schedule?: boolean }) {
  const context = useSession();
  const session = provided ?? context.session;
  if (!session || !canExportRota(session)) return <p role="alert">{t("rotaDenied")}</p>;
  const working = schedule && canUseWorkingCopy(session);
  const scope = [session.orgId, session.deptId, session.id, working, ...session.capabilities];
  return <ReportPicker key={JSON.stringify(scope)} session={session} working={working} />;
}

function ReportPicker({ session, working }: { session: Session; working: boolean }) {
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
    if (!working) return;
    const moved = () => {
      pending.current?.abort();
      setFailure("rotaChanged");
    };
    return listenForChanges(changes => {
      if ((!changes && key) || changes?.some(change => change.scope === "publication")) moved();
    }, moved);
  }, [working, key]);

  const drafts = useWorkspaces(session);
  const published = useInfiniteQuery({
    queryKey: scopedKey(session.orgId, session.deptId, "schedule-workbench", session.id, "publications"),
    enabled: can(session, "publications.read_team"),
    initialPageParam: null as number | null,
    queryFn: ({ signal, pageParam }) => loadPublications(signal, pageParam),
    getNextPageParam: page => page.next_before_sequence,
  });
  const denied = [drafts.error, published.error].some(accessRefused) || ["rotaDenied", "rotaSignIn"].includes(failure);
  useEffect(() => { if (denied) pending.current?.abort(); }, [denied]);
  if (denied) return <p role="alert">{t(failure === "rotaSignIn" ? failure : "excelAccessChanged")}</p>;
  const options = [
    ...(drafts.isSuccess && can(session, "planning.read")
      ? drafts.data.pages.flatMap(page => page.workspaces.flatMap(draftOptions)) : []),
    ...(published.data && can(session, "publications.read_team")
      ? published.data.pages.flatMap(page => page.publications.flatMap(publishedOptions)) : []),
  ];
  const selected = options.find(option => option.key === key);
  const current = selected?.source.kind === "published" && selected.source.current ? selected.source : null;
  const loading = drafts.isFetching || published.isFetching;
  const error = failure || (published.isFetchNextPageError ? "excelOlderFailed"
    : drafts.isError || published.isError ? "rotaLoadFailed"
    : key && !selected ? "rotaChanged" : "");
  const reloadRequired = ["rotaChanged", "rotaMissing"].includes(failure);
  const empty = !options.length && !loading && !error && !drafts.hasNextPage && !published.hasNextPage;
  const reload = () => {
    setFailure("");
    setSent(false);
    setKey("");
    const { refetch: reloadDrafts } = drafts;
    const { refetch: reloadPublished } = published;
    if (can(session, "planning.read")) void reloadDrafts();
    if (can(session, "publications.read_team")) void reloadPublished();
  };

  async function loadOlder() {
    const trigger = document.activeElement;
    const page = await published.fetchNextPage();
    if (document.activeElement === document.body || (!page.isError && document.activeElement === trigger)) picker.current?.focus();
  }

  async function download(kind: "report" | "working") {
    if (!selected || pending.current || (kind === "working" && (!working || !current))) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(kind);
    setFailure("");
    setSent(false);
    try {
      if (kind === "working" && current) await downloadWorkingCopy(current, controller.signal);
      else await downloadReport(selected.source, controller.signal);
      setSent(true);
    } catch (reason) {
      if (controller.signal.aborted) return;
      const code = reportError(reason);
      setFailure(kind === "working" && code === "rotaFailed" ? "excelDownloadFailed" : code);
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
        {t("rotaScope")}
      </div>
      <div className="flex flex-wrap gap-2">
        <Button variant="primary" busy={busy === "report"} disabled={!!busy || !selected || reloadRequired}
          disabledWhy={reloadRequired ? t(failure) : !selected ? t("rotaChoose") : undefined} aria-describedby={scopeId}
          onClick={() => download("report")}>{t("rotaDownload")}</Button>
        {drafts.hasNextPage && <Button variant="secondary" disabled={loading || !!busy}
          onClick={() => void drafts.fetchNextPage()}>{t("rotaMore")}</Button>}
        {published.hasNextPage && <Button variant="secondary" disabled={loading || !!busy}
          onClick={loadOlder}>{t(published.isFetchNextPageError ? "excelRetryOlder" : "excelOlder")}</Button>}
        {((error && error !== "excelOlderFailed") || empty) && <Button variant="secondary" disabled={loading || !!busy}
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
