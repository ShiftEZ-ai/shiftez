import { useId, useMemo, useRef, useState } from "react";
import type { ContinuityIssue, ContinuityPreview, ContinuityRow } from "../../contracts/types";
import { switchToClassic } from "../../core/auth/session";
import { t } from "../../core/i18n";
import { Button, StatusBadge } from "../../ui/primitives";
import { rotaDates } from "./reportDownload";

const action = { replace: "excelReplace", absent: "excelAbsent", extra: "excelExtra" } satisfies Record<ContinuityRow["action"], string>;
const decision = {
  absence_category: "excelCategory", absence_or_not_absent: "excelDecide",
} satisfies Record<NonNullable<ContinuityRow["required_decision"]>, string>;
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
    {row.required_decision && <p>{t(decision[row.required_decision])}</p>}
    {!!row.changed.length && <p>{t("excelChangedSince")} · <bdi>{row.changed.map(s => s.replaceAll("_", " ")).join(", ")}</bdi></p>}
    {!!linked.length && <p>{t("excelLinked")} · <bdi>{linked.join(", ")}</bdi></p>}
  </>;
}

const pageSize = 20;

function Group({ title, rows, dates, collapsed = false }: {
  title: string; rows: (ContinuityIssue | ContinuityRow)[]; dates: Intl.DateTimeFormat; collapsed?: boolean;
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
              {"action" in row ? <Change row={row} dates={dates} /> : <>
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

export function WorkbookReview({ data }: { data: ContinuityPreview }) {
  const { target, timezone, stage_blocker, issues, held, changed, recorded } = data;
  const attention = [...issues, ...held];
  const [switching, setSwitching] = useState(false);
  const [switchFailed, setSwitchFailed] = useState(false);
  async function openClassic() {
    if (!target || switching) return;
    setSwitching(true);
    setSwitchFailed(false);
    try {
      await switchToClassic({
        id: target.id, day: held[0]?.date ?? changed[0]?.date ?? data.starts_on,
        changes: stage_blocker === "unsent_changes" || stage_blocker === "pending_review",
      });
    } catch {
      setSwitchFailed(true);
      setSwitching(false);
    }
  }
  const dates = useMemo(() => new Intl.DateTimeFormat(undefined, {
    timeZone: timezone, dateStyle: "medium", timeStyle: "short",
  }), [timezone]);
  return <div className="grid gap-2">
    {stage_blocker && <p className="font-medium">{t(blocker[stage_blocker])}</p>}
    {target && (held.length || changed.length || stage_blocker) ? <div>
      <Button variant="secondary" busy={switching} onClick={openClassic}>{t("excelClassic")}</Button>
      {switchFailed && <p role="alert" className="text-err">{t("excelSwitchFailed")}</p>}
    </div> : null}
    <Group title={t("excelAttention")} rows={attention} dates={dates} />
    <Group title={t("excelChanged")} rows={changed} dates={dates} />
    {!attention.length && !changed.length && <p>{t(recorded.length ? "excelNoNew" : "excelNone")}</p>}
    <Group title={t("excelRecorded")} rows={recorded} dates={dates} collapsed />
  </div>;
}
