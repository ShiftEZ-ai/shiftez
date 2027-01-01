import type { Ref } from "react";
import { t } from "../../core/i18n";

export function ExcelFilePicker({ picker, help, disabled, onChoose }: {
  picker: Ref<HTMLInputElement>; help: string; disabled?: boolean; onChoose: (file: File) => void;
}) {
  return <label className="v2-button v2-button-primary v2-file">
    {t("excelChoose")}
    <input ref={picker} disabled={disabled} className="v2-sr-only" type="file" accept=".xlsx" autoComplete="off"
      aria-describedby={help} onChange={event => {
        const chosen = event.target.files?.[0];
        event.target.value = "";
        if (chosen) onChoose(chosen);
      }} />
  </label>;
}
