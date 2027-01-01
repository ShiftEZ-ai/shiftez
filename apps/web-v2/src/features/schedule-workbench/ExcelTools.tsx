import { useEffect, useState } from "react";
import { getSessionSignal } from "../../core/api/client";
import type { Session } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { listenForChanges } from "../../core/live/events";
import { Button, Dialog } from "../../ui/primitives";
import { canExportRota, canUseWorkingCopy, RotaReport } from "./RotaReport";
import { WorkbookReturn } from "./WorkbookReturn";

export function ExcelTools({ session }: { session: Session }) {
  if (!canExportRota(session) || session.phone) return null;
  const scope = [session.orgId, session.deptId, session.id, session.billingOnly, ...session.capabilities];
  return <ScopedTools key={JSON.stringify(scope)} session={session} />;
}

function ScopedTools({ session }: { session: Session }) {
  const [exportOpen, setExportOpen] = useState(false);
  const [returnOpen, setReturnOpen] = useState(false);
  const [expired, setExpired] = useState(false);
  const [live, setLive] = useState(false);
  useEffect(() => {
    const expire = () => setExpired(true);
    const signal = getSessionSignal();
    signal.addEventListener("abort", expire);
    const stop = listenForChanges(changes => {
      if (changes?.some(change => change.scope === "access")) expire();
    }, expire, setLive);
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
      <RotaReport session={session} schedule />
      <Button variant="secondary" onClick={() => setExportOpen(false)}>{t("rotaClose")}</Button>
    </Dialog>
    {canUseWorkingCopy(session) && <>
      <Button variant="secondary" aria-haspopup="dialog" onClick={() => setReturnOpen(true)}>
        {t("excelReturn")}
      </Button>
      <Dialog open={returnOpen} onOpenChange={setReturnOpen} title={t("excelReturn")} className="v2-excel">
        {!live && <p role="status" className="text-sm">{t("excelOffline")}</p>}
        <WorkbookReturn />
        <Button variant="secondary" onClick={() => setReturnOpen(false)}>{t("rotaClose")}</Button>
      </Dialog>
    </>}
  </>;
}
