import { useId, useState } from "react";
import { DRAFT_GRID_MAX_DAYS, DRAFT_GRID_REMOVE, type DraftGridInput } from "../../contracts/types";
import { t } from "../../core/i18n";
import { Button, Input } from "../../ui/primitives";
import { civilDay } from "./reportDownload";

export function DraftGridDownload({ source, start, end, busy, disabled, onDownload }: DraftGridInput["range"] & {
  source: DraftGridInput["source"]; busy: boolean; disabled: boolean; onDownload: (grid: DraftGridInput) => void;
}) {
  const hint = useId();
  const last = civilDay(end, -1);
  const [from, setFrom] = useState(start);
  const [through, setThrough] = useState(civilDay(start, DRAFT_GRID_MAX_DAYS) >= end ? last : "");
  const valid = from >= start && from <= through && through <= last && through < civilDay(from, DRAFT_GRID_MAX_DAYS);
  return <section className="grid gap-2 text-sm">
    <div className="grid gap-2 sm:grid-cols-2">
      <label>{t("gridFrom")}
        <Input type="date" min={start} max={last} value={from} disabled={disabled} aria-describedby={hint}
          onChange={e => setFrom(e.target.value)} />
      </label>
      <label>{t("gridThrough")}
        <Input type="date" min={from || start} max={last} value={through} disabled={disabled} aria-describedby={hint}
          onChange={e => setThrough(e.target.value)} />
      </label>
    </div>
    <p id={hint} className={valid ? "text-muted" : "text-err"} role="status">
      {t(valid ? "gridDates" : "gridRange", { days: DRAFT_GRID_MAX_DAYS })}
    </p>
    <div>
      <Button variant="primary" busy={busy} disabled={disabled || !valid} aria-describedby={hint}
        onClick={() => onDownload({ source, range: { start: from, end: civilDay(through, 1) } })}>
        {t("gridDownload")}
      </Button>
    </div>
    <p className="text-muted"><bdi>{t("gridEdit", { remove: DRAFT_GRID_REMOVE })}</bdi></p>
  </section>;
}
