import { useCallback, useEffect, useRef, useState } from "react";
import { getSessionSignal } from "../../core/api/client";
import { can, type Session } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { listenForChanges } from "../../core/live/events";
import { Button, Dialog } from "../../ui/primitives";
import { canExportRota, canUseWorkingCopy, RotaReport } from "./RotaReport";
import { DraftGridReturn } from "./DraftGridReturn";
import { WorkbookReturn } from "./WorkbookReturn";

type Props = { session: Session; activeDraft?: boolean };

export function ExcelTools({ session, activeDraft }: Props) {
  if (!canExportRota(session) || session.phone) return null;
  const scope = [session.orgId, session.deptId, session.id, session.billingOnly, ...session.capabilities];
  return <ScopedTools key={JSON.stringify(scope)} session={session} activeDraft={activeDraft} />;
}

function ScopedTools({ session, activeDraft }: Props) {
  const published = canUseWorkingCopy(session);
  const draft = !session.billingOnly && ["planning.read", "planning.draft", "shift.update", "shift.undo_batch"]
    .every(permission => can(session, permission));
  const [choice, choose] = useState<"published" | "draft">();
  const mode = draft ? choice ?? (activeDraft || !published ? "draft" : "published") : undefined;
  const [saving, setSaving] = useState(false);
  const locked = useRef(false);
  const onSaving = (value: boolean) => { locked.current = value; setSaving(value); };
  const switcher = draft && published && <div role="group" aria-label={t("gridType")}
    className="mt-3 flex flex-wrap gap-2">
    {(["published", "draft"] as const).map(kind =>
      <Button key={kind} aria-pressed={mode === kind} disabled={saving}
        variant={mode === kind ? "primary" : "secondary"} onClick={() => choose(kind)}>
        {t(kind === "published" ? "gridPublished" : "gridDraft")}
      </Button>)}
  </div>;
  const [exportOpen, setExportOpen] = useState(false);
  const [returnOpen, setReturnOpen] = useState(false);
  const changeReturn = useCallback((open: boolean) => {
    if (!locked.current) setReturnOpen(open);
  }, []);
  const [expired, setExpired] = useState(false);
  useEffect(() => {
    const expire = () => setExpired(true);
    const signal = getSessionSignal();
    signal.addEventListener("abort", expire);
    const stop = listenForChanges(changes => {
      if (changes?.some(change => change.scope === "access")) expire();
    }, expire);
    return () => {
      signal.removeEventListener("abort", expire);
      stop();
    };
  }, []);

  if (expired) return <p role="alert">{t("excelAccessChanged")}</p>;
  return <>
    <Button variant="secondary" aria-haspopup="dialog" onClick={() => setExportOpen(true)}>
      {t("rotaExport")}
    </Button>
    <Dialog open={exportOpen} onOpenChange={setExportOpen} title={t("rotaExport")} className="v2-excel">
      {switcher}
      <RotaReport key={mode} session={session} schedule mode={mode} />
      <Button variant="secondary" onClick={() => setExportOpen(false)}>{t("rotaClose")}</Button>
    </Dialog>
    {(published || draft) && <>
      <Button variant="secondary" aria-haspopup="dialog" onClick={() => { choose(mode); setReturnOpen(true); }}>
        {t("excelReturn")}
      </Button>
      <Dialog open={returnOpen} initialFocus="input[type=file]" onOpenChange={changeReturn} title={t("excelReturn")} className="v2-excel">
        {switcher}
        {mode === "draft" ? <DraftGridReturn session={session} onSaving={onSaving} /> : <WorkbookReturn />}
        <Button variant="secondary" disabled={saving} onClick={() => setReturnOpen(false)}>{t("rotaClose")}</Button>
      </Dialog>
    </>}
  </>;
}
