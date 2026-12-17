"""Exact ROLE_NAMES x export format status and person-scope matrix."""
import csv
from io import BytesIO, StringIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from apps.api.auth import effective_roles
from packages.contracts.schemas import PERMISSIONS, ROLE_NAMES, SCHEDULE_EXPORT_PATH
from packages.web_assets import WEB
from .governance_support import identity

REPORT_FORMATS = ("json", "csv", "assignments", "quotas", "ics", "print")
CALLER_NAME = "Synthetic Caller"
COLLEAGUE_NAME = "Synthetic Colleague"


def _seed_published_pair(h):
    """Seed distinct synthetic people with separate published duties and a block quota."""
    people = h.get("admin", "/api/catalogues?include=people")["people"]
    caller_row = next(p for p in people if p["id"] == h.seed["people"][0])
    colleague_row = next(p for p in people if p["id"] == h.seed["people"][1])
    caller = h.configure(
        "people",
        {"display_name": CALLER_NAME, "short_code": "CALLER"},
        caller_row["id"],
        caller_row["revision"],
    )["record"]
    colleague = h.configure(
        "people",
        {"display_name": COLLEAGUE_NAME, "short_code": "PEER"},
        colleague_row["id"],
        colleague_row["revision"],
    )["record"]
    refreshed = h.get("admin", "/api/catalogues?include=people")["people"]
    all_people = {p["id"]: p["display_name"] for p in refreshed}
    h.policy(
        {
            "kind": "block_quota",
            "starts_on": "2026-10-01",
            "ends_on": "2026-11-01",
            "metric": "duties",
            "comparison": "maximum",
            "amount": 5,
        },
        {},
        "mandatory",
    )
    workspace = h.workspace("Synthetic export matrix")
    workspace = h.shift(
        workspace,
        "2026-10-05T08:00:00+03:00",
        "2026-10-05T12:00:00+03:00",
        people=[caller["id"]],
    )["workspace"]
    workspace = h.shift(
        workspace,
        "2026-10-06T08:00:00+03:00",
        "2026-10-06T12:00:00+03:00",
        people=[colleague["id"]],
    )["workspace"]
    shifts = h.detail(workspace)["shifts"]
    caller_shift = next(sh for sh in shifts if [p["person_id"] for p in sh["participants"]] == [caller["id"]])
    colleague_shift = next(sh for sh in shifts if [p["person_id"] for p in sh["participants"]] == [colleague["id"]])
    pub_id = h.publish(workspace)["publication_id"]
    pub = h.get("coordinator", f"/api/publications/{pub_id}")["publication"]
    source = {
        "kind": "published",
        "id": pub_id,
        "sequence": pub["sequence"],
        "current": pub["current"],
        "in_force_until": pub["effective_until"] or pub["ends_on"],
    }
    return {
        "pub_id": pub_id,
        "source": source,
        "caller_id": caller["id"],
        "colleague_id": colleague["id"],
        "caller_shift_id": caller_shift["id"],
        "colleague_shift_id": colleague_shift["id"],
        "all_people": all_people,
    }


def _ensure_print_asset_url(monkeypatch) -> None:
    if not (WEB / "index.html").exists():
        monkeypatch.setattr("apps.api.main.asset_url", lambda name, *_: f"/assets/{name}")


def _assert_no_tokens(text: str, tokens: tuple[str, ...], context: str) -> None:
    for token in tokens:
        assert token not in text, f"Unexpected token {token!r} leaked in {context}"


def _parse_csv_rows(text: str, *, skip_preamble: bool = False) -> list[dict[str, str]]:
    lines = text.removeprefix("\ufeff").splitlines()
    if skip_preamble:
        lines = lines[1:]
    return list(csv.DictReader(StringIO("\n".join(lines))))


def _parse_xlsx_rows(content: bytes) -> list[dict[str, str]]:
    with ZipFile(BytesIO(content)) as workbook:
        assert workbook.testzip() is None
        sheets = ET.fromstring(workbook.read("xl/workbook.xml")).findall(".//{*}sheet")
        links = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
        paths = {link.attrib["Id"]: "xl/" + link.attrib["Target"] for link in links}
        all_rows = []
        for sheet in sheets:
            rel_id = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
            root = ET.fromstring(workbook.read(paths[rel_id]))
            rows = []
            for row in root.findall(".//{*}row"):
                values = []
                for cell in row:
                    if cell.attrib.get("t") == "inlineStr":
                        values.append(cell.find("{*}is/{*}t").text or "")
                    else:
                        values.append(cell.find("{*}v").text or "")
                rows.append(values)
            all_rows.extend(dict(zip(rows[0], cells)) for cells in rows[1:])
        return all_rows


def _assert_report_scope(fmt: str, response, ctx: dict, scope: str, label: str) -> None:
    caller_tokens = (ctx["caller_id"], CALLER_NAME, ctx["caller_shift_id"])
    colleague_tokens = (ctx["colleague_id"], COLLEAGUE_NAME, ctx["colleague_shift_id"])
    if scope == "caller":
        _assert_no_tokens(response.text, colleague_tokens, label)
        expected_summary_ids = {ctx["caller_id"]}
        expected_assigned_ids = {ctx["caller_id"]}
    elif scope == "colleague":
        _assert_no_tokens(response.text, caller_tokens, label)
        expected_summary_ids = {ctx["colleague_id"]}
        expected_assigned_ids = {ctx["colleague_id"]}
    elif scope == "team":
        expected_summary_ids = set(ctx["all_people"])
        expected_assigned_ids = {ctx["caller_id"], ctx["colleague_id"]}
    else:
        raise AssertionError(f"Unhandled scope: {scope}")

    expected_summary_names = {ctx["all_people"][pid] for pid in expected_summary_ids}
    expected_assigned_names = {ctx["all_people"][pid] for pid in expected_assigned_ids}
    expected_shifts = {
        *(ctx["caller_shift_id"] for pid in expected_assigned_ids if pid == ctx["caller_id"]),
        *(ctx["colleague_shift_id"] for pid in expected_assigned_ids if pid == ctx["colleague_id"]),
    }

    if fmt == "json":
        data = response.json()
        assert {row["person_id"] for row in data["rows"]} == expected_assigned_ids, label
        assert {row["person_id"] for row in data["quotas"]["rows"]} == expected_summary_ids, label
        expected_filter = None if scope == "team" else next(iter(expected_assigned_ids))
        assert data["filters"]["person_id"] == expected_filter, label
    elif fmt == "csv":
        assert response.headers["content-type"].startswith("text/csv"), label
        rows = _parse_csv_rows(response.text, skip_preamble=True)
        assert {row["person_id"] for row in rows} == expected_assigned_ids, label
        assert {row["person"] for row in rows} == expected_assigned_names, label
    elif fmt == "assignments":
        assert response.headers["content-type"].startswith("text/csv"), label
        rows = _parse_csv_rows(response.text)
        assert {row["shift_id"] for row in rows} == expected_shifts, label
        assert {row["person"] for row in rows} == expected_assigned_names, label
    elif fmt == "quotas":
        assert response.headers["content-type"].startswith("text/csv"), label
        rows = _parse_csv_rows(response.text)
        assert {row["person_id"] for row in rows} == expected_summary_ids, label
        assert {row["display_name"] for row in rows} == expected_summary_names, label
    elif fmt == "ics":
        assert response.headers["content-type"].startswith("text/calendar"), label
        unfolded = response.text.replace("\r\n ", "")
        assert len(expected_assigned_ids) == 1, label
        pid = next(iter(expected_assigned_ids))
        shift_id = ctx["caller_shift_id"] if pid == ctx["caller_id"] else ctx["colleague_shift_id"]
        assert f"\r\nUID:{ctx['pub_id']}-{shift_id}-{pid}" in unfolded, label
    elif fmt == "print":
        assert response.headers["content-type"].startswith("text/html"), label
        for name in expected_assigned_names:
            assert name in response.text, label
    else:
        raise AssertionError(f"Unhandled report format: {fmt}")


def test_report_export_role_format_matrix(h, monkeypatch):
    """Every role in ROLE_NAMES x every report format gets exact HTTP status and person scope from publications.read_team."""
    _ensure_print_asset_url(monkeypatch)
    ctx = _seed_published_pair(h)
    all_tokens = (
        ctx["caller_id"],
        CALLER_NAME,
        ctx["caller_shift_id"],
        ctx["colleague_id"],
        COLLEAGUE_NAME,
        ctx["colleague_shift_id"],
    )

    for role in ROLE_NAMES:
        reader = f"export_report_{role}"
        identity(h, reader, [role], ctx["caller_id"])
        client = h.client(reader)

        roles = effective_roles({role})
        can_read_team = bool(roles & set(PERMISSIONS["publications.read_team"]))
        can_read_any = bool(roles & {"staff", *PERMISSIONS["publications.read_team"]})
        own_only = can_read_any and not can_read_team

        for fmt in REPORT_FORMATS:
            # 1. Default scope (no person_id query parameter).
            default_resp = client.get(f"/api/reports/{ctx['pub_id']}?format={fmt}")
            if not can_read_any:
                expected_status = 403
            elif fmt == "ics" and can_read_team:
                expected_status = 422
            else:
                expected_status = 200
            label = f"role={role} format={fmt} scope=default"
            assert default_resp.status_code == expected_status, f"{label}: {default_resp.text}"
            if expected_status == 200:
                _assert_report_scope(fmt, default_resp, ctx, "caller" if own_only else "team", label)
            else:
                _assert_no_tokens(default_resp.text, all_tokens, label)

            # 2. Explicit own person_id.
            own_resp = client.get(f"/api/reports/{ctx['pub_id']}?format={fmt}&person_id={ctx['caller_id']}")
            own_expected = 200 if can_read_any else 403
            own_label = f"role={role} format={fmt} scope=own"
            assert own_resp.status_code == own_expected, f"{own_label}: {own_resp.text}"
            if own_expected == 200:
                _assert_report_scope(fmt, own_resp, ctx, "caller", own_label)
            else:
                _assert_no_tokens(own_resp.text, all_tokens, own_label)

            # 3. Cross-person probe (colleague person_id).
            peer_resp = client.get(f"/api/reports/{ctx['pub_id']}?format={fmt}&person_id={ctx['colleague_id']}")
            peer_expected = 200 if can_read_team else 403
            peer_label = f"role={role} format={fmt} scope=colleague"
            assert peer_resp.status_code == peer_expected, f"{peer_label}: {peer_resp.text}"
            if peer_expected == 200:
                _assert_report_scope(fmt, peer_resp, ctx, "colleague", peer_label)
            else:
                _assert_no_tokens(peer_resp.text, all_tokens, peer_label)


def test_schedule_export_role_format_matrix(h):
    """Every role in ROLE_NAMES x every schedule download format gets exact HTTP status and person scope."""
    ctx = _seed_published_pair(h)
    all_tokens = (
        ctx["caller_id"],
        CALLER_NAME,
        ctx["caller_shift_id"],
        ctx["colleague_id"],
        COLLEAGUE_NAME,
        ctx["colleague_shift_id"],
    )
    payloads = (
        ("csv", {"source": ctx["source"], "format": "csv", "grouping": "day"}),
        ("xlsx", {"source": ctx["source"], "format": "xlsx"}),
    )

    for role in ROLE_NAMES:
        reader = f"export_schedule_{role}"
        identity(h, reader, [role], ctx["caller_id"])
        client = h.client(reader)

        roles = effective_roles({role})
        can_read_team = bool(roles & set(PERMISSIONS["schedule.read_team"]))
        can_read_any = bool(roles & {"staff", *PERMISSIONS["schedule.read_team"]})
        own_only = can_read_any and not can_read_team

        for fmt, base_payload in payloads:
            # 1. Default scope (no person_id).
            default_resp = client.post(SCHEDULE_EXPORT_PATH, json=base_payload)
            expected_status = 200 if can_read_any else 403
            label = f"role={role} schedule_format={fmt} scope=default"
            assert default_resp.status_code == expected_status, f"{label}: {default_resp.text}"
            if expected_status == 200:
                rows = _parse_csv_rows(default_resp.text) if fmt == "csv" else _parse_xlsx_rows(default_resp.content)
                expected_shifts = {ctx["caller_shift_id"]} if own_only else {ctx["caller_shift_id"], ctx["colleague_shift_id"]}
                expected_names = {CALLER_NAME} if own_only else {CALLER_NAME, COLLEAGUE_NAME}
                assert {row["Session ID"] for row in rows} == expected_shifts, label
                assert {row["Person"] for row in rows} == expected_names, label
            else:
                _assert_no_tokens(default_resp.text, all_tokens, label)

            # 2. Cross-person probe (colleague person_id).
            peer_resp = client.post(SCHEDULE_EXPORT_PATH, json={**base_payload, "person_id": ctx["colleague_id"]})
            peer_expected = 200 if can_read_team else 403
            peer_label = f"role={role} schedule_format={fmt} scope=colleague"
            assert peer_resp.status_code == peer_expected, f"{peer_label}: {peer_resp.text}"
            if peer_expected == 200:
                rows = _parse_csv_rows(peer_resp.text) if fmt == "csv" else _parse_xlsx_rows(peer_resp.content)
                assert {row["Session ID"] for row in rows} == {ctx["colleague_shift_id"]}, peer_label
                assert {row["Person"] for row in rows} == {COLLEAGUE_NAME}, peer_label
            else:
                _assert_no_tokens(peer_resp.text, all_tokens, peer_label)


def test_unlinked_staff_cannot_export_any_colleague_format(h, monkeypatch):
    """A staff account with no person binding never receives publication or schedule export data."""
    _ensure_print_asset_url(monkeypatch)
    ctx = _seed_published_pair(h)
    identity(h, "export_unlinked_staff", ["staff"])
    client = h.client("export_unlinked_staff")
    all_tokens = (
        ctx["caller_id"],
        CALLER_NAME,
        ctx["caller_shift_id"],
        ctx["colleague_id"],
        COLLEAGUE_NAME,
        ctx["colleague_shift_id"],
    )

    for fmt in REPORT_FORMATS:
        default_resp = client.get(f"/api/reports/{ctx['pub_id']}?format={fmt}")
        assert default_resp.status_code == 404, f"unlinked format={fmt} default: {default_resp.text}"
        _assert_no_tokens(default_resp.text, all_tokens, f"unlinked format={fmt} default")

        peer_resp = client.get(f"/api/reports/{ctx['pub_id']}?format={fmt}&person_id={ctx['colleague_id']}")
        assert peer_resp.status_code == 404, f"unlinked format={fmt} colleague: {peer_resp.text}"
        _assert_no_tokens(peer_resp.text, all_tokens, f"unlinked format={fmt} colleague")

    for payload in (
        {"source": ctx["source"], "format": "csv", "grouping": "day"},
        {"source": ctx["source"], "format": "xlsx"},
    ):
        resp = client.post(SCHEDULE_EXPORT_PATH, json=payload)
        assert resp.status_code == 403, f"unlinked schedule {payload['format']}: {resp.text}"
        _assert_no_tokens(resp.text, all_tokens, f"unlinked schedule {payload['format']}")
