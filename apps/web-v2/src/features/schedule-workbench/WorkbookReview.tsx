import { type ReactNode, useEffect, useId, useMemo, useRef, useState } from "react";
import { PUBLICATION_CHANGE_LIMIT, type ContinuityChoice, type ContinuitySelection, type ContinuityStaged } from "../../contracts/types";
import type { ContinuityIssue, ContinuityPreview, ContinuityRow } from "../../contracts/types";
import { switchToClassic } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { Button, Checkbox, StatusBadge } from "../../ui/primitives";
import { selectedRows } from "./workbookSelection";
import { rotaDates } from "./reportDownload";

const action = { replace: "excelReplace", absent: "excelAbsent", extra: "excelExtra" } satisfies Record<ContinuityRow["action"], string>;
type Absence = Exclude<NonNullable<ContinuityChoice["decision"]>, "worked_duty">;
const categories = {
  not_absent: "excelNotAbsent", sick: "excelSick", leave: "excelLeave",
  emergency: "excelEmergency", other: "excelOther",
} satisfies Record<Absence, string>;

function Decision({ row, value, choose, disabled }: {
  row: ContinuityRow; value?: ContinuityChoice; choose: (choice?: ContinuityChoice) => void; disabled: boolean;
}) {
  const number = t("excelRow", { row: row.row });
  const worked = row.required_decision === "worked_duty";
  if (worked || row.action === "extra") {
    return <Checkbox checked={!!value} disabled={disabled} className="cursor-pointer"
      label={<><span className="v2-sr-only">{number} · </span>
        {worked ? t("excelWorked", { person: `\u2068${row.after}\u2069` }) : t("excelInclude")}</>}
      onCheckedChange={checked => choose(!checked ? undefined : worked
        ? { row: row.row, decision: "worked_duty" } : { row: row.row })} />;
  }
  return <label className="grid min-w-0 gap-1">
    <span><span className="v2-sr-only">{number} · </span>
      {t(row.action === "replace" ? "excelDecide" : "excelCategory")}</span>
    <select className="v2-input min-w-0" disabled={disabled} value={value?.decision ?? ""}
      onChange={event => {
        const decision = event.target.value as Absence;
        choose(decision ? { row: row.row, decision } : undefined);
      }}>
      <option value="">{t("excelSkip")}</option>
      {Object.entries(categories).map(([key, label]) => (key !== "not_absent" || row.action === "replace") &&
        <option key={key} value={key}>{t(label)}</option>)}
    </select>
  </label>;
}

const blocker = {
  no_current_publication: "excelNoCurrent", pending_review: "excelPending", unsent_changes: "excelUnsent",
} satisfies Record<NonNullable<ContinuityPreview["stage_blocker"]>, string>;

function Change({ row, dates }: { row: ContinuityRow; dates: Intl.DateTimeFormat }) {
  const linked = row.related_rows.filter(value => value !== row.row);
  return <>
    <div className="flex flex-wrap items-center gap-2">
      <strong>{t("excelRow", { row: row.row })} · {t(action[row.action])}</strong>
      {row.timing && row.timing !== "future" &&
        <StatusBadge status="warn">{t(row.timing === "ended" ? "excelEnded" : "excelStarted")}</StatusBadge>}
    </div>
    {row.message && <p className="font-medium"><bdi>{row.message}</bdi></p>}
    <p><bdi>{dates.formatRange(new Date(row.start), new Date(row.end))}</bdi></p>
    <p className="text-muted"><bdi>{[row.duty, row.location, row.services].filter(Boolean).join(" · ")}</bdi></p>
    <dl className="my-1 grid grid-cols-2 gap-2 bg-subtle p-2">
      <div><dt className="text-muted">{t("excelBefore")}</dt>
        <dd><bdi>{row.before ?? t(row.action === "extra" ? "excelTeam" : "excelUnknown")}</bdi></dd></div>
      <div><dt className="text-muted">{t("excelAfter")}</dt>
        <dd><bdi>{row.after ?? t(row.action === "absent" ? "excelAbsent" : "excelUnknown")}</bdi></dd></div>
    </dl>
    {!!row.changed.length && <p>{t("excelChangedSince")} · <bdi>{row.changed.map(s => s.replaceAll("_", " ")).join(", ")}</bdi></p>}
    {!!linked.length && <p>{t("excelLinked")} · <bdi>{linked.join(", ")}</bdi></p>}
  </>;
}

const pageSize = 20;

function Group({ title, rows, dates, control, collapsed = false }: {
  title: string; rows: (ContinuityIssue | ContinuityRow)[]; dates: Intl.DateTimeFormat; collapsed?: boolean;
  control?: (row: ContinuityRow) => ReactNode;
}) {
  const [open, setOpen] = useState(!collapsed);
  const [start, setStart] = useState(0);
  const toggle = useRef<HTMLButtonElement>(null);
  const id = useId();
  if (!rows.length) return null;
  const end = Math.min(rows.length, start + pageSize);
  function move(next: number) {
    setStart(next);
    toggle.current?.focus();
  }
  return <section className="border-t border-line">
    <h3>
      <button ref={toggle} className="min-h-9 cursor-pointer text-start font-semibold text-accent-text hover:underline"
        type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
        {title} · {rows.length} · {t(open ? "excelHide" : "excelShow")}
      </button>
    </h3>
    <div id={id} hidden={!open}>
      {open && <>
        {rows.length > pageSize && <p className="text-muted" role="status">
          {t("excelPage", { start: start + 1, end, count: rows.length })}
        </p>}
        <ul>
          {rows.slice(start, end).map((row, index) =>
            <li key={start + index} className="grid min-w-0 gap-1 border-t border-line py-3">
              {"action" in row ? <><Change row={row} dates={dates} />{control?.(row)}</> : <>
                <strong>{row.row === null ? t("excelWorkbook") : t("excelRow", { row: row.row })}</strong>
                <p><bdi>{row.message}</bdi></p>
              </>}
            </li>)}
        </ul>
        {rows.length > pageSize && <div className="flex flex-wrap gap-2 pb-2">
          {start > 0 && <Button onClick={() => move(start - pageSize)}>{t("excelPrevious")}</Button>}
          {end < rows.length && <Button onClick={() => move(end)}>{t("excelNext")}</Button>}
        </div>}
      </>}
    </div>
  </section>;
}

export function WorkbookSummary({ data }: { data: ContinuityPreview }) {
  const { source, target, timezone, issues, held, changed, recorded, unchanged } = data;
  const attention = issues.length + held.length;
  return <div className="grid gap-2">
    <div>
      <strong><bdi>{data.source_name}</bdi></strong> · <bdi>{rotaDates(data.starts_on, data.ends_on)}</bdi>
      <p className="text-muted">
        {t("excelVersion", { version: source.sequence })}
        {target && <> · {t("excelTarget", { version: target.sequence })}</>} · <bdi>{timezone}</bdi>
      </p>
    </div>
    <div className="flex flex-wrap gap-2">
      <StatusBadge status={attention ? "warn" : "neutral"}>{t("excelAttention")} · {attention}</StatusBadge>
      <StatusBadge status="neutral">{t("excelChanged")} · {changed.length}</StatusBadge>
      <StatusBadge status="neutral">{t("excelRecorded")} · {recorded.length}</StatusBadge>
      <StatusBadge status="neutral">{t("excelUnchanged")} · {unchanged}</StatusBadge>
    </div>
  </div>;
}

type ReviewProps = {
  data: ContinuityPreview;
  staged?: ContinuityStaged;
  saving: boolean;
  uncertain: boolean;
  stage: (selection: ContinuitySelection) => void;
};

export function WorkbookReview({ data, staged, saving, uncertain, stage }: ReviewProps) {
  const { target, timezone, stage_blocker, issues, held, changed, recorded } = data;
  const [choices, setChoices] = useState(new Map<number, ContinuityChoice>());
  const [switching, setSwitching] = useState(false);
  const [switchFailed, setSwitchFailed] = useState(false);
  const status = useId();
  const submit = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (uncertain) submit.current?.focus();
  }, [uncertain]);
  const dates = useMemo(() => new Intl.DateTimeFormat(undefined, {
    timeZone: timezone, dateStyle: "medium", timeStyle: "short",
  }), [timezone]);
  const locked = switching || saving || uncertain;
  async function openClassic(swapId?: string) {
    if (locked || !target) return;
    setSwitching(true);
    setSwitchFailed(false);
    try {
      const first = staged && changed.find(row => row.row === staged.staged_rows[0]);
      await switchToClassic(swapId ? { swapId } : {
        id: staged?.publication_id ?? target.id,
        day: first?.date ?? held[0]?.date ?? changed[0]?.date ?? data.starts_on,
        changes: !!staged || stage_blocker === "unsent_changes" || stage_blocker === "pending_review",
      });
    } catch {
      setSwitchFailed(true);
      setSwitching(false);
    }
  }
  const destination = target && (held.length || changed.length || stage_blocker) ? <div>
    <Button variant="secondary" disabled={locked} autoFocus={!!staged} onClick={() => openClassic()}>
      {t(staged ? "excelReview" : "excelClassic")}
    </Button>
    {switchFailed && <p role="alert" className="text-err">{t("excelSwitchFailed")}</p>}
  </div> : null;

  const attention = [...issues, ...held];
  const swap = ({ swap_id, row, message }: ContinuityRow) => swap_id && target ?
    <Button disabled={locked} onClick={() => openClassic(swap_id)}>{t("excelSwap", { row })}</Button> :
    !message && <p>{t("excelHeld")}</p>;
  const steps = data.swap_steps && <details>
    <summary tabIndex={0} className="cursor-pointer font-medium">{t("excelSwapSteps")}</summary>
    <p><bdi>{data.swap_steps}</bdi></p>
  </details>;
  if (staged) {
    const submitted = new Set(staged.staged_rows);
    return <>
      <div className="flex flex-wrap gap-2" role="status">
        <StatusBadge status="ok">{t("excelStaged", { count: staged.staged_rows.length })}</StatusBadge>
        {staged.inputs_moved && <StatusBadge status="warn">{t("excelRecheck")}</StatusBadge>}
        {!!staged.stopping.length &&
          <StatusBadge status="warn">{t("excelChecks", { count: staged.stopping.length })}</StatusBadge>}
        {!!staged.absence_open_points.length &&
          <StatusBadge status="warn">{t("excelOpenPoints", { count: staged.absence_open_points.length })}</StatusBadge>}
      </div>
      {destination}
      {steps}
      <Group title={t("excelAttention")} rows={attention} dates={dates} control={swap} collapsed />
      <Group title={t("excelNotSelected")} rows={changed.filter(row => !submitted.has(row.row))} dates={dates} collapsed />
      <Group title={t("excelSubmitted")} rows={changed.filter(row => submitted.has(row.row))} dates={dates} collapsed />
      <Group title={t("excelRecorded")} rows={recorded} dates={dates} collapsed />
    </>;
  }

  const editable = target && !stage_blocker && changed.length > 0;
  const { rows, missing, overLimit } = selectedRows(changed, choices);
  const limit = PUBLICATION_CHANGE_LIMIT;
  const reason = overLimit ? t("excelMaximum", { count: limit }) :
    missing.length ? t("excelMissing", { rows: missing.join(", ") }) : "";
  const control = editable ? (row: ContinuityRow) =>
    <Decision row={row} value={choices.get(row.row)} disabled={locked}
      choose={choice => {
        const next = new Map(choices);
        if (choice) next.set(row.row, choice);
        else next.delete(row.row);
        setChoices(next);
      }} /> : undefined;
  return <div className="grid gap-2">
    {stage_blocker && <p className="font-medium">{t(blocker[stage_blocker])}</p>}
    {destination}
    {steps}
    <Group title={t("excelAttention")} rows={attention} dates={dates} control={swap} />
    <Group title={t("excelHistory")} rows={changed.filter(row => row.timing === "ended")} dates={dates} control={control} />
    <Group title={t("excelUpcoming")} rows={changed.filter(row => row.timing === "future")} dates={dates} control={control} />
    {!attention.length && !changed.length && <p>{t(recorded.length ? "excelNoNew" : "excelNone")}</p>}
    <Group title={t("excelRecorded")} rows={recorded} dates={dates} collapsed />
    {editable && <div className="grid gap-2 border-t border-line pt-3">
      <div id={status} role="status" aria-atomic="true">
        {t("excelSelected", { count: rows.length, limit })}
        {reason && <p className="text-err">{reason}</p>}
      </div>
      {uncertain && <p role="alert" className="text-err">{t("excelUncertain")}</p>}
      <Button ref={submit} variant="primary" busy={saving} disabled={switching || !rows.length || !!reason}
        aria-describedby={status} onClick={() => stage({ fingerprint: data.fingerprint, rows })}>
        {t(saving ? "excelStaging" : uncertain ? "excelRetry" : "excelStage")}
      </Button>
    </div>}
  </div>;
}
