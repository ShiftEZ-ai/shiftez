"""Full reconciled diagnostics export: untruncated >50/120/500 rows, 1:1 key reconciliation with the full Fix list,
filter/sort preservation (with safety causes always first), strict multi-tenant/cross-department/private-draft/role
privacy, rate-limit enforcement, CSV/XLSX/HTML injection safety, and strict-CSP web export wiring."""
import csv
from io import BytesIO, StringIO
from datetime import timedelta
import json
import re
import subprocess
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from apps.api import main as api_main
from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import rota_summary as summary_service, schedule_view
from packages.contracts import schemas as s
from packages.domain import schedule_export as files, time as clock
from packages.domain.rota_summary import cause_reconciliation, matching_causes, rota_summary
from .api_reviewed_roles import TEAM
from .conftest import TEST_PASSWORD
from .governance_support import identity, second_department
from . import once_a_minute
from .test_client_empty_state_actions import EMPTY_STATE_DOM
from .test_organisation_isolation import OTHER, second_organisation
from .test_postgres_roles import runtime  # noqa: F401
from .test_schedule_export import workbook_rows


def _synthetic_finding(n: int, **extra):
    """Its own rule, so its own cause; every third is mandatory."""
    return {
        "code": "MAX_DUTIES",
        "severity": "warning" if n % 3 else "error",
        "message": "Too many duties",
        "shift_id": None,
        "person_id": f"synthetic-{n % 7}",
        "rule_id": f"rule-{n:03}",
        "remediation_type": "configuration" if n % 4 == 0 else "schedule",
        "start": "2026-10-04T08:00:00+02:00",
        "end": "2026-10-04T12:00:00+02:00",
        "detail": None,
        **extra,
    }


def _synthetic_check(size: int):
    """`size` causes. Every 10th also covers a colleague (another key); every 25th repeats its own key once."""
    findings = [_synthetic_finding(n) for n in range(size)]
    findings += [_synthetic_finding(n, person_id="synthetic-colleague") for n in range(0, size, 10)]
    findings += [_synthetic_finding(n, end="2026-10-04T13:00:00+02:00") for n in range(0, size, 25)]
    errors = sum(f["severity"] == "error" for f in findings)
    return {
        "findings": findings,
        "coverage": [],
        "valid": False,
        "error_count": errors,
        "warning_count": len(findings) - errors,
        "evaluated_at": "2026-10-01T08:00:00+00:00",
    }


def _parse_diagnostics_csv(content: bytes) -> tuple[dict[str, str], list[dict[str, str]]]:
    assert content.startswith(b"\xef\xbb\xbf") and content.endswith(b"\r\n")
    raw_rows = list(csv.reader(StringIO(content.decode("utf-8-sig"), newline="")))
    assert raw_rows[0] == ["Reconciliation summary"]
    assert tuple(raw_rows[1]) == files.DIAGNOSTICS_SUMMARY_COLUMNS
    diag_marker = raw_rows.index(["Diagnostics"])
    summary = {row[0]: row[1] for row in raw_rows[2:diag_marker] if len(row) >= 2 and row[0]}
    assert tuple(raw_rows[diag_marker + 1]) == files.DIAGNOSTICS_COLUMNS
    headers = raw_rows[diag_marker + 1]
    rows = [dict(zip(headers, row)) for row in raw_rows[diag_marker + 2:] if row]
    return summary, rows


def _parse_diagnostics_xlsx(content: bytes) -> tuple[dict[str, str], list[dict[str, str]]]:
    wb = workbook_rows(content)
    assert list(wb) == ["Summary", "Diagnostics"]
    summary = {row["Metric"]: row["Value"] for row in wb["Summary"]}
    return summary, wb["Diagnostics"]


def _html_finding_keys(html_text: str) -> list[str]:
    return re.findall(r'data-finding-key="([0-9a-f]+)"', html_text)


@pytest.fixture
def large_rota(h, monkeypatch):
    def make(size: int, name: str = "Synthetic large diagnostics rota"):
        workspace = h.workspace(name)
        base_check = _synthetic_check(size)
        # Mark every 5th cause as `new` via fix_list_state so sort=new has a deterministic non-trivial order.
        base_causes = rota_summary(base_check)["fix_list"]["causes"]
        previous_ids = [c["id"] for i, c in enumerate(base_causes) if i % 5 != 0]
        check = {**base_check, "fix_list_state": {"previous_ids": previous_ids}, **summary_service.NO_CHECK_JOB}
        monkeypatch.setattr(summary_service, "summary_check", lambda db, w, **_: (
            "synthetic-diagnostics-fp", check, [], "2026-10-01T08:00:00+00:00"))
        return workspace["id"]
    return make


@pytest.mark.parametrize("size", (60, 120, 500))
def test_full_diagnostics_export_never_truncates_and_reconciles_1_to_1_with_fix_list(h, large_rota, size):
    wid = large_rota(size)
    fix_path = f"/api/workspaces/{wid}/fix-list"
    export_path = f"/api/workspaces/{wid}/fix-list/export"

    # Read the full Fix list as on main and compute canonical reconciliation counts.
    full_list = h.get("coordinator", fix_path)
    expected_causes = matching_causes(full_list["causes"])
    expected_rec = cause_reconciliation(expected_causes)
    expected_cause_ids = [c["id"] for c in expected_causes]
    expected_unique_keys = {ev["finding_key"] for c in expected_causes for ev in c["evidence"]}
    assert len(expected_cause_ids) == size
    assert len(expected_unique_keys) == expected_rec["unique_finding_key_count"]
    assert expected_rec["raw_finding_count"] > size

    # 1. CSV export
    csv_resp = h.client("coordinator").get(f"{export_path}?format=csv")
    assert csv_resp.status_code == 200, csv_resp.text
    assert csv_resp.headers["content-type"] == "text/csv; charset=utf-8"
    assert csv_resp.headers["cache-control"] == "private, no-store"
    assert int(csv_resp.headers["x-diagnostics-total-causes"]) == len(expected_causes)
    assert int(csv_resp.headers["x-diagnostics-raw-findings"]) == expected_rec["raw_finding_count"]
    assert int(csv_resp.headers["x-diagnostics-unique-keys"]) == expected_rec["unique_finding_key_count"]
    assert int(csv_resp.headers["x-diagnostics-merged-findings"]) == expected_rec["merged_finding_count"]
    assert csv_resp.headers["x-diagnostics-deduplicated"] == ("true" if expected_rec["deduplicated"] else "false")

    csv_summary, csv_rows = _parse_diagnostics_csv(csv_resp.content)
    assert int(csv_summary["total_causes"]) == len(expected_causes) == size
    assert int(csv_summary["raw_finding_count"]) == expected_rec["raw_finding_count"] == len(csv_rows)
    assert int(csv_summary["unique_finding_key_count"]) == expected_rec["unique_finding_key_count"]
    assert int(csv_summary["merged_finding_count"]) == expected_rec["merged_finding_count"]
    assert csv_summary["deduplicated"] == ("true" if expected_rec["deduplicated"] else "false")
    assert len(csv_rows) > 50
    csv_unique_keys = {row["Finding key"] for row in csv_rows}
    assert csv_unique_keys == expected_unique_keys
    assert list(dict.fromkeys(row["Cause ID"] for row in csv_rows)) == expected_cause_ids

    # 2. XLSX export
    xlsx_resp = h.client("coordinator").get(f"{export_path}?format=xlsx")
    assert xlsx_resp.status_code == 200, xlsx_resp.text
    assert xlsx_resp.headers["content-type"] == files.XLSX_MEDIA
    xlsx_summary, xlsx_rows = _parse_diagnostics_xlsx(xlsx_resp.content)
    assert xlsx_summary == csv_summary
    assert xlsx_rows == csv_rows

    # 3. HTML export (strict CSP: zero inline styles or scripts)
    html_resp = h.client("coordinator").get(f"{export_path}?format=html")
    assert html_resp.status_code == 200, html_resp.text
    assert html_resp.headers["content-type"].startswith("text/html")
    assert "style=" not in html_resp.text.lower()
    assert "<style" not in html_resp.text.lower()
    assert "<script" not in html_resp.text.lower()
    html_keys = _html_finding_keys(html_resp.text)
    assert len(html_keys) == expected_rec["raw_finding_count"]
    assert set(html_keys) == expected_unique_keys


@pytest.mark.parametrize("level,remediation_type,sort", [
    ("must", None, "priority"),
    ("could", None, "new"),
    (None, "configuration", "priority"),
    ("must", "configuration", "new"),
    (None, None, "new"),
])
def test_active_filters_and_sort_are_preserved_across_export_formats(h, large_rota, level, remediation_type, sort):
    wid = large_rota(120)
    params = []
    if level is not None:
        params.append(f"level={level}")
    if remediation_type is not None:
        params.append(f"remediation_type={remediation_type}")
    if sort != "priority":
        params.append(f"sort={sort}")
    qs = "&".join(params)

    full_list = h.get("coordinator", f"/api/workspaces/{wid}/fix-list")
    expected_causes = matching_causes(full_list["causes"], level=level, remediation_type=remediation_type, sort=sort)
    expected_rec = cause_reconciliation(expected_causes)
    expected_cause_ids = [c["id"] for c in expected_causes]
    expected_unique_keys = {ev["finding_key"] for c in expected_causes for ev in c["evidence"]}

    export_url = f"/api/workspaces/{wid}/fix-list/export"
    for fmt in ("csv", "xlsx", "html"):
        resp = h.client("coordinator").get(f"{export_url}?format={fmt}" + (f"&{qs}" if qs else ""))
        assert resp.status_code == 200, (fmt, resp.text)
        if fmt == "csv":
            summary, rows = _parse_diagnostics_csv(resp.content)
        elif fmt == "xlsx":
            summary, rows = _parse_diagnostics_xlsx(resp.content)
        else:
            keys = _html_finding_keys(resp.text)
            assert len(keys) == expected_rec["raw_finding_count"]
            assert set(keys) == expected_unique_keys
            continue

        assert int(summary["total_causes"]) == len(expected_causes)
        assert int(summary["raw_finding_count"]) == expected_rec["raw_finding_count"] == len(rows)
        assert int(summary["unique_finding_key_count"]) == expected_rec["unique_finding_key_count"]
        assert int(summary["merged_finding_count"]) == expected_rec["merged_finding_count"]
        assert summary["level"] == (level or "")
        assert summary["remediation_type"] == (remediation_type or "")
        assert summary["sort"] == sort
        assert {row["Finding key"] for row in rows} == expected_unique_keys
        assert list(dict.fromkeys(row["Cause ID"] for row in rows)) == expected_cause_ids
        if level is not None:
            assert all(row["Level"] == level for row in rows)
        if remediation_type is not None:
            assert all(row["Remediation type"] == remediation_type for row in rows)


def test_matching_causes_keeps_safety_causes_ahead_of_new_causes():
    causes = [
        {"id": "non-safety-new", "level": "must", "safety": False, "new": True, "checks": 5, "remediation_type": "schedule", "evidence": []},
        {"id": "safety-existing", "level": "must", "safety": True, "new": False, "checks": 1, "remediation_type": "schedule", "evidence": []},
        {"id": "safety-new", "level": "must", "safety": True, "new": True, "checks": 1, "remediation_type": "schedule", "evidence": []},
        {"id": "non-safety-old", "level": "must", "safety": False, "new": False, "checks": 9, "remediation_type": "schedule", "evidence": []},
    ]
    assert [c["id"] for c in matching_causes(causes, sort="new")] == [
        "safety-new", "safety-existing", "non-safety-new", "non-safety-old",
    ]


def test_fix_list_export_validates_query_params_staleness_and_rate_limit(h, large_rota, monkeypatch):
    wid = large_rota(60)
    export_url = f"/api/workspaces/{wid}/fix-list/export"
    for bad in ("format=pdf", "level=urgent", "remediation_type=bogus", "sort=random"):
        assert h.client("coordinator").get(f"{export_url}?{bad}").status_code == 422, bad
    stale_rev = h.client("coordinator").get(f"{export_url}?revision=999")
    assert stale_rev.status_code == 409 and stale_rev.json()["error"]["code"] == "STALE_REVISION"
    stale_fp = h.client("coordinator").get(f"{export_url}?fingerprint=wrong-fp")
    assert stale_fp.status_code == 409 and stale_fp.json()["error"]["code"] == "STALE_INPUTS"

    seen_buckets = []
    def reject_exports(engine, bucket, keys, limit, window, message):
        seen_buckets.append(bucket)
        raise Problem(429, "RATE_LIMITED", message)

    monkeypatch.setattr(api_main, "enforce", reject_exports)
    limited = h.client("coordinator").get(f"{export_url}?format=csv")
    assert limited.status_code == 429
    assert seen_buckets == ["exports"]


def test_fix_list_export_enforces_roles_cross_org_cross_department_private_draft_and_leave_privacy(h):
    other_dept = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        h.seed["identities"].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))["identities"])
        db.get(m.Department, h.seed["department_id"]).leave_reason_display = "none"

    p0 = h.seed["people"][0]
    ws = h.workspace("Synthetic privacy draft")
    ws = h.shift(ws, "2026-10-05T08:00:00+03:00", "2026-10-05T12:00:00+03:00", people=[p0])["workspace"]
    h.command("coordinator", "availability.record", {
        "person_id": p0, "kind": "recorded_leave",
        "start": "2026-10-05T08:00:00+03:00", "end": "2026-10-05T12:00:00+03:00",
        "private_reason": "SECRET-CLINICAL-LEAVE-NOTE",
    })
    ws = h.lifecycle(ws, "validate")["workspace"]
    export_url = f"/api/workspaces/{ws['id']}/fix-list/export"

    # Sweep every role in ROLE_NAMES: only TEAM roles may export draft Fix-list diagnostics.
    for role in s.ROLE_NAMES:
        actor_key = role if role in h.seed["identities"] else f"diag_role_{role}"
        if actor_key not in h.seed["identities"]:
            identity(h, actor_key, [role])
        expected = 200 if role in TEAM else 403
        for fmt in ("csv", "xlsx", "html"):
            resp = h.client(actor_key).get(f"{export_url}?format={fmt}")
            assert resp.status_code == expected, (role, fmt, resp.status_code)
            if expected == 403:
                assert "SECRET-CLINICAL-LEAVE-NOTE" not in resp.text

    # Cross-organisation callers cannot access this workspace's diagnostics export.
    for role in ("b_coordinator", "b_admin", "b_auditor"):
        for fmt in ("csv", "xlsx", "html"):
            resp = h.client(role).get(f"{export_url}?format={fmt}")
            assert resp.status_code in (403, 404), (role, fmt)
            assert "SECRET-CLINICAL-LEAVE-NOTE" not in resp.text
            assert ws["id"] not in resp.text

    # Cross-department callers in the SAME organisation cannot access this workspace's diagnostics export.
    identity(h, "other_dept_coordinator", ["coordinator"], department=other_dept)
    identity(h, "other_dept_admin", ["admin"], department=other_dept)
    identity(h, "other_dept_auditor", ["auditor"], department=other_dept)
    for role in ("other_dept_coordinator", "other_dept_admin", "other_dept_auditor"):
        for fmt in ("csv", "xlsx", "html"):
            resp = h.client(role).get(f"{export_url}?format={fmt}")
            assert resp.status_code in (403, 404), (role, fmt)
            assert "SECRET-CLINICAL-LEAVE-NOTE" not in resp.text
            assert ws["id"] not in resp.text

    # Auditor can export shared workspace diagnostics, with general leave wording and ZERO private leave reason.
    for fmt in ("csv", "xlsx", "html"):
        auditor_resp = h.client("auditor").get(f"{export_url}?format={fmt}")
        assert auditor_resp.status_code == 200, (fmt, auditor_resp.text)
        if fmt == "xlsx":
            _, rows = _parse_diagnostics_xlsx(auditor_resp.content)
            body_text = repr(rows)
        elif fmt == "csv":
            _, rows = _parse_diagnostics_csv(auditor_resp.content)
            body_text = auditor_resp.text
        else:
            body_text = auditor_resp.text
        assert "SECRET-CLINICAL-LEAVE-NOTE" not in body_text
        assert "Duties while on leave or away" in body_text
        assert "Duties during approved leave" not in body_text

    # Private draft of coordinator is invisible (404) to auditor, approver, and another coordinator.
    private_ws = h.command("coordinator", "workspace.create", {
        "name": "Synthetic Private Sandbox", "starts_on": "2026-10-12", "ends_on": "2026-10-19",
        "visibility": "private", "purpose": "sandbox",
    })["workspace"]
    identity(h, "peer_coordinator", ["coordinator"])
    for role in ("auditor", "peer_coordinator", "approver"):
        assert h.client(role).get(f"/api/workspaces/{private_ws['id']}/fix-list/export").status_code == 404
    assert h.client("coordinator").get(f"/api/workspaces/{private_ws['id']}/fix-list/export").status_code == 200


def test_published_diagnostics_export_strictly_redacts_colleagues_and_blocks_cross_tenant(h):
    other_dept = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        h.seed["identities"].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))["identities"])
        p0, p1 = h.seed["people"][:2]
        db.get(m.Person, p0).display_name = "Synthetic Staff Viewer"
        db.get(m.Person, p1).display_name = "Synthetic Colleague Private"

    # Advisory rule breached by BOTH viewer (p0) and colleague (p1) so publication succeeds with findings for both.
    h.policy({"kind": "max_duties", "maximum": 0, "window": "week"}, {"person_id": p0}, severity="advisory")
    h.policy({"kind": "max_duties", "maximum": 0, "window": "week"}, {"person_id": p1}, severity="advisory")
    ws = h.workspace("Synthetic published diagnostics")
    own = h.shift(ws, "2026-10-05T08:00:00+03:00", "2026-10-05T12:00:00+03:00", people=[p0])
    theirs = h.shift(own["workspace"], "2026-10-06T08:00:00+03:00", "2026-10-06T12:00:00+03:00", people=[p1])
    pub_id = h.publish(theirs["workspace"])["publication_id"]
    own, theirs = own["shift_id"], theirs["shift_id"]

    # Coordinator gets both people's findings with full reconciliation counts.
    coord_csv = h.client("coordinator").get(f"/api/reports/{pub_id}?format=diagnostics_csv")
    assert coord_csv.status_code == 200, coord_csv.text
    coord_summary, coord_rows = _parse_diagnostics_csv(coord_csv.content)
    assert {(r["Session IDs"], r["Person"]) for r in coord_rows} >= {(own, "Synthetic Staff Viewer"), (theirs, "Synthetic Colleague Private")}
    assert "Person ID" not in coord_rows[0] and list(coord_rows[0])[-1] == "Session IDs"
    colleague_keys = {r["Finding key"] for r in coord_rows if r["Session IDs"] == theirs}
    own_keys = {r["Finding key"] for r in coord_rows if r["Session IDs"] == own}
    assert own_keys and colleague_keys and own_keys.isdisjoint(colleague_keys)
    assert int(coord_summary["unique_finding_key_count"]) == len({r["Finding key"] for r in coord_rows})

    # Staff gets ONLY their own allowlisted findings across CSV, XLSX, and HTML — zero colleague PII or keys!
    forbidden_tokens = (p1, "Synthetic Colleague Private", *colleague_keys)
    for fmt in ("diagnostics_csv", "diagnostics_xlsx", "diagnostics_html"):
        staff_resp = h.client("staff").get(f"/api/reports/{pub_id}?format={fmt}")
        assert staff_resp.status_code == 200, (fmt, staff_resp.text)
        if fmt == "diagnostics_csv":
            summary, rows = _parse_diagnostics_csv(staff_resp.content)
            raw_text = staff_resp.text
            assert {(r["Session IDs"], r["Person"]) for r in rows} == {(own, "Synthetic Staff Viewer")}
            assert {r["Finding key"] for r in rows} == own_keys
            assert int(summary["unique_finding_key_count"]) == len(own_keys)
        elif fmt == "diagnostics_xlsx":
            summary, rows = _parse_diagnostics_xlsx(staff_resp.content)
            raw_text = repr(rows) + repr(summary)
            assert {(r["Session IDs"], r["Person"]) for r in rows} == {(own, "Synthetic Staff Viewer")}
            assert {r["Finding key"] for r in rows} == own_keys
            assert int(summary["unique_finding_key_count"]) == len(own_keys)
        else:
            raw_text = staff_resp.text
            assert set(_html_finding_keys(raw_text)) == own_keys
            assert "style=" not in raw_text.lower() and "<script" not in raw_text.lower()
        for token in forbidden_tokens:
            assert token not in raw_text, (fmt, token)

    # Staff probing colleague person_id -> 403; unlinked staff -> 404; cross-org and cross-department -> 404.
    assert h.client("staff").get(f"/api/reports/{pub_id}?format=diagnostics_csv&person_id={p1}").status_code == 403
    identity(h, "unlinked_diag_staff", ["staff"])
    assert h.client("unlinked_diag_staff").get(f"/api/reports/{pub_id}?format=diagnostics_csv").status_code == 404
    identity(h, "pub_other_dept_coordinator", ["coordinator"], department=other_dept)
    for role in ("b_coordinator", "pub_other_dept_coordinator"):
        for fmt in ("diagnostics_csv", "diagnostics_xlsx", "diagnostics_html"):
            resp = h.client(role).get(f"/api/reports/{pub_id}?format={fmt}")
            assert resp.status_code in (403, 404), (role, fmt)
            assert "Synthetic Colleague Private" not in resp.text
            assert "Synthetic Staff Viewer" not in resp.text


def test_diagnostics_export_sanitizes_csv_formula_injection_xlsx_inline_str_and_html_escaping():
    hostile_inputs = [
        "=CMD|'/C calc'!A0",
        "+1+1",
        "-2+3",
        "@SUM(A1:A2)",
        "\t=1+1",
        "\r=1+1",
        "\rplain",
        "  ＝1+1",
        "<script>alert(1)</script>",
    ]
    causes = []
    for idx, payload in enumerate(hostile_inputs):
        f = _synthetic_finding(idx, person_id=f"p-{idx}", message=payload)
        causes.append({
            "id": f"cause-{idx}",
            "level": "must",
            "safety": False,
            "new": False,
            "checks": 1,
            "sentence": payload,
            "remediation_type": "schedule",
            "rule_version": 1,
            "action": {"kind": "open_line", "scope": {"starts_on": "2026-10-04", "ends_on": "2026-10-11"}},
            "evidence": [{
                **f,
                "finding_key": f"{idx:064x}",
                "rule_name": payload,
                "person_name": payload,
                "reason": payload,
                "explanation": None,
                "shift_ids": [],
                "sessions": [],
            }],
        })

    # 1. CSV formula-injection guard: every cell starting with =, +, -, @, tab, CR, or fullwidth = gets a leading '.
    csv_bytes = files.diagnostics_csv(causes)
    _, csv_rows = _parse_diagnostics_csv(csv_bytes)
    assert len(csv_rows) == len(hostile_inputs)
    for payload, row in zip(hostile_inputs, csv_rows):
        if payload.startswith("<"):
            assert row["Cause"] == payload
        else:
            assert row["Cause"] == "'" + payload
            assert row["Rule"] == "'" + payload
            assert row["Person"] == "'" + payload
            stripped = payload.strip()
            expected_expl = ("'" + stripped) if stripped and stripped[0] in ("=", "+", "-", "@", "＝") else stripped
            assert row["Explanation"] == expected_expl

    # 2. XLSX inlineStr guard: workbook_rows asserts zero <f> formula nodes, zero <hyperlink> nodes,
    #    every hostile string is typed as inlineStr, and CR is XML-escaped (&#13;).
    xlsx_bytes = files.diagnostics_xlsx(causes)
    _, xlsx_rows = _parse_diagnostics_xlsx(xlsx_bytes)
    assert len(xlsx_rows) == len(hostile_inputs)
    assert [r["Cause"] for r in xlsx_rows] == hostile_inputs
    with ZipFile(BytesIO(xlsx_bytes)) as zf:
        sheet_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
        assert "<f" not in sheet_xml and "<hyperlink" not in sheet_xml
        assert "&#13;=1+1" in sheet_xml

    # 3. HTML escaping & strict CSP: zero unescaped <script>, zero inline style attributes.
    html_text = files.diagnostics_html(causes, title="<script>bad</script>", stylesheet_url="/assets/print.css")
    assert "<script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "&lt;script&gt;bad&lt;/script&gt;" in html_text
    assert "style=" not in html_text.lower()


def test_unavailable_diagnostics_row_blanks_rule_name_even_with_rule_id():
    cause = {
        "id": "cause-unavail",
        "level": "must",
        "safety": True,
        "new": False,
        "checks": 1,
        "sentence": "Duties while on leave or away",
        "remediation_type": "schedule",
        "action": {"kind": "open_line", "scope": {"starts_on": "2026-10-04", "ends_on": "2026-10-11"}},
        "evidence": [{
            "finding_key": f"{0:064x}",
            "code": "UNAVAILABLE",
            "severity": "error",
            "rule_id": "rule-unavail-1",
            "rule_name": "SECRET-PRIVATE-LEAVE-LABEL",
            "person_id": "p-1",
            "person_name": "Synthetic Staff",
            "reason": "SECRET-PRIVATE-LEAVE-REASON",
            "explanation": "SECRET-PRIVATE-LEAVE-EXPLANATION",
            "shift_ids": ["s-1"],
        }],
    }
    assert schedule_view.UNAVAILABLE_SAFE_MESSAGE is files.UNAVAILABLE_SAFE_MESSAGE
    _, csv_rows = _parse_diagnostics_csv(files.diagnostics_csv([cause]))
    assert len(csv_rows) == 1
    assert csv_rows[0]["Rule ID"] == "rule-unavail-1"
    assert csv_rows[0]["Rule"] == ""
    assert csv_rows[0]["Explanation"] == files.UNAVAILABLE_SAFE_MESSAGE
    _, xlsx_rows = _parse_diagnostics_xlsx(files.diagnostics_xlsx([cause]))
    assert xlsx_rows[0]["Rule ID"] == "rule-unavail-1"
    assert xlsx_rows[0]["Rule"] == ""
    assert xlsx_rows[0]["Explanation"] == files.UNAVAILABLE_SAFE_MESSAGE
    html_text = files.diagnostics_html([cause], title="Diagnostics", stylesheet_url="/assets/print.css")
    assert "SECRET-PRIVATE-LEAVE" not in html_text


def test_web_fix_list_export_trigger_wires_filters_and_strict_csp(client_modules):
    script = (
        EMPTY_STATE_DOM
        + f"const f = await import({json.dumps((client_modules / 'fix_list.js').as_uri())});"
        + r"""
globalThis.MutationObserver = class { observe() {} disconnect() {} };
const out = {};
out.defaultPath = f.fixListExportPath('rota-1');
out.filteredPath = f.fixListExportPath('rota-1', {
  format: 'xlsx', groupVersionId: 'gv-9', level: 'must', remediationType: 'configuration',
  sort: 'new', revision: 7, fingerprint: 'fp-abc',
});

const downloaded = [];
const sampleList = {
  workspace_id: 'rota-42', revision: 3, fingerprint: 'fp-42',
  summary: {
    must: 1, could: 0, score: 75, uncapped_score: 75,
    places_filled: 2, places_total: 3, places_open: 1,
    checks_must: 1, checks_could: 0, fairness_checks: 0, acknowledged: 0,
    submit_blocked: true, checked_at: '2026-10-04T09:00:00Z',
  },
  causes: [],
};
globalThis.fetch = async (url) => {
  const s = String(url);
  const body = s.includes('/fix-list') ? sampleList : {views: [], defaults: {}};
  return {
    ok: true, status: 200,
    headers: new Headers({'content-type': 'application/json'}),
    text: async () => JSON.stringify(body),
    json: async () => body,
  };
};
globalThis.URL.createObjectURL = () => 'blob:synthetic';
globalThis.URL.revokeObjectURL = () => {};

const host = document.createElement('div');
document.body.appendChild(host);
await f.fixListPage(host, 'rota-42', {
  step: 'submit',
  checks: () => {},
  planning: {group_id: 'g1', group_version_id: 'gv-7', groups: []},
  read: async () => sampleList,
  downloadExport: async (path) => {
    downloaded.push(path);
    return {blob: new Blob(['csv']), filename: 'rota-diagnostics.xlsx', contentType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'};
  },
});

const exportBtn = host.querySelector('[data-export-diagnostics]');
out.hasExportBtn = !!exportBtn;
out.exportBtnHasInlineStyle = !!(exportBtn && exportBtn.attrs.style);
out.exportBtnClass = exportBtn ? exportBtn.attrs.class : null;
out.exportBtnHasPopup = exportBtn ? exportBtn.attrs['aria-haspopup'] : null;

// Open export menu via shared dom.ts menu() and click Excel (.xlsx).
exportBtn.click();
const menuEl = document.body.all().find(n => n.attrs.role === 'menu');
out.hasMenuRole = !!menuEl;
const menuItems = document.body.all().filter(n => n.attrs['data-export-format']);
out.formats = menuItems.map(n => n.attrs['data-export-format']);
out.menuHasInlineStyle = menuItems.some(n => !!n.attrs.style);
const xlsxItem = menuItems.find(n => n.attrs['data-export-format'] === 'xlsx');
xlsxItem.click();
await new Promise(resolve => setTimeout(resolve, 10));
out.downloaded = downloaded;

console.log(JSON.stringify(out));
process.exit(0);
"""
    )
    done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["defaultPath"] == "/api/workspaces/rota-1/fix-list/export?format=csv"
    assert out["filteredPath"] == (
        "/api/workspaces/rota-1/fix-list/export?format=xlsx&group_version_id=gv-9"
        "&level=must&remediation_type=configuration&sort=new&revision=7&fingerprint=fp-abc"
    )
    assert out["hasExportBtn"] is True
    assert out["exportBtnHasInlineStyle"] is False
    assert out["exportBtnClass"] == "button secondary"
    assert out["exportBtnHasPopup"] == "menu"
    assert out["hasMenuRole"] is True
    assert out["formats"] == list(s.DIAGNOSTICS_EXPORT_FORMATS)
    assert out["menuHasInlineStyle"] is False
    assert out["downloaded"] == [
        "/api/workspaces/rota-42/fix-list/export?format=xlsx&group_version_id=gv-7&revision=3&fingerprint=fp-42"
    ]


def _export_audit_events(engine):
    with transaction(engine) as db:
        return list(db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "schedule.export").order_by(m.AuditEvent.seq)
        ))


def test_diagnostics_exports_write_safe_audit_entries_and_refusals_write_none(h, monkeypatch):
    """Every format of both diagnostics export routes writes exactly one schedule.export audit event containing safe
    metadata only (no names or finding texts, and target omitted on private drafts). Refusals (401/403/404/409/429)
    write zero audit entries."""
    from .test_export_role_format_matrix import _ensure_print_asset_url
    _ensure_print_asset_url(monkeypatch)
    secret_person = "Synthetic Secret Audit Person"
    secret_finding = "SECRET-FINDING-TEXT-NEVER-IN-AUDIT"
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed["people"][0]).display_name = secret_person
    h.policy({
        "kind": "block_quota", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "metric": "duties", "comparison": "minimum", "amount": 5,
    }, {"person_id": h.seed["people"][0]}, severity="advisory")
    shared = h.shift(h.workspace("Synthetic shared audit rota"), people=[h.seed["people"][0]])["workspace"]
    pub_id = h.publish(shared)["publication_id"]
    private = h.command("coordinator", "workspace.create", {
        "name": "Synthetic private audit rota", "starts_on": "2026-10-11", "ends_on": "2026-10-18",
        "purpose": "sandbox", "visibility": "private",
    })["workspace"]
    other_coord = identity(h, "coord_audit_other", ["coordinator"])
    assert other_coord

    # Inject a finding with a distinctive text into the shared draft check so we can assert it never reaches audit logs.
    with transaction(h.app.state.engine, write=True) as db:
        ws = db.get(m.Workspace, shared["id"])
        ws.validation = {
            **(ws.validation or {}),
            "findings": [{
                "code": "MAX_DUTIES", "severity": "warning", "message": secret_finding,
                "person_id": h.seed["people"][0], "rule_id": "rule-audit-1", "shift_id": None,
            }],
        }

    # 1. Shared draft: every format writes exactly one audit entry with safe metadata only.
    for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
        before = len(_export_audit_events(h.app.state.engine))
        r = h.client("coordinator").get(
            f"/api/workspaces/{shared['id']}/fix-list/export",
            params={"format": fmt, "level": "must", "sort": "new"},
        )
        assert r.status_code == 200, (fmt, r.text)
        events = _export_audit_events(h.app.state.engine)
        assert len(events) == before + 1
        ev = events[-1]
        assert ev.action == "schedule.export"
        assert ev.target_id == shared["id"]
        assert ev.detail["format"] == fmt
        assert ev.detail["personal"] is False
        assert ev.detail["target_scope"] == "department"
        if fmt == "csv":
            assert ev.detail["row_count"] == len(_parse_diagnostics_csv(r.content)[1])
        assert ev.detail["filters"] == {"level": "must", "sort": "new"}
        blob = json.dumps({"reason": ev.reason, "detail": ev.detail})
        assert secret_person not in blob and secret_finding not in blob

    # 2. Private draft: every format writes exactly one audit entry with target omitted and private detail.
    for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
        before = len(_export_audit_events(h.app.state.engine))
        r = h.client("coordinator").get(f"/api/workspaces/{private['id']}/fix-list/export", params={"format": fmt})
        assert r.status_code == 200, (fmt, r.text)
        events = _export_audit_events(h.app.state.engine)
        assert len(events) == before + 1
        ev = events[-1]
        assert ev.action == "schedule.export"
        assert ev.target_id is None
        assert ev.reason == "Private draft operation"
        assert ev.detail == {"private": True}

    # 3. Published diagnostics: every format writes one audit entry for team (personal=False) and staff (personal=True).
    for role, expected_personal in (("coordinator", False), ("staff", True)):
        for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
            before = len(_export_audit_events(h.app.state.engine))
            r = h.client(role).get(f"/api/reports/{pub_id}", params={"format": f"diagnostics_{fmt}", "level": "could"})
            assert r.status_code == 200, (role, fmt, r.text)
            events = _export_audit_events(h.app.state.engine)
            assert len(events) == before + 1
            ev = events[-1]
            assert ev.action == "schedule.export"
            assert ev.target_id == pub_id
            assert ev.detail["format"] == fmt
            assert ev.detail["personal"] is expected_personal
            assert ev.detail["target_scope"] == ("personal" if expected_personal else "department")
            assert ev.detail["filters"] == {"level": "could"}
            blob = json.dumps({"reason": ev.reason, "detail": ev.detail})
            assert secret_person not in blob and secret_finding not in blob

    # 4. Refusals (403, 404, 409, 429) on both routes write ZERO audit entries.
    before_refusals = len(_export_audit_events(h.app.state.engine))
    assert h.client("staff").get(f"/api/workspaces/{shared['id']}/fix-list/export?format=csv").status_code == 403
    assert h.client("staff").get(
        f"/api/reports/{pub_id}", params={"format": "diagnostics_csv", "person_id": h.seed["people"][1]}
    ).status_code == 403
    assert h.client("coord_audit_other").get(f"/api/workspaces/{private['id']}/fix-list/export?format=csv").status_code == 404
    assert h.client("coordinator").get("/api/workspaces/00000000-0000-0000-0000-000000000000/fix-list/export").status_code == 404
    assert h.client("coordinator").get("/api/reports/00000000-0000-0000-0000-000000000000?format=diagnostics_csv").status_code == 404
    assert h.client("coordinator").get(
        f"/api/workspaces/{shared['id']}/fix-list/export", params={"format": "csv", "revision": 999999}
    ).status_code == 409
    assert h.client("coordinator").get(
        f"/api/workspaces/{shared['id']}/fix-list/export", params={"format": "csv", "fingerprint": "wrong-fp"}
    ).status_code == 409

    def _rate_limited(*_args, **_kwargs):
        raise Problem(429, "RATE_LIMITED", "Too many reports or exports in a short time")

    monkeypatch.setattr(api_main, "enforce", _rate_limited)
    assert h.client("coordinator").get(f"/api/workspaces/{shared['id']}/fix-list/export?format=csv").status_code == 429
    assert h.client("coordinator").get(f"/api/reports/{pub_id}?format=diagnostics_csv").status_code == 429
    assert len(_export_audit_events(h.app.state.engine)) == before_refusals


def test_signed_out_diagnostics_exports_return_401_and_write_zero_audits(h):
    """Unauthenticated requests to every format of both diagnostics export routes return 401 and leave zero audits."""
    workspace = h.shift(h.workspace("Synthetic anon export rota"), people=[h.seed["people"][0]])["workspace"]
    pub_id = h.publish(workspace)["publication_id"]
    before = len(_export_audit_events(h.app.state.engine))
    with TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin}) as anon:
        for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
            assert anon.get(f"/api/workspaces/{workspace['id']}/fix-list/export", params={"format": fmt}).status_code == 401
            assert anon.get(f"/api/reports/{pub_id}", params={"format": f"diagnostics_{fmt}"}).status_code == 401
    assert len(_export_audit_events(h.app.state.engine)) == before


@pytest.mark.postgres
def test_postgres_restricted_rls_role_blocks_cross_organisation_diagnostics_export(pg, runtime):
    """Under PostgreSQL's production-shaped non-owner NOBYPASSRLS runtime role, another organisation cannot export
    another tenant's rota diagnostics or read its workspace/publication rows."""
    owner = pg.app.state.engine
    with transaction(owner, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    runtime.seed["identities"].update(other["identities"])
    workspace = runtime.shift(runtime.workspace("Synthetic PG RLS diagnostics"), people=[runtime.seed["people"][0]])["workspace"]
    pub_id = runtime.publish(workspace)["publication_id"]

    # Own organisation coordinator exports both routes under the restricted runtime role.
    assert runtime.client("coordinator").get(f"/api/workspaces/{workspace['id']}/fix-list/export?format=csv").status_code == 200
    assert runtime.client("coordinator").get(f"/api/reports/{pub_id}?format=diagnostics_csv").status_code == 200

    before = len(_export_audit_events(owner))
    other_client = runtime.client(OTHER + "coordinator")
    for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
        assert other_client.get(f"/api/workspaces/{workspace['id']}/fix-list/export", params={"format": fmt}).status_code == 404
        assert other_client.get(f"/api/reports/{pub_id}", params={"format": f"diagnostics_{fmt}"}).status_code == 404
    assert len(_export_audit_events(owner)) == before

    with transaction(runtime.app.state.engine) as db:
        assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
        bind_organisation(db, other["organisation_id"])
        assert db.scalar(select(m.Workspace.id).where(
            m.Workspace.id == workspace["id"], m.Workspace.department_id == other["department_id"])) is None
        assert db.scalar(select(m.Publication.id).where(
            m.Publication.id == pub_id, m.Publication.department_id == other["department_id"])) is None


def test_diagnostics_export_statement_count_is_constant_at_60_and_500_causes(h, monkeypatch):
    """Exporting 60 causes vs 500 causes executes the exact same number of SQL statements (zero N+1)."""
    w60 = h.workspace("Synthetic query count 60")["id"]
    w500 = h.workspace("Synthetic query count 500")["id"]
    checks = {}
    for wid, size in ((w60, 60), (w500, 500)):
        base_check = _synthetic_check(size)
        base_causes = rota_summary(base_check)["fix_list"]["causes"]
        previous_ids = [c["id"] for i, c in enumerate(base_causes) if i % 5 != 0]
        checks[wid] = {**base_check, "fix_list_state": {"previous_ids": previous_ids}, **summary_service.NO_CHECK_JOB}
    monkeypatch.setattr(summary_service, "summary_check", lambda db, w, **_: (
        f"synthetic-qc-{w.id}", checks[w.id], [], "2026-10-01T08:00:00+00:00"))

    monkeypatch.setattr(clock, "_offset", clock._offset)
    at = clock.now().replace(second=58, microsecond=0) + timedelta(minutes=2)
    clock.pin_clock(at)
    client = h.client("coordinator")
    # Warm up session/rate-limit once so both measured runs start in identical state.
    assert client.get(f"/api/workspaces/{w60}/fix-list/export?format=csv").status_code == 200
    # Cross both a clock-minute rate-limit window and the 60s session-activity threshold
    # between warm-up and the first counted call; once_a_minute must absorb both writes.
    clock.pin_clock(at + timedelta(seconds=65))

    counts = {}
    for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
        for label, wid in ((60, w60), (500, w500)):
            statements = []
            record = lambda _conn, _cur, stmt, *_: statements.append(stmt)
            once_a_minute.listen(h.app.state.engine, record)
            try:
                resp = client.get(f"/api/workspaces/{wid}/fix-list/export", params={"format": fmt})
            finally:
                once_a_minute.remove(h.app.state.engine, record)
            assert resp.status_code == 200, (fmt, label, resp.text)
            assert int(resp.headers["x-diagnostics-total-causes"]) == label
            counts[(fmt, label)] = len(statements)

    for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
        assert counts[(fmt, 60)] == counts[(fmt, 500)] > 0, counts
