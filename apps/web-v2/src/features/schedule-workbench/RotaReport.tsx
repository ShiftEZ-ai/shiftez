import { useEffect, useId, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { can, useSession, type Session } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { scopedKey } from "../../core/query/client";
import { Button } from "../../ui/primitives";
import { loadPublications, useWorkspaces } from "./api";
import { downloadReport, draftOptions, publishedOptions, reportError } from "./reportDownload";

export function canExportRota(session?: Session) {
  return !session?.supportMode && can(session, "schedule.read_team") &&
    (can(session, "planning.read") || can(session, "publications.read_team"));
}

export function RotaReport({ session: provided }: { session?: Session }) {
  const context = useSession();
  const session = provided ?? context.session;
  if (!session || !canExportRota(session)) return <p role="alert">{t("rotaDenied")}</p>;
  const scope = [session.orgId, session.deptId, session.id, ...session.capabilities];
  return <ReportPicker key={JSON.stringify(scope)} session={session} />;
}

function ReportPicker({ session }: { session: Session }) {
  const scopeId = useId();
  const [key, setKey] = useState("");
  const [failure, setFailure] = useState("");
  const [sent, setSent] = useState(false);
  const [busy, setBusy] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  const drafts = useWorkspaces(session);
  const published = useQuery({
    queryKey: scopedKey(session.orgId, session.deptId, "schedule-workbench", session.id, "publications"),
    enabled: can(session, "publications.read_team"),
    queryFn: ({ signal }) => loadPublications(signal),
  });
  const options = [
    ...(drafts.isSuccess && can(session, "planning.read")
      ? drafts.data.pages.flatMap(page => page.workspaces.flatMap(draftOptions)) : []),
    ...(published.isSuccess && can(session, "publications.read_team")
      ? published.data.publications.flatMap(publishedOptions) : []),
  ];
  const selected = options.find(option => option.key === key);
  const loading = drafts.isFetching || published.isFetching;
  const error = failure || (drafts.isError || published.isError ? "rotaLoadFailed"
    : key && !selected ? "rotaChanged" : "");
  const reloadRequired = ["rotaChanged", "rotaMissing", "rotaDenied", "rotaSignIn"].includes(failure);
  const empty = !options.length && !loading && !error;
  const reload = () => {
    setFailure("");
    setSent(false);
    setKey("");
    const { refetch: reloadDrafts } = drafts;
    const { refetch: reloadPublished } = published;
    if (can(session, "planning.read")) void reloadDrafts();
    if (can(session, "publications.read_team")) void reloadPublished();
  };

  async function download() {
    if (!selected || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setFailure("");
    setSent(false);
    try {
      await downloadReport(selected.source, controller.signal);
      setSent(true);
    } catch (reason) {
      setFailure(reportError(reason));
    } finally {
      pending.current = null;
      setBusy(false);
    }
  }

  return (
    <div className="my-3 grid min-w-0 max-w-xl gap-3">
      <label className="grid min-w-0 gap-1">
        {t("rotaSource")}
        <select className="v2-input min-w-0" aria-describedby={scopeId}
          value={selected?.key ?? ""} disabled={busy || reloadRequired}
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
        <Button variant="primary" busy={busy} disabled={!selected || reloadRequired}
          disabledWhy={reloadRequired ? t(failure) : !selected ? t("rotaChoose") : undefined} aria-describedby={scopeId}
          onClick={download}>{t("rotaDownload")}</Button>
        {drafts.hasNextPage && <Button variant="secondary" disabled={loading || busy}
          onClick={() => void drafts.fetchNextPage()}>{t("rotaMore")}</Button>}
        {(error || empty) && <Button variant="secondary" disabled={loading || busy}
          onClick={reload}>{t("rotaReload")}</Button>}
      </div>
      {error && <p role="alert" className="text-sm text-err">{t(error)}</p>}
      <span role="status" className="text-sm text-muted">
        {busy ? t("rotaBusy") : loading ? t("rotaLoading") : empty ? t("rotaEmpty")
          : sent && !error ? t("rotaSent") : ""}
      </span>
    </div>
  );
}
