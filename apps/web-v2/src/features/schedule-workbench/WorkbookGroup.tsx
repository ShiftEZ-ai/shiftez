import { useId, useRef, useState, type ReactNode } from "react";
import { t } from "../../core/i18n";
import { Button } from "../../ui/primitives";

const pageSize = 20;

export function WorkbookGroup<T>({ title, rows, renderRow, collapsed = false }: {
  title: string; rows: T[]; renderRow: (row: T) => ReactNode; collapsed?: boolean;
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
              {renderRow(row)}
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
