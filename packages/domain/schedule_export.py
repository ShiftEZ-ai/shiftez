"""The same scheduled duties and presence intervals in each tabular view."""
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from itertools import chain
import re
from string import ascii_uppercase
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from packages.contracts.schemas import ScheduleExportGrouping
from .participation import presence_intervals
from .recurrence import inactive
from .reports import clean_unit_number, csv_text, shift_session_units
from .supervision_teams import own_and_paired, session_supervision_summary
from .time import aware
from .validation import finding_observations


CSV_MEDIA = "text/csv"
XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEETS: dict[ScheduleExportGrouping, str] = {"day": "By day", "person": "By person", "service": "By service"}
COLUMNS = ("Date", "Session ID", "Duty", "Location", "Services", "Status", "Session start", "Session end",
           "Person", "Role", "Reserved start", "Reserved end", "Presence start", "Presence end", "Presence interval",
           "Supervisor", "Supervisor count", "Trainee count", "Pairing credit", "Session units", "Coverage")
FINDING_COLUMNS = ("Code", "Severity", "Rule ID", "Rule version", "Remediation type", "Session ID", "Person ID",
                   "Start", "End", "Message", "Finding key")

_HEADCOUNT_GAPS = frozenset({"COVERAGE_GAP", "SCOPED_COVERAGE_GAP"})
_QUALIFICATION_GAPS = frozenset({"CAPABILITY_GAP", "DISTINCT_PERSON_GAP", "LEAD_GAP", "SUPERVISION_GAP", "SUPERVISION_LEVEL"})
_ADVISORY_GAPS = frozenset({"COVERAGE_TARGET", "OPEN_EXTRA_COVER"})
_COVERAGE_CODES = _HEADCOUNT_GAPS | _QUALIFICATION_GAPS | _ADVISORY_GAPS
_FINDING_SEVERITIES = frozenset({"error", "warning", "info"})

# Open Packaging Conventions and SpreadsheetML namespaces.
_OPC = "http://schemas.openxmlformats.org/package/2006/"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PART_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml."
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_XSTRING_ESCAPE = re.compile(r"_(?=x[0-9a-fA-F]{4}_)")


@dataclass(frozen=True, slots=True)
class ScheduleExportRow:
    session_start: datetime
    person_key: tuple[str, str]
    service_key: tuple[tuple[str, str], ...]
    cells: tuple[str | int | float, ...]


@dataclass(frozen=True, slots=True)
class CoverageIndex:
    coverage: dict[str, tuple[dict, ...]]
    findings: dict[str, tuple[dict, ...]]
    global_unresolved: bool = False


def _parse_instant(value):
    if not isinstance(value, (str, datetime)) or (isinstance(value, str) and not value):
        return None
    try:
        return aware(value)
    except (TypeError, ValueError):
        return None


def covers_shift(shift, rows):
    """Return True only when valid coverage intervals span the full shift without gaps."""
    shift_start = _parse_instant(shift.get("start"))
    shift_end = _parse_instant(shift.get("end"))
    if shift_start is None or shift_end is None or shift_start >= shift_end:
        return False
    intervals = []
    for row in rows:
        if not isinstance(row, dict):
            return False
        start = _parse_instant(row.get("start"))
        end = _parse_instant(row.get("end"))
        if start is None or end is None or start >= end:
            return False
        intervals.append((start, end))
    if not intervals:
        return False
    intervals.sort()
    covered_start, covered_end = intervals[0]
    for start, end in intervals[1:]:
        if start <= covered_end:
            if end > covered_end:
                covered_end = end
        else:
            if covered_start <= shift_start and covered_end >= shift_end:
                return True
            covered_start, covered_end = start, end
    return covered_start <= shift_start and covered_end >= shift_end


def _valid_finding_shape(finding):
    if not isinstance(finding, dict):
        return False
    if finding.get("severity") not in _FINDING_SEVERITIES:
        return False
    code = finding.get("code")
    if not isinstance(code, str) or not code.strip():
        return False
    shift_id = finding.get("shift_id")
    if shift_id is not None and not isinstance(shift_id, str):
        return False
    start, end = finding.get("start"), finding.get("end")
    start_dt = _parse_instant(start) if start is not None else None
    end_dt = _parse_instant(end) if end is not None else None
    if (start is not None and start_dt is None) or (end is not None and end_dt is None):
        return False
    if start_dt is not None and end_dt is not None and end_dt <= start_dt:
        return False
    detail = finding.get("detail")
    if detail is not None and not isinstance(detail, dict):
        return False
    if not isinstance(detail, dict):
        return True
    affected_shift_ids = detail.get("affected_shift_ids")
    if affected_shift_ids is not None and (
            not isinstance(affected_shift_ids, list)
            or not all(isinstance(sid, str) for sid in affected_shift_ids)):
        return False
    if "derived_findings" not in detail:
        return True
    children = detail["derived_findings"]
    return isinstance(children, list) and all(_valid_finding_shape(child) for child in children)


def coverage_receipt(validation):
    """Accept only a complete, unscoped validation receipt supplied by the API gate."""
    from .input_manifest import FORMAT
    from .validation import ENGINE_VERSION, check_contracts

    manifest = validation.get("input_manifest") if isinstance(validation, dict) else None
    components = manifest.get("components") if isinstance(manifest, dict) else None
    if (not isinstance(validation, dict) or validation.get("scope")
            or not isinstance(validation.get("fingerprint"), str)
            or not isinstance(manifest, dict) or manifest.get("format") != FORMAT
            or manifest.get("token") != validation["fingerprint"]
            or not isinstance(components, dict)
            or not all(isinstance(components.get(key), str)
                       for key in ("content", "mandatory_inputs", "objective_inputs", "toolchain"))
            or validation.get("engine_version") != ENGINE_VERSION
            or validation.get("contracts") != check_contracts()
            or not validation.get("evaluated_at")
            or not isinstance(validation.get("findings"), list)
            or not all(_valid_finding_shape(finding) for finding in validation.get("findings", ()))
            or not isinstance(validation.get("coverage"), list)):
        return None
    for row in validation["coverage"]:
        if (not isinstance(row, dict) or not isinstance(row.get("shift_id"), str)
                or not all(isinstance(row.get(key), str) and row.get(key)
                           for key in ("start", "end", "status"))):
            return None
        start, end = _parse_instant(row["start"]), _parse_instant(row["end"])
        if start is None or end is None or start >= end:
            return None
    return validation


def coverage_index(validation):
    """Index one validated receipt once so each exported session has bounded lookup work."""
    if isinstance(validation, CoverageIndex):
        return validation
    validation = coverage_receipt(validation)
    if validation is None:
        return None
    coverage = {}
    for row in validation["coverage"]:
        coverage.setdefault(row["shift_id"], []).append(row)
    findings = {}
    global_unresolved = False
    for finding in finding_observations(validation):
        detail = finding.get("detail") or {}
        targets = {target for target in ({finding.get("shift_id")} | set(detail.get("affected_shift_ids") or ()))
                   if isinstance(target, str)}
        if targets:
            for sid in targets:
                findings.setdefault(sid, []).append(finding)
        elif finding.get("severity") == "error":
            global_unresolved = True
    return CoverageIndex({sid: tuple(rows) for sid, rows in coverage.items()},
                         {sid: tuple(rows) for sid, rows in findings.items()},
                         global_unresolved)


def _coverage_value(shift, validation, *, include_coverage=True):
    """Project only authorized, source-pinned coverage evidence into export-safe labels."""
    if not include_coverage:
        return ""
    if shift.get("cancelled") or shift.get("closed"):
        return ""
    validation = coverage_index(validation)
    if validation is None:
        return "Unknown"
    sid = shift["id"]
    coverage = validation.coverage.get(sid, ())
    if not coverage or not covers_shift(shift, coverage):
        return "Unknown"
    shift_start = _parse_instant(shift.get("start"))
    shift_end = _parse_instant(shift.get("end"))
    if shift_start is None or shift_end is None or shift_start >= shift_end:
        return "Unknown"
    findings = []
    for finding in validation.findings.get(sid, ()):
        start, end = finding.get("start"), finding.get("end")
        start_dt = _parse_instant(start) if start is not None else None
        end_dt = _parse_instant(end) if end is not None else None
        if (start is not None and start_dt is None) or (end is not None and end_dt is None):
            return "Unknown"
        if start_dt is not None and end_dt is not None:
            if end_dt <= start_dt:
                return "Unknown"
            if not (start_dt < shift_end and shift_start < end_dt):
                continue
        findings.append(finding)
    labels = []
    if any(f.get("severity") == "error" and f.get("code") in _HEADCOUNT_GAPS for f in findings):
        labels.append("Mandatory headcount gap")
    if any(f.get("severity") == "error" and f.get("code") in _QUALIFICATION_GAPS for f in findings):
        labels.append("Mandatory qualification gap")
    if any(f.get("severity") == "warning" and f.get("code") in (_HEADCOUNT_GAPS | _QUALIFICATION_GAPS | _ADVISORY_GAPS)
           for f in findings):
        labels.append("Advisory target gap")
    # A check can carry a covered interval and a separate unresolved error, such as a resource or supervision issue.
    # Never turn the lack of a recognized label into a claim that the session is covered.
    unresolved = any(f.get("severity") == "error" for f in findings) or validation.global_unresolved
    mandatory = any(f.get("severity") == "error" and f.get("code") in (_HEADCOUNT_GAPS | _QUALIFICATION_GAPS)
                    for f in findings)
    if unresolved and not mandatory:
        return "Unknown"
    active_coverage = [row for row in coverage if row.get("status") not in {"closed", "cancelled"}]
    if (not labels and not unresolved and active_coverage
            and all(row.get("status") == "covered" for row in active_coverage)
            and covers_shift(shift, active_coverage)):
        labels.append("Covered usual absence" if shift.get("usual_assignee_unavailability") else "Covered")
    return " | ".join(labels) if labels else "Unknown"


def presence_rows(shifts, people, locations, services, timezone, person_id=None, validation=None,
                  include_coverage=None):
    """Preserve each reservation and its explicit presence, without multiplying by service."""
    if include_coverage is None:
        include_coverage = person_id is None
    zone = ZoneInfo(timezone)
    validation = coverage_index(validation) if include_coverage else None

    def stamp(value):
        return aware(value).astimezone(zone).isoformat()

    for shift in shifts:
        start = aware(shift["start"])
        service_key = tuple(sorted((services[sid].casefold(), sid) for sid in set(shift["service_ids"]) if sid in services))
        service_names = " | ".join(services[sid] for _, sid in service_key)
        participants = shift["participants"] if not inactive(shift) else []
        status = ("Cancelled" if shift.get("cancelled") else "Closed" if shift.get("closed")
                  else "Scheduled" if participants else "Unassigned")
        coverage = _coverage_value(shift, validation, include_coverage=include_coverage)
        sup_scope = participants if person_id is None else own_and_paired(participants, person_id)
        sup = session_supervision_summary(sup_scope)
        sup_counts = (sup["supervisor_count"], sup["trainee_count"], sup["pairing_credit"])
        units = shift_session_units(shift)
        session_cells = (start.astimezone(zone).date().isoformat(), shift["id"], shift["type_snapshot"]["name"],
                         locations.get(shift["location_id"], ""), service_names, status,
                         stamp(start), stamp(shift["end"]))
        if not participants and person_id is None:
            cells = (*session_cells, "", "", "", "", "", "", "", "", *sup_counts, units)
            yield ScheduleExportRow(start, ("", ""), service_key, cells + ((coverage,) if include_coverage else ()))
        for participant in participants:
            pid = participant["person_id"]
            if person_id is not None and person_id != pid:
                continue
            name = people.get(pid, "Former staff")
            sup_id = participant.get("supervisor_person_id")
            supervisor_name = people.get(sup_id, "") if sup_id else ""
            reservation = (name, participant.get("participation") or "staff", stamp(participant["start"]),
                           stamp(participant["end"]))
            for index, (first, last) in enumerate(presence_intervals(participant, cache_result=False), 1):
                cells = (*session_cells, *reservation, stamp(first), stamp(last), index, supervisor_name, *sup_counts, units)
                yield ScheduleExportRow(start, (name.casefold(), pid), service_key,
                                        cells + ((coverage,) if include_coverage else ()))


def grouped_rows(rows, grouping: ScheduleExportGrouping):
    rows = list(rows)
    columns = COLUMNS if any(len(row.cells) == len(COLUMNS) for row in rows) else COLUMNS[:-1]

    def day(row):
        # Coverage is appended after Presence interval. Keep synthetic rows with the pre-coverage
        # shape sortable for callers that exercise the CSV writer directly.
        interval = row.cells[14] if len(row.cells) > 14 else row.cells[-1]
        return row.session_start, row.cells[1], row.person_key, interval

    key = {
        "day": day,
        "person": lambda row: (not row.person_key[1], row.person_key, day(row)),
        "service": lambda row: (not row.service_key, row.service_key, day(row)),
    }[grouping]
    return chain((columns,), (row.cells for row in sorted(rows, key=key)))


def finding_summary_rows(findings):
    """Structured canonical finding summary rows for diagnostic and schedule CSV exports."""
    from .validation import remediation_type_for
    from .finding_identity import public_finding_key
    rows = []
    for finding in findings or ():
        if not isinstance(finding, dict):
            continue
        code = str(finding.get("code") or "")
        version = finding.get("rule_version")
        version_cell = version if isinstance(version, int) and version >= 1 else ""
        remediation = str(finding.get("remediation_type") or remediation_type_for(code, detail=finding.get("detail")))
        message = ("Known unavailability overlaps the scheduled participation; no private reason is disclosed"
                   if code == "UNAVAILABLE" else str(finding.get("message") or ""))
        rows.append((
            code,
            str(finding.get("severity") or ""),
            str(finding.get("rule_id") or ""),
            version_cell,
            remediation,
            str(finding.get("shift_id") or ""),
            str(finding.get("person_id") or ""),
            str(finding.get("start") or ""),
            str(finding.get("end") or ""),
            message,
            str(finding.get("finding_key") or public_finding_key(finding)),
        ))
    return rows


def findings_csv(findings):
    """Standalone canonical validation findings CSV with remediation type and rule version."""
    return csv_text(chain((FINDING_COLUMNS,), finding_summary_rows(findings))).encode()


def schedule_csv(rows, grouping: ScheduleExportGrouping, *, findings=None):
    all_rows = grouped_rows(rows, grouping)
    if findings is not None:
        summary = finding_summary_rows(findings)
        all_rows = chain(all_rows, (("",), ("Validation findings",), FINDING_COLUMNS), summary)
    return csv_text(all_rows).encode()


def _cell(column, index, value):
    address = f'{column}{index}'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = clean_unit_number(value) if isinstance(value, float) else value
        return f'<c r="{address}"><v>{num}</v></c>'
    # Inline strings cannot become formulas, hyperlinks or external references.
    value = _XSTRING_ESCAPE.sub('_x005F_', _INVALID_XML.sub('\ufffd', value))
    value = escape(value, {'\r': '&#13;'})
    return f'<c r="{address}" t="inlineStr"><is><t xml:space="preserve">{value}</t></is></c>'


def schedule_xlsx(rows, *, findings=None):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as workbook:
        parts = [(i, key, name, f"worksheets/sheet{i}.xml") for i, (key, name) in enumerate(SHEETS.items(), 1)]
        if findings is not None:
            parts.append((len(parts) + 1, None, "Findings", f"worksheets/sheet{len(parts) + 1}.xml"))
        types = ''.join(f'<Override PartName="/xl/{path}" ContentType="{_PART_TYPE}worksheet+xml"/>'
                        for _, _, _, path in parts)
        workbook.writestr("[Content_Types].xml", f'<Types xmlns="{_OPC}content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_PART_TYPE}sheet.main+xml"/>{types}</Types>')
        workbook.writestr("_rels/.rels", f'<Relationships xmlns="{_OPC}relationships">'
            f'<Relationship Id="rId1" Type="{_OFFICE_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        names = ''.join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i, _, name, _ in parts)
        workbook.writestr("xl/workbook.xml",
            f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_OFFICE_REL}"><sheets>{names}</sheets></workbook>')
        links = ''.join(f'<Relationship Id="rId{i}" Type="{_OFFICE_REL}/worksheet" Target="{path}"/>'
                        for i, _, _, path in parts)
        workbook.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{_OPC}relationships">{links}</Relationships>')
        for _, grouping, _, path in parts:
            with workbook.open(f"xl/{path}", "w") as sheet:
                sheet.write(f'<worksheet xmlns="{_SHEET_NS}"><sheetData>'.encode())
                sheet_rows = (chain((FINDING_COLUMNS,), finding_summary_rows(findings))
                              if grouping is None else grouped_rows(rows, grouping))
                for index, values in enumerate(sheet_rows, 1):
                    cells = ''.join(_cell(col, index, value) for col, value in zip(ascii_uppercase, values))
                    sheet.write(f'<row r="{index}">{cells}</row>'.encode())
                sheet.write(b"</sheetData></worksheet>")
    return output.getvalue()
