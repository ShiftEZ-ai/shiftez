import { useMemo, useState } from "react";
import { Button, Dialog, StatusBadge } from "../../ui/primitives";
import { RotaReport, canExportRota } from "./RotaReport";
import { t } from "../../core/i18n";
import { can, usePhoneViewport, useSession, type Session } from "../../core/auth/session";
import { actionForRevisionRefusal } from "./model/editReducer";
import {
  createViewStore,
  selectView,
  viewFromUrl,
  viewUrl,
  type ScheduleSnapshot,
  type ScheduleViewId,
} from "./model";
import { ViewTabs, ScheduleGrid } from "./views";
import {
  FreshnessBadge,
  IssueList,
  DraftActions,
  SolverReceipt,
} from "./workflows";
import {
  PeopleBench,
  PublishedAmendments,
  SessionPanelHost,
} from "./interactions";
import { changeDraft } from "./workflows/draftLifecycle";
import { startAutoSchedule, type SolverStatus } from "./workflows/autoSchedule";
import { isStaleRevision, sendScheduleCommand, useScheduleData } from "./api";

interface ScheduleWorkbenchProps {
  session?: Session;
}

function emptySnapshot(): ScheduleSnapshot {
  return {
    revision: 1,
    status: "published",
    findingsNow: null as unknown as number,
    coverageNow: null as unknown as number,
    people: [],
    sessions: [],
    assignments: [],
    issues: [],
  };
}

export default function ScheduleWorkbench({
  session: sessionProp,
}: ScheduleWorkbenchProps = {}) {
  const query =
    typeof window === "undefined"
      ? new URLSearchParams()
      : new URLSearchParams(window.location.search);
  const rota = query.get("rota") ?? undefined;
  const { session } = useSession();
  const data = useScheduleData(sessionProp ?? session, rota);
  const [exportOpen, setExportOpen] = useState(false);
  const [store, setStore] = useState(() =>
    createViewStore({ active: viewFromUrl(query.toString()) ?? "week" }),
  );
  const [selected, setSelected] = useState<string>();
  const [solverStatus, setSolverStatus] = useState<SolverStatus>();
  const [editSignal, setEditSignal] = useState(0);
  const [staleMessage, setStaleMessage] = useState<string>();
  const phone = usePhoneViewport(data.session?.billingOnly);
  const snapshot = data.snapshot ?? emptySnapshot();
  const approval = query.get("approve");
  const setView = (view: ScheduleViewId) => {
    setStore((current) => selectView(current, view));
    if (typeof window !== "undefined")
      window.history.replaceState(
        null,
        "",
        viewUrl(window.location.search, view),
      );
  };
  const writeAllowed = can(data.session, "planning.draft");
  const readAllowed = can(data.session, "schedule.read_team");
  const shiftCreateAllowed = can(data.session, "shift.create");
  const shiftUpdateAllowed = can(data.session, "shift.update");
  const shiftActionAllowed = can(data.session, "shift.action");
  const publishAllowed = can(data.session, "workspace.publish");
  const archiveAllowed = can(data.session, "workspace.archive");
  const workspaceId = data.workspaces[0]?.id ?? rota;
  const onError = (error: unknown) => {
    const action = actionForRevisionRefusal(
      error as { code?: string; status?: number; message?: string },
    );
    if (action?.type === "stale" || isStaleRevision(error))
      setStaleMessage(
        action?.type === "stale"
          ? (action.message ??
              "This schedule changed. Reload it before saving again.")
          : "This schedule changed. Reload it before saving again.",
      );
  };
  const mutate = () => setEditSignal((value) => value + 1);
  const runAutoSchedule = () => {
    if (!workspaceId) return;
    mutate();
    void startAutoSchedule({ rotaId: workspaceId, revision: data.revision })
      .then((receipt) => setSolverStatus(receipt.status))
      .catch(onError);
  };
  const submitForApproval = () => {
    mutate();
    if (!workspaceId) return;
    void sendScheduleCommand({
      kind: "workspace.submit",
      targetId: workspaceId,
      expectedRevision: data.revision,
      payload: { workspace_id: workspaceId },
    }).catch(onError);
  };
  const undoAmendment = () => {
    mutate();
    if (!workspaceId) return;
    void sendScheduleCommand({
      kind: "workspace.undo",
      targetId: workspaceId,
      expectedRevision: data.revision,
      payload: { workspace_id: workspaceId },
    }).catch(onError);
  };
  const draftAction = (action: "new" | "fork" | "share" | "archive") => {
    mutate();
    if (!workspaceId) return;
    const kind = action === "new" ? "new" : action;
    void changeDraft(kind, workspaceId, {}, data.revision).catch(onError);
  };
  const recovery = () => {
    setStaleMessage(undefined);
    void data.snapshot;
  };
  const content = useMemo(() => {
    if (data.isLoading) return <p role="status">Loading schedule…</p>;
    if (data.error || (data.session && !readAllowed))
      return (
        <div
          role="alert"
          className="rounded-panel border border-line bg-surface p-3"
        >
          {data.session && !readAllowed
            ? "You do not have schedule.read_team permission."
            : "Could not load the schedule. Try again after checking your connection."}
        </div>
      );
    if (!data.snapshot)
      return <p role="status">No published schedule is available.</p>;
    return null;
  }, [data.error, data.isLoading, data.snapshot, data.session, readAllowed]);
  if (content)
    return (
      <section aria-labelledby="v2-schedule-title" className="space-y-3">
        <h1 id="v2-schedule-title" className="text-xl font-semibold">
          Schedule workbench
        </h1>
        {content}
      </section>
    );
  return (
    <SessionPanelHost sessions={snapshot.sessions}>
      <section aria-labelledby="v2-schedule-title" className="space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 id="v2-schedule-title" className="text-xl font-semibold">
              Schedule workbench
            </h1>
            <p className="text-sm text-muted">
              {phone
                ? (snapshot.status === "published" ? "Published schedule" : t("rotaDraft"))
                : "Plan, review, and publish a safe rota."}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <FreshnessBadge
              snapshot={snapshot}
              editSignal={editSignal}
              onEdit={mutate}
            />
            <StatusBadge
              status={snapshot.status === "published" ? "ok" : "warn"}
            >
              {snapshot.status === "published" ? "Published" : "Draft"}
            </StatusBadge>
          </div>
        </div>
        {staleMessage ? (
          <div
            role="alert"
            className="rounded-panel border border-line bg-surface p-3"
          >
            <p>{staleMessage}</p>
            <Button variant="secondary" onClick={recovery}>
              Reload schedule
            </Button>
          </div>
        ) : null}
        {approval ? (
          <div
            role="status"
            className="rounded-panel border border-line bg-surface p-3"
          >
            Approval review for <bdi>{approval}</bdi>
          </div>
        ) : null}
        {phone ? (
          <div className="flex flex-wrap gap-2">
            <Button
              variant="secondary"
              disabled={!writeAllowed}
              disabledWhy="You do not have permission to fix this schedule."
              onClick={mutate}
            >
              Fix list
            </Button>
            <Button
              variant="secondary"
              disabled={!writeAllowed}
              disabledWhy="You do not have permission to amend this schedule."
              onClick={mutate}
            >
              Replace
            </Button>
            <Button
              variant="secondary"
              disabled={!writeAllowed}
              disabledWhy="You do not have permission to record an absence."
              onClick={mutate}
            >
              Mark absent
            </Button>
          </div>
        ) : (
          <>
            <ViewTabs
              active={store.active}
              onChange={setView}
              saved={data.savedViews}
            />
            <div className="flex flex-wrap gap-2">
              <DraftActions
                onAction={draftAction}
                canWrite={writeAllowed}
                canArchive={archiveAllowed}
              />
              <Button
                variant="secondary"
                disabled={!writeAllowed}
                disabledWhy="You need planning.draft permission to auto-schedule."
                onClick={runAutoSchedule}
              >
                Auto-schedule
              </Button>
              <Button
                variant="secondary"
                disabled={!publishAllowed}
                disabledWhy="You need workspace.publish permission to publish."
                onClick={mutate}
              >
                Publish
              </Button>
              <Button variant="secondary" onClick={() => window.print()}>
                {t("rotaPrint")}
              </Button>
              {canExportRota(data.session) && (
                <Button variant="secondary" aria-haspopup="dialog" onClick={() => setExportOpen(true)}>
                  {t("rotaExport")}
                </Button>
              )}
              <Dialog open={exportOpen} onOpenChange={setExportOpen} title={t("rotaExport")}>
                <RotaReport session={data.session} />
                <Button variant="secondary" onClick={() => setExportOpen(false)}>
                  {t("rotaClose")}
                </Button>
              </Dialog>
            </div>
          </>
        )}
        {selected ? (
          <p role="status" className="text-sm text-muted">
            Selected session {selected}
          </p>
        ) : null}
        <ScheduleGrid
          snapshot={snapshot}
          view={
            phone ? (store.active === "day" ? "day" : "week") : store.active
          }
          onSelect={setSelected}
        />
        {!phone ? (
          <>
            <div className="grid gap-3 lg:grid-cols-2">
              <PeopleBench
                options={snapshot.people.map((person) => ({
                  person,
                  available: !person.unavailable,
                  reason: person.unavailable ? "Unavailable" : undefined,
                }))}
                workspaceId={workspaceId}
                session={snapshot.sessions[0]}
                revision={snapshot.revision}
                canWrite={shiftUpdateAllowed}
                onAssign={mutate}
                onError={onError}
              />
              <IssueList issues={snapshot.issues ?? []} />
            </div>
            <PublishedAmendments
              amendments={[]}
              workspaceId={workspaceId}
              revision={snapshot.revision}
              onUndo={undoAmendment}
              onSend={submitForApproval}
              onError={onError}
            />
          </>
        ) : (
          <IssueList issues={snapshot.issues ?? []} />
        )}
        {solverStatus ? <SolverReceipt status={solverStatus} /> : null}
        <div
          className="sr-only"
          aria-label={`Permissions ${readAllowed ? "schedule.read_team" : ""} ${writeAllowed ? "planning.draft" : ""} ${shiftCreateAllowed ? "shift.create" : ""} ${shiftUpdateAllowed ? "shift.update" : ""} ${shiftActionAllowed ? "shift.action" : ""} ${publishAllowed ? "workspace.publish" : ""} ${archiveAllowed ? "workspace.archive" : ""}`}
        >
          {archiveAllowed ? "Archive enabled" : "Archive unavailable"}
        </div>
      </section>
    </SessionPanelHost>
  );
}
