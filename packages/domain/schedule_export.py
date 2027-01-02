"""The same scheduled duties and presence intervals in each tabular view."""
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from itertools import chain, islice
import re
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from packages.contracts.schemas import ABSENT_WORD, SESSION_STATE_LABELS, ScheduleExportGrouping
from .participation import ABSENT_MARK, absent_people, double_booked_people, presence_intervals
from .recurrence import active_absence_closure_policies, counts_in_workload_targets, inactive
from .reports import clean_unit_number, csv_text
from .request_leave_provenance import UNAVAILABLE_SAFE_MESSAGE
from .schedule_facts import shift_state
from .session_units import participant_session_units, shift_session_units
from .supervision_teams import own_and_paired, session_supervision_summary, shown_role
from .time import aware
from .validation import finding_observations
from .xlsx import MAX_XLSX_COLUMNS, xlsx_column
from .capacity_absence import projection_for_shift


CSV_MEDIA = "text/csv"
XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
HTML_MEDIA = "text/html"
SHEET = "Schedule"
# What the List says beside a session changed since the last check (planner_logic.ts checkWords).
CHECKING, NOT_CHECKED_SINCE = "Checking", "Not checked since the last change"
COLUMNS = ("Date", "Session ID", "Duty", "Location", "Services", "Status", "Session start", "Session end",
           "Person", "Role", "Reserved start", "Reserved end", "Presence start", "Presence end", "Presence interval",
           "Supervisor", "Supervisor count", "Trainee count", "Pairing credit", "Session units", "Coverage")
# Instants of the schedule rows: the CSV keeps them exact with their offset, a workbook shows them by the department's clock.
TIME_COLUMNS = frozenset({"Session start", "Session end", "Reserved start", "Reserved end", "Presence start", "Presence end"})
FINDING_COLUMNS = ("Code", "Severity", "Rule ID", "Rule version", "Remediation type", "Person", "Start", "End", "Message",
                   "Finding key", "Session ID")
DIAGNOSTICS_SUMMARY_COLUMNS = ("Metric", "Value")
DIAGNOSTICS_COLUMNS = (
    "Cause ID", "Level", "Safety", "New", "Cause", "Finding key", "Code", "Severity",
    "Rule ID", "Rule", "Rule version", "Remediation type", "Action", "Person",
    "Effective start", "Effective end", "Scope", "Explanation", "Session IDs",
)

_HEADCOUNT_GAPS = frozenset({"COVERAGE_GAP", "SCOPED_COVERAGE_GAP"})
_QUALIFICATION_GAPS = frozenset({"CAPABILITY_GAP", "DISTINCT_PERSON_GAP", "LEAD_GAP", "LEAD_NOT_QUALIFIED", "SUPERVISION_GAP",
                                 "SUPERVISION_LEVEL"})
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
_NEEDS_XML_ESCAPE = re.compile(r"[&<>\r\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]|_x[0-9a-fA-F]{4}_")
# Cell styles, by their place in cellXfs. Written year first, so no reader's locale turns a date around.
_DATE_STYLE, _TIME_STYLE, _HEAD_STYLE, _INPUT_STYLE = 1, 2, 3, 4


def _styles(editable):
    fill = ('<fill><patternFill patternType="solid"><fgColor rgb="FFDAF3ED"/></patternFill></fill>'
            if editable else '')
    field = ('<xf numFmtId="49" fontId="0" fillId="2" borderId="0" xfId="0" applyFill="1" '
             'applyNumberFormat="1" applyProtection="1"><protection locked="0"/></xf>' if editable else '')
    return (f'<styleSheet xmlns="{_SHEET_NS}"><numFmts count="2"><numFmt numFmtId="164" formatCode="yyyy\\-mm\\-dd"/>'
           '<numFmt numFmtId="165" formatCode="yyyy\\-mm\\-dd\\ hh:mm"/></numFmts>'
           '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
           f'<fills count="{3 if editable else 2}"><fill><patternFill patternType="none"/></fill>'
           f'<fill><patternFill patternType="gray125"/></fill>{fill}</fills>'
           '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
           '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
           f'<cellXfs count="{5 if editable else 4}">'
           '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
           '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
           '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
           '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
           f'{field}</cellXfs></styleSheet>')


_STYLES = _styles(False)
_INPUT_STYLES = _styles(True)
_EPOCH = datetime(1899, 12, 30)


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
    must: frozenset[str] = frozenset()  # sessions an error names
    current: bool = True  # False: what an earlier check found. It can say what is wrong, never that all is well.
    changed: frozenset[str] = frozenset()  # sessions changed since that check, which `waits` says of each
    waits: str = ""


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
    # Two duties right after each other leave a rest of no length; missing cover always lasts some time.
    if start_dt is not None and end_dt is not None and (
            end_dt < start_dt or end_dt == start_dt and code in _COVERAGE_CODES):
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
    # A grouped finding may be abbreviated: what it leaves out is its parent's (validation.py finding_observations).
    children, parent = detail["derived_findings"], {key: value for key, value in finding.items() if key != "detail"}
    return isinstance(children, list) and all(
        isinstance(child, dict) and _valid_finding_shape({**parent, **child}) for child in children)


def coverage_receipt(validation):
    """Accept only a complete, unscoped validation receipt supplied by the API gate."""
    from .input_manifest import FORMAT

    manifest = validation.get("input_manifest") if isinstance(validation, dict) else None
    components = manifest.get("components") if isinstance(manifest, dict) else None
    if (not isinstance(validation, dict) or not isinstance(validation.get("fingerprint"), str)
            or not isinstance(manifest, dict) or manifest.get("format") != FORMAT
            or manifest.get("token") != validation["fingerprint"]
            or not isinstance(components, dict)
            or not all(isinstance(components.get(key), str)
                       for key in ("content", "mandatory_inputs", "objective_inputs", "toolchain"))
            or not validation.get("evaluated_at")):
        return None
    return _sound_check(validation)


def _sound_check(validation):
    """A whole check by today's rules of checking, every finding and coverage row of it readable; else None."""
    from .validation import ENGINE_VERSION, check_contracts

    if (not isinstance(validation, dict) or validation.get("scope")
            or validation.get("engine_version") != ENGINE_VERSION
            or validation.get("contracts") != check_contracts()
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
    return _index(coverage_receipt(validation))


def verified_coverage_index(validation):
    """Index a receipt already validated via `coverage_receipt` without repeating full-check verification."""
    if isinstance(validation, CoverageIndex):
        return validation
    return _index(validation)


def live_coverage_index(validation):
    """The same index of a check made now: what vouches for it is the caller's stamp, not the proof a stored one carries."""
    return _index(_sound_check(validation))


def earlier_coverage_index(validation, *, running=False):
    """What a check from before the last change found, as the List goes on showing it. `running`: the new check is on its way."""
    if not isinstance(validation, dict):
        return None
    from .validation import ENGINE_VERSION, check_contracts
    return _index(_sound_check({**validation, "scope": None, "engine_version": ENGINE_VERSION, "contracts": check_contracts()}),
                  current=False, running=running)


def _places_open(row):
    if row.get("places_open") is not None:
        return row["places_open"]
    required = row.get("required")
    return max(0, (row["status"] == "gap" if required is None else required) - (row.get("available_eligible") or 0))


def _index(validation, *, current=True, running=False):
    """A session changed since an earlier check never looks fine (planner_logic.ts heldCheck). While the new check runs, nothing
    found on it before is said, and of its places only those counted open after the change. Without a new check, what was wrong."""
    if validation is None:
        return None
    changed = frozenset(() if current else map(str, validation.get("stale_shift_ids") or ()))
    counted = frozenset(map(str, validation.get("counted_shift_ids") or ()))
    coverage = {}
    for row in validation["coverage"]:
        sid = row["shift_id"]
        if sid not in changed or (sid in counted and _places_open(row) > 0 if running
                                  else row["status"] == "gap" or _places_open(row) > 0):
            coverage.setdefault(sid, []).append(row)
    hidden = changed if running else frozenset()
    findings, must = {}, set()
    for finding in validation["findings"]:
        if finding.get("shift_id") in hidden:
            continue
        # As the List reads them: by the sessions a finding names, whatever its hours (a short rest lies between two
        # duties), and what is grouped under it goes with it.
        detail = finding.get("detail") or {}
        targets = {target for target in ({finding.get("shift_id")} | set(detail.get("affected_shift_ids") or ()))
                   if isinstance(target, str)} - hidden
        if targets:
            if detail and detail.get("derived_findings"):
                seen = tuple(finding_observations({"findings": [finding], "_plain_findings": validation.get("_plain_findings")}))
            else:
                seen = (finding,)
        else:
            seen = ()
        for sid in targets:
            findings.setdefault(sid, []).extend(seen)
        if finding.get("severity") == "error":
            must |= targets
    return CoverageIndex({sid: tuple(rows) for sid, rows in coverage.items()},
                         {sid: tuple(rows) for sid, rows in findings.items()}, frozenset(must), current,
                         changed, CHECKING if running else NOT_CHECKED_SINCE)


def _coverage_value(shift, validation, *, include_coverage=True, person_id=None, absent=None, double_booked=None):
    """Project only authorized, source-pinned coverage evidence into export-safe labels. `person_id`: the one person a file is
    about. It is often passed on to them, so it does not say that a colleague is absent or double-booked, nor whose place they fill."""
    if not include_coverage:
        return ""
    if shift.get("cancelled") or shift.get("closed"):
        return ""
    validation = coverage_index(validation)
    waits = validation.waits if validation is not None and shift["id"] in validation.changed else ""
    return " · ".join(filter(None, (_coverage_found(shift, validation, person_id, absent=absent, double_booked=double_booked), waits)))


def _coverage_found(shift, validation, person_id, *, absent=None, double_booked=None):
    """The worst that is known of a session; "" when it changed since the check and nothing is."""
    # Who is there now comes before what the check once found, in the List's order (planner_tools.ts scheduleView).
    twice = double_booked_people(shift) if double_booked is None else double_booked
    if twice and (person_id is None or person_id in twice):
        return SESSION_STATE_LABELS["double_booked"]
    away = absent_people(shift) if absent is None else absent
    if away:
        return SESSION_STATE_LABELS["absent" if person_id is None or person_id in away else "needs_cover"]
    if validation is None:
        return "Unknown"
    sid = shift["id"]
    changed = sid in validation.changed
    coverage = validation.coverage.get(sid, ())
    # From here on the List's own projection (planner_logic.ts coverageProjection, planner_tools.ts scheduleView):
    # tests/test_export_coverage_as_list.py runs both.
    headcount = qualification = advisory = False
    for row in coverage:
        if row.get("status") == "gap" and isinstance(row.get("required"), (int, float)):
            short = max(0, row["required"] - (row.get("available_eligible") or 0))
            places = row.get("places_open") or 0
            headcount |= short > 0
            qualification |= places > short or not short and not places
    for finding in validation.findings.get(sid, ()):
        code = finding.get("code")
        if code not in _COVERAGE_CODES:
            continue
        if finding.get("severity") == "error":
            role = code in _QUALIFICATION_GAPS or code == "SCOPED_COVERAGE_GAP" and bool((finding.get("detail") or {}).get("supervisor_shortfalls"))
            qualification |= role
            headcount |= not role
        elif finding.get("severity") == "warning":
            advisory = True
    # `twice`: somebody else on it, in a file about one person. Never "Covered", and never who or why.
    if not headcount and not qualification and (sid in validation.must or twice):
        return SESSION_STATE_LABELS["must"]
    if changed and not headcount and sid not in validation.must:
        return ""
    labels = [label for label, on in (("Mandatory headcount gap", headcount), ("Mandatory qualification gap", qualification),
                                      ("Advisory gap", advisory)) if on]
    if not labels:
        active = [row for row in coverage if row.get("status") not in {"closed", "cancelled"}]
        if not validation.current or not active or not all(row.get("status") in {"covered", "not_staffed"} for row in active) or not covers_shift(shift, active):
            return "Unknown"
        labels.append("Covered usual absence" if person_id is None and shift.get("usual_assignee_unavailability") else "Covered")
    return " | ".join(labels)


def presence_rows(shifts, people, locations, services, timezone, person_id=None, validation=None,
                  include_coverage=None, *, snapshot=None, closure_policies=None):
    """Preserve each reservation and its explicit presence, without multiplying by service."""
    if include_coverage is None:
        include_coverage = person_id is None
    zone = ZoneInfo(timezone)
    validation = coverage_index(validation) if include_coverage else None
    policies = (
        active_absence_closure_policies(snapshot)
        if closure_policies is None and snapshot is not None
        else closure_policies
    )
    stamp_cache: dict[object, str] = {}
    aware_cache: dict[object, datetime] = {}
    service_cache: dict[tuple[str, ...], tuple[tuple[tuple[str, str], ...], str]] = {}

    def parsed(value):
        if type(value) is str:
            dt = aware_cache.get(value)
            if dt is None:
                dt = aware_cache[value] = aware(value)
            return dt
        return aware(value)

    def stamp(value):
        cached = stamp_cache.get(value)
        if cached is not None:
            return cached
        dt = parsed(value)
        text = dt.astimezone(zone).isoformat()
        stamp_cache[value] = text
        return text

    for shift in shifts:
        raw_start = shift["start"]
        start = parsed(raw_start)
        start_stamp = stamp(raw_start)
        raw_sids = tuple(shift["service_ids"])
        svc_entry = service_cache.get(raw_sids)
        if svc_entry is None:
            service_key = tuple(sorted((services[sid].casefold(), sid) for sid in set(raw_sids) if sid in services))
            service_names = " | ".join(services[sid] for _, sid in service_key)
            svc_entry = service_cache[raw_sids] = (service_key, service_names)
        else:
            service_key, service_names = svc_entry
        is_inactive = inactive(shift)
        keep_participants = not is_inactive or (
            snapshot is not None and counts_in_workload_targets(snapshot, shift, policies=policies)
        )
        participants = shift["participants"] if keep_participants else []
        capacity_projection = projection_for_shift(shift)
        projected_status = (capacity_projection or {}).get("state")
        status = {"cancelled": "Cancelled", "closed": "Closed", "scheduled": "Scheduled",
                  "unassigned": "Unassigned"}[shift_state(shift)]
        if capacity_projection and capacity_projection["closed_session"]:
            status = "closed_session"
        absent, double_booked = absent_people(shift), double_booked_people(shift)
        coverage = _coverage_value(shift, validation, include_coverage=include_coverage, person_id=person_id,
                                   absent=absent, double_booked=double_booked)
        sup_scope = participants if person_id is None else own_and_paired(participants, person_id)
        sup = session_supervision_summary(sup_scope)
        sup_counts = (sup["supervisor_count"], sup["trainee_count"], sup["pairing_credit"])
        units = clean_unit_number(shift_session_units(shift))
        what = (start_stamp[:10], shift["id"], shift["type_snapshot"]["name"],
                locations.get(shift["location_id"], ""), service_names)
        when = (start_stamp, stamp(shift["end"]))
        if not participants and person_id is None:
            cells = (*what, status, *when, "", "", "", "", "", "", "", "", *sup_counts, units)
            yield ScheduleExportRow(start, ("", ""), service_key, cells + ((coverage,) if include_coverage else ()))
        for participant in participants:
            pid = participant["person_id"]
            if person_id is not None and person_id != pid:
                continue
            name = people.get(pid, "Former staff")
            slot_state = next((row["state"] for row in (capacity_projection or {}).get("slots", ())
                               if row.get("person_id") == pid), None)
            state = (status if is_inactive
                     else ABSENT_WORD.capitalize() if pid in absent
                     else SESSION_STATE_LABELS["double_booked"] if pid in double_booked
                     else status)
            if capacity_projection and capacity_projection["closed_session"]:
                state = "closed_session"
            elif slot_state in {"closed_person_capacity", "unavailable_staff", "unfilled_capacity"}:
                state = slot_state
            sup_id = participant.get("supervisor_person_id")
            supervisor_name = people.get(sup_id, "") if sup_id else ""
            if supervisor_name and sup_id in absent and person_id is None:
                supervisor_name += ABSENT_MARK
            units = clean_unit_number(participant_session_units(shift, participant))
            reservation = (name, shown_role(participant), stamp(participant["start"]),
                           stamp(participant["end"]))
            for index, (first, last) in enumerate(presence_intervals(participant, cache_result=False), 1):
                cells = (*what, state, *when, *reservation, stamp(first), stamp(last), index, supervisor_name, *sup_counts, units)
                yield ScheduleExportRow(start, (name.casefold(), pid), service_key,
                                        cells + ((coverage,) if include_coverage else ()))


def grouped_rows(rows, grouping: ScheduleExportGrouping, *, note=""):
    """`note`: why the coverage is not that of a current check. In the head of its column, so that the file stays one table."""
    rows = list(rows)
    columns = COLUMNS if any(len(row.cells) == len(COLUMNS) for row in rows) else COLUMNS[:-1]
    if note and columns[-1] == "Coverage":
        columns = (*columns[:-1], f"Coverage ({note})")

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

    def number_last(cells):
        # The session's own number, for programs and support: last, as in the workbook and in every other table.
        return (cells[0], *cells[2:], cells[1]) if len(cells) == len(columns) else cells

    return chain((number_last(columns),), (number_last(row.cells) for row in sorted(rows, key=key)))


def _people_shown(rows):
    """The names in the schedule beside the findings, by person: a finding names nobody else."""
    return {row.person_key[1]: row.cells[COLUMNS.index("Person")] for row in rows if row.person_key[1]}


def finding_summary_rows(findings, people):
    """Structured canonical finding summary rows for the schedule files. `people`: the names their reader sees there."""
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
        message = (UNAVAILABLE_SAFE_MESSAGE
                   if code == "UNAVAILABLE" else str(finding.get("message") or ""))
        rows.append((
            code,
            str(finding.get("severity") or ""),
            str(finding.get("rule_id") or ""),
            version_cell,
            remediation,
            people.get(finding.get("person_id"), ""),
            str(finding.get("start") or ""),
            str(finding.get("end") or ""),
            message,
            str(finding.get("finding_key") or public_finding_key(finding)),
            str(finding.get("shift_id") or ""),
        ))
    return rows


def schedule_csv(rows, grouping: ScheduleExportGrouping, *, findings=None, note="", dated=True):
    """`dated`: the note holds for the findings too. Those of a published rota are always the ones it was published with."""
    rows = list(rows)
    all_rows = grouped_rows(rows, grouping, note=note)
    if findings is not None:
        summary = finding_summary_rows(findings, _people_shown(rows))
        all_rows = chain(all_rows, (("",), ("Validation findings" + (f" ({note})" if note and dated else ""),), FINDING_COLUMNS), summary)
    return csv_text(all_rows).encode()


def _escape_inline_str(value, cache=None):
    if cache is not None:
        cached = cache.get(value)
        if cached is not None:
            return cached
    if _NEEDS_XML_ESCAPE.search(value) is None:
        escaped = value
    else:
        escaped = _XSTRING_ESCAPE.sub('_x005F_', _INVALID_XML.sub('\ufffd', value))
        escaped = escape(escaped, {'\r': '&#13;'})
    if cache is not None:
        cache[value] = escaped
    return escaped


def _cell(column, index, value, style=0, *, str_cache=None, dt_cache=None):
    t = type(value)
    if t is str:
        escaped = _escape_inline_str(value, str_cache)
        mark = f' s="{style}"' if style else ''
        return f'<c r="{column}{index}"{mark} t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>'
    if t is int:
        return f'<c r="{column}{index}"><v>{value}</v></c>'
    if t is float:
        return f'<c r="{column}{index}"><v>{clean_unit_number(value)}</v></c>'
    if isinstance(value, date):
        timed = isinstance(value, datetime)
        cached = dt_cache.get(value) if dt_cache is not None else None
        if cached is None:
            days = ((value if timed else datetime(value.year, value.month, value.day)) - _EPOCH).total_seconds() / 86400
            cached = repr(days)
            if dt_cache is not None:
                dt_cache[value] = cached
        return f'<c r="{column}{index}" s="{_TIME_STYLE if timed else _DATE_STYLE}"><v>{cached}</v></c>'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{column}{index}"><v>{clean_unit_number(value) if isinstance(value, float) else value}</v></c>'
    mark = f' s="{style}"' if style else ''
    return f'<c r="{column}{index}"{mark} t="inlineStr"><is><t xml:space="preserve">{_escape_inline_str(value, str_cache)}</t></is></c>'


def _sized_row(values):
    if isinstance(values, (tuple, list)):
        return values
    return tuple(islice(values, MAX_XLSX_COLUMNS + 1))


def _table_head(rows, editable, freeze_columns=0, hidden_columns=()):
    """Before the rows of a table: its header stays in sight, and each column is as wide as what it holds, within reason."""
    if not rows:
        longest = []
    else:
        longest = [0] * len(rows[0])
        for row in rows:
            if len(row) > len(longest):
                raise ValueError("XLSX table row exceeds its header width")
            for i, value in enumerate(row):
                t = type(value)
                size = 16 if t is datetime else len(value) if t is str else 16 if isinstance(value, datetime) else len(str(value))
                if size > longest[i]:
                    longest[i] = size
    if editable:
        for i, label in enumerate(rows[0]):
            if label in editable:
                longest[i] = max(longest[i], 16)
    max_width = 80 if editable else 44
    cols = []
    for i, size in enumerate(longest, 1):
        # Long frozen labels must leave space for the scrolling part of the grid.
        width = min(26 if i <= freeze_columns else max_width, max(9, size + 3))
        hidden = ' hidden="1"' if rows[0][i - 1] in hidden_columns else ''
        cols.append(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"{hidden}/>')
    if freeze_columns and not 0 < freeze_columns < len(longest):
        raise ValueError("Leave at least one scrollable column in the table.")
    split = f'xSplit="{freeze_columns}" ' if freeze_columns else ''
    pane = "bottomRight" if freeze_columns else "bottomLeft"
    return (f'<sheetViews><sheetView workbookViewId="0"><pane {split}ySplit="1" topLeftCell="{xlsx_column(freeze_columns + 1)}2" '
            f'activePane="{pane}" state="frozen"/></sheetView></sheetViews><cols>{"".join(cols)}</cols>')


def _input_lists(columns, last):
    lists = [f'<dataValidation type="list" allowBlank="1" showErrorMessage="1" sqref="{col}2:{col}{last}">'
             f'<formula1>"{escape(",".join(options))}"</formula1></dataValidation>'
             for col, options in columns.items() if options and last >= 2]
    return f'<dataValidations count="{len(lists)}">{"".join(lists)}</dataValidations>' if lists else ''


def _table_filter(sheet_number, name, last_column, last_row):
    """Calc drops filters on resave without a matching sheet-local defined name."""
    quoted = escape(name.replace("'", "''"))
    span = f'<autoFilter ref="A1:{last_column}{last_row}"/>'
    definition = (f'<definedName name="_xlnm._FilterDatabase" hidden="1" localSheetId="{sheet_number - 1}">'
                  f"'{quoted}'!$A$1:${last_column}${last_row}</definedName>")
    return span, definition


def _xlsx_workbook(sheets, *, tables=False, editable=None, locked_rows=frozenset(), freeze_columns=0, hidden_columns=()):
    """Build one strict OPC SpreadsheetML workbook with inline strings only (no formulas or hyperlinks). `tables`: each sheet
    is one table under one header, with dates as dates."""
    output = BytesIO()
    str_cache: dict[str, str] = {}
    dt_cache: dict[object, str] = {}
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as workbook:
        parts = [(i, name, row_iter, f"worksheets/sheet{i}.xml") for i, (name, row_iter) in enumerate(sheets, 1)]
        types = ''.join(f'<Override PartName="/xl/{path}" ContentType="{_PART_TYPE}worksheet+xml"/>'
                        for _, _, _, path in parts)
        workbook.writestr("[Content_Types].xml", f'<Types xmlns="{_OPC}content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_PART_TYPE}sheet.main+xml"/>{types}'
            + (f'<Override PartName="/xl/styles.xml" ContentType="{_PART_TYPE}styles+xml"/>' if tables else '') + '</Types>')
        workbook.writestr("_rels/.rels", f'<Relationships xmlns="{_OPC}relationships">'
            f'<Relationship Id="rId1" Type="{_OFFICE_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        names = ''.join(f'<sheet name={quoteattr(name)} sheetId="{i}" r:id="rId{i}"/>' for i, name, _, _ in parts)
        filters = []
        links = ''.join(f'<Relationship Id="rId{i}" Type="{_OFFICE_REL}/worksheet" Target="{path}"/>'
                        for i, _, _, path in parts)
        if tables:
            links += f'<Relationship Id="rId{len(parts) + 1}" Type="{_OFFICE_REL}/styles" Target="styles.xml"/>'
            workbook.writestr("xl/styles.xml", _INPUT_STYLES if editable else _STYLES)
        workbook.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{_OPC}relationships">{links}</Relationships>')
        str_get = str_cache.get
        dt_get = dt_cache.get
        needs_esc = _NEEDS_XML_ESCAPE.search
        columns = []
        for sheet_number, name, row_iter, path in parts:
            with workbook.open(f"xl/{path}", "w") as sheet:
                head = ""
                if tables:
                    row_iter = list(map(_sized_row, row_iter))
                    last_column = xlsx_column(len(row_iter[0]) if row_iter else 0)
                    head = (_table_head(row_iter, editable, freeze_columns, hidden_columns)
                            if sheet_number == 1 else _table_head(row_iter, editable))
                else:
                    row_iter = map(_sized_row, row_iter)
                chunks = [f'<worksheet xmlns="{_SHEET_NS}">{head}<sheetData>']
                inputs = {}
                for index, values in enumerate(row_iter, 1):
                    style = _HEAD_STYLE if tables and index == 1 else 0
                    row_cells = []
                    append_cell = row_cells.append
                    # Encode each position only once, even across sheets of different widths.
                    width = len(values)
                    if width > len(columns):
                        columns.extend(xlsx_column(i) for i in range(len(columns) + 1, width + 1))
                    for col, value in zip(columns, values, strict=False):
                        if editable:
                            if value is None:  # Omit a locked blank even in an editable column.
                                continue
                            if index == 1:
                                if value in editable:
                                    inputs[col] = editable[value]
                            else:
                                style = _INPUT_STYLE if col in inputs and index not in locked_rows else 0
                        t = type(value)
                        if t is str:
                            escaped = str_get(value)
                            if escaped is None:
                                if needs_esc(value) is None:
                                    escaped = value
                                else:
                                    if editable and _INVALID_XML.search(value):
                                        raise ValueError(f'Remove unsupported characters from the source for {name}!{col}{index} before exporting.')
                                    escaped = escape(_XSTRING_ESCAPE.sub('_x005F_', _INVALID_XML.sub('\ufffd', value)), {'\r': '&#13;'})
                                str_cache[value] = escaped
                            if style:
                                append_cell(f'<c r="{col}{index}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>')
                            else:
                                append_cell(f'<c r="{col}{index}" t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>')
                        elif t is int:
                            append_cell(f'<c r="{col}{index}"><v>{value}</v></c>')
                        elif t is float:
                            append_cell(f'<c r="{col}{index}"><v>{clean_unit_number(value)}</v></c>')
                        elif t is datetime:
                            cached = dt_get(value)
                            if cached is None:
                                cached = dt_cache[value] = repr((value - _EPOCH).total_seconds() / 86400)
                            append_cell(f'<c r="{col}{index}" s="{_TIME_STYLE}"><v>{cached}</v></c>')
                        elif t is date:
                            cached = dt_get(value)
                            if cached is None:
                                cached = dt_cache[value] = repr((datetime(value.year, value.month, value.day) - _EPOCH).total_seconds() / 86400)
                            append_cell(f'<c r="{col}{index}" s="{_DATE_STYLE}"><v>{cached}</v></c>')
                        else:
                            append_cell(_cell(col, index, value, style, str_cache=str_cache, dt_cache=dt_cache))
                    chunks.append(f'<row r="{index}">{"".join(row_cells)}</row>')
                    if len(chunks) >= 512:
                        sheet.write(''.join(chunks).encode())
                        chunks.clear()
                span = ''
                if tables:
                    span, definition = _table_filter(sheet_number, name, last_column, len(row_iter))
                    filters.append(definition)
                protection = '<sheetProtection sheet="1" autoFilter="0" sort="0"/>' if editable else ''
                lists = _input_lists(inputs, len(row_iter)) if editable else ''
                chunks.append(f'</sheetData>{protection}{span}{lists}</worksheet>')
                sheet.write(''.join(chunks).encode())
        definitions = f'<definedNames>{"".join(filters)}</definedNames>' if filters else ''
        workbook.writestr("xl/workbook.xml",
            f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_OFFICE_REL}">'
            f'{"<bookViews><workbookView/></bookViews>" if tables else ""}<sheets>{names}</sheets>{definitions}</workbook>')
    return output.getvalue()


def _sheet_rows(rows, note=""):
    """The rows by day as a table to read, sort and filter: dates and local times as such, the session's own number last."""
    header, *body = grouped_rows(rows, "day", note=note)
    date_cols = {i for i, col in enumerate(header) if col == "Date"}
    time_cols = {i for i, col in enumerate(header) if col in TIME_COLUMNS}
    date_cache: dict[str, date] = {}
    time_cache: dict[str, datetime] = {}

    yield header
    for row in body:
        out = list(row)
        for i in date_cols:
            value = out[i]
            if value:
                parsed = date_cache.get(value)
                if parsed is None:
                    parsed = date_cache[value] = date.fromisoformat(value)
                out[i] = parsed
        for i in time_cols:
            value = out[i]
            if value:
                parsed = time_cache.get(value)
                if parsed is None:
                    parsed = time_cache[value] = datetime.fromisoformat(value).replace(tzinfo=None)
                out[i] = parsed
        yield tuple(out)


def _finding_rows(findings, timezone, people):
    """The findings with their start and end by the department's clock, as the schedule beside them has its times."""
    zone, timed = ZoneInfo(timezone), {FINDING_COLUMNS.index("Start"), FINDING_COLUMNS.index("End")}

    def shown(value):
        try:
            at = datetime.fromisoformat(value)
        except ValueError:
            return value  # empty, or not an instant: as the check wrote it
        return at.date() if len(value) == 10 else at.astimezone(zone).replace(tzinfo=None) if at.tzinfo else at

    yield FINDING_COLUMNS
    yield from (tuple(shown(cell) if i in timed else cell for i, cell in enumerate(row)) for row in finding_summary_rows(findings, people))


def schedule_xlsx(rows, *, findings=None, timezone="UTC", note="", dated=True, filtered=""):
    """`filtered`: what the view left out, on a sheet of its own. The table is read by programs, the score check among them, so
    nothing ever stands above its header."""
    rows = list(rows)
    sheets = [(SHEET, _sheet_rows(rows, note))]
    if filtered:
        sheets.append(("Filtered", [["Filtered"], [filtered]]))
    if findings is not None:
        sheets.append(("Findings (not current)" if note and dated else "Findings", _finding_rows(findings, timezone, _people_shown(rows))))
    return tabular_xlsx(sheets)


def tabular_xlsx(sheets, *, editable=None, locked_rows=frozenset(), freeze_columns=0, hidden_columns=()):
    """Optionally unlock text fields by header, with a tuple of choices or () for free text.
    None leaves a locked blank. Read-only row numbers include the header as row 1.
    Freeze leading columns and hide named columns on the first sheet only.
    Sheet protection and hidden columns are just editing aids.
    """
    return _xlsx_workbook(sheets, tables=True, editable=editable, locked_rows=locked_rows,
                          freeze_columns=freeze_columns, hidden_columns=hidden_columns)


def _diagnostic_scope(cause, ev):
    parts = []
    seen = set()
    for session in ev.get("sessions") or ():
        if not isinstance(session, dict):
            continue
        services = [str(name) for name in (session.get("service_names") or ()) if name]
        label = ", ".join(services) or str(session.get("assignment_type_name") or session.get("location_name") or "")
        if label and label not in seen:
            seen.add(label)
            parts.append(label)
    if not parts:
        where = cause.get("where")
        where_label = where.get("label") if isinstance(where, dict) else ""
        if where_label:
            parts.append(str(where_label))
    if ev.get("outside_rota"):
        parts.append("Outside rota")
    return " · ".join(parts)


def staff_diagnostics_causes(staff_findings, *, person_name=""):
    """Wrap staff-allowlisted findings into canonical cause records without introducing any colleague data."""
    from .finding_identity import public_finding_key
    from .validation import remediation_type_for

    causes = []
    for finding in staff_findings or ():
        if not isinstance(finding, dict):
            continue
        code = str(finding.get("code") or "")
        severity = str(finding.get("severity") or "warning")
        key = str(finding.get("finding_key") or public_finding_key(finding))
        remediation = str(finding.get("remediation_type") or remediation_type_for(code, detail=finding.get("detail")))
        message = UNAVAILABLE_SAFE_MESSAGE if code == "UNAVAILABLE" else str(finding.get("message") or "")
        shift_id = finding.get("shift_id")
        rule_version = finding.get("rule_version")
        causes.append({
            "id": f"staff:{key[:24]}",
            "level": "must" if severity == "error" else "could",
            "safety": False,
            "new": False,
            "checks": 1,
            "sentence": message,
            "remediation_type": remediation,
            "rule_version": rule_version,
            "action": {"kind": "", "scope": {}},
            "evidence": [{
                "finding_key": key,
                "code": code,
                "severity": severity,
                "rule_id": finding.get("rule_id"),
                "rule_name": "",
                "rule_version": rule_version,
                "remediation_type": remediation,
                "person_id": finding.get("person_id"),
                "person_name": person_name,
                "shift_id": shift_id,
                "shift_ids": [shift_id] if shift_id else [],
                "start": finding.get("start"),
                "end": finding.get("end"),
                "outside_rota": False,
                "message": message,
                "reason": message,
                "explanation": None,
                "detail": finding.get("detail"),
            }],
        })
    return causes


def reconciled_diagnostics(causes, *, level=None, remediation_type=None, sort="priority", metadata=None):
    """Full, untruncated diagnostic rows reconciled with the canonical cause filter/sort/reconciliation helpers."""
    from packages.contracts.schemas import FIX_ACTION_LABELS
    from .finding_identity import public_finding_key
    from .rota_summary import cause_reconciliation, matching_causes
    from .validation import remediation_type_for

    matched = matching_causes(causes or (), level=level, remediation_type=remediation_type, sort=sort)
    reconciliation = cause_reconciliation(matched)
    summary = {"total_causes": len(matched), **reconciliation}
    summary_rows: list[tuple[str, str | int | float]] = [
        ("total_causes", summary["total_causes"]),
        ("raw_finding_count", summary["raw_finding_count"]),
        ("unique_finding_key_count", summary["unique_finding_key_count"]),
        ("merged_finding_count", summary["merged_finding_count"]),
        ("deduplicated", "true" if summary["deduplicated"] else "false"),
        ("level", level or ""),
        ("remediation_type", remediation_type or ""),
        ("sort", sort),
    ]
    for key, value in (metadata or {}).items():
        if value is None:
            continue
        cell = value if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)
        summary_rows.append((str(key), cell))

    rows = []
    for cause in matched:
        cause_id = str(cause.get("id") or "")
        cause_level = str(cause.get("level") or "")
        safety = "true" if cause.get("safety") else "false"
        is_new = "true" if cause.get("new") else "false"
        sentence = str(cause.get("sentence") or "")
        action_obj = cause.get("action") if isinstance(cause.get("action"), dict) else {}
        action_kind = str(action_obj.get("kind") or "")
        action_label = str(FIX_ACTION_LABELS.get(action_kind, action_kind))
        scope_obj = action_obj.get("scope") if isinstance(action_obj.get("scope"), dict) else {}
        cause_remediation = str(cause.get("remediation_type") or "")
        cause_version = cause.get("rule_version")

        for ev in cause.get("evidence") or ():
            if not isinstance(ev, dict):
                continue
            code = str(ev.get("code") or "")
            severity = str(ev.get("severity") or "")
            rule_id = str(ev.get("rule_id") or "")
            # UNAVAILABLE rows never echo any raw message as a rule label or explanation.
            rule_name = "" if code == "UNAVAILABLE" else str(ev.get("rule_name") or "")
            version = ev.get("rule_version") if ev.get("rule_version") is not None else cause_version
            version_cell = version if isinstance(version, int) and version >= 1 else ""
            remediation = str(ev.get("remediation_type") or cause_remediation
                              or remediation_type_for(code, detail=ev.get("detail")))
            person_name = str(ev.get("person_name") or "")
            shift_ids = [str(sid) for sid in (ev.get("shift_ids") or ()) if sid]
            if not shift_ids and ev.get("shift_id"):
                shift_ids = [str(ev["shift_id"])]
            start = str(ev.get("start") or scope_obj.get("starts_on") or "")
            end = str(ev.get("end") or scope_obj.get("ends_on") or "")
            scope_text = _diagnostic_scope(cause, ev)
            if code == "UNAVAILABLE":
                explanation = UNAVAILABLE_SAFE_MESSAGE
            else:
                text_parts = []
                for candidate in (ev.get("reason") or ev.get("message"), ev.get("explanation")):
                    text = str(candidate or "").strip()
                    if text and text not in text_parts:
                        text_parts.append(text)
                explanation = " · ".join(text_parts)
            finding_key = str(ev.get("finding_key") or public_finding_key(ev))
            rows.append((
                cause_id,
                cause_level,
                safety,
                is_new,
                sentence,
                finding_key,
                code,
                severity,
                rule_id,
                rule_name,
                version_cell,
                remediation,
                action_label,
                person_name,
                start,
                end,
                scope_text,
                explanation,
                " | ".join(shift_ids),
            ))
    return {"summary": summary, "summary_rows": summary_rows, "rows": rows}


def diagnostics_csv(causes, *, level=None, remediation_type=None, sort="priority", metadata=None, projected=None):
    """Full reconciled diagnostics CSV reusing the canonical formula-safe CSV writer."""
    data = projected if projected is not None else reconciled_diagnostics(
        causes, level=level, remediation_type=remediation_type, sort=sort, metadata=metadata)
    all_rows = chain(
        (("Reconciliation summary",), DIAGNOSTICS_SUMMARY_COLUMNS),
        data["summary_rows"],
        (("",), ("Diagnostics",), DIAGNOSTICS_COLUMNS),
        data["rows"],
    )
    return csv_text(all_rows).encode("utf-8")


def diagnostics_xlsx(causes, *, level=None, remediation_type=None, sort="priority", metadata=None, projected=None):
    """Full reconciled diagnostics XLSX workbook with Summary and Diagnostics sheets (inline strings only)."""
    data = projected if projected is not None else reconciled_diagnostics(
        causes, level=level, remediation_type=remediation_type, sort=sort, metadata=metadata)
    return _xlsx_workbook([
        ("Summary", chain((DIAGNOSTICS_SUMMARY_COLUMNS,), data["summary_rows"])),
        ("Diagnostics", chain((DIAGNOSTICS_COLUMNS,), data["rows"])),
    ])


def diagnostics_html(causes, *, title, stylesheet_url, level=None, remediation_type=None, sort="priority",
                     metadata=None, projected=None):
    """Strict-CSP, escaped printable HTML report of full reconciled diagnostics (zero inline styles or scripts)."""
    from html import escape as html_escape

    data = projected if projected is not None else reconciled_diagnostics(
        causes, level=level, remediation_type=remediation_type, sort=sort, metadata=metadata)
    summary_body = "".join(
        "<tr><th scope=\"row\">" + html_escape(str(metric)) + "</th><td>" + html_escape(str(value)) + "</td></tr>"
        for metric, value in data["summary_rows"]
    )
    finding_key_idx = DIAGNOSTICS_COLUMNS.index("Finding key")
    head_cells = "".join("<th scope=\"col\">" + html_escape(col) + "</th>" for col in DIAGNOSTICS_COLUMNS)
    row_html = "".join(
        "<tr data-finding-key=\"" + html_escape(str(row[finding_key_idx])) + "\">"
        + "".join("<td>" + html_escape(str(cell)) + "</td>" for cell in row)
        + "</tr>"
        for row in data["rows"]
    ) or f'<tr><td colspan="{len(DIAGNOSTICS_COLUMNS)}">No matching diagnostics.</td></tr>'
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        '<title>' + html_escape(str(title)) + '</title>'
        '<link rel="stylesheet" href="' + html_escape(str(stylesheet_url), quote=True) + '">'
        '</head><body>'
        '<h1>' + html_escape(str(title)) + '</h1>'
        '<section class="print-reconciliation" aria-label="Reconciliation summary">'
        '<h2>Reconciliation summary</h2>'
        '<div class="print-table" role="region" aria-label="Reconciliation summary" tabindex="0">'
        '<table><thead><tr><th scope="col">Metric</th><th scope="col">Value</th></tr></thead>'
        '<tbody>' + summary_body + '</tbody></table></div></section>'
        '<section class="print-findings" aria-label="Reconciled diagnostics">'
        '<h2>Diagnostics</h2>'
        '<div class="print-table" role="region" aria-label="Reconciled diagnostics" tabindex="0">'
        '<table><thead><tr>' + head_cells + '</tr></thead><tbody>' + row_html + '</tbody></table></div></section>'
        '</body></html>'
    )
