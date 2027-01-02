"""The platform operator sets up, pauses and reactivates organisations. Two synthetic ones, the second not clinical."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
import json
import sys
from threading import Barrier
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, update

from apps.api import models as m
from apps.api.auth import digest
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.main import create_app
from apps.api.services import auth_configuration, platform_organisations
from apps.api.services.hierarchical_settings import upsert
from apps.worker.main import oldest_queued_job
from packages.contracts import schemas as s
from packages.domain.time import aware
from scripts import manage, system_command
from .clock_support import freeze_clock
from .test_accounts import PASSWORD, anonymous, sign_in, token_of
from .test_agent_oauth import enable, swap_token, tokens_for
from .test_agent_transport import call
from .test_billing_plans import PLAN, SELLER
from .test_hierarchical_settings import set_installation_timezone
from .test_monitor_events import EVENT, EVENTS, configure
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

PATH = "/api/platform/organisations"
REASON = "Synthetic platform change"
PAUSE_REASON = "Synthetic private pause note for dispatch"


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def platform(request, tmp_path):
    """The harness with a managed users file; on PostgreSQL the API runs as the production-shaped role."""
    h = request.getfixturevalue("h" if request.param == "sqlite" else "runtime")
    users = tmp_path / "users.yml"
    users.write_text(json.dumps({"users": {}}), encoding="utf-8")
    h.settings = replace(h.settings, identity_users_file=str(users))
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.users = users
    return h


def value(**changes):
    return {"id": str(uuid4()), "name": "Harbour Logistics (test)", "timezone": "Europe/Dublin", "week_start": 1,
            "department_name": "Night warehouse (test)", "reason": REASON,
            "first_admin": {"display_name": "Avery Quill (test)", "username": "avery.quill",
                            "email": "avery.quill@example.test"}, **changes}


def post(h, path="", body=None, role="operator", status=200):
    response = h.client(role).post(PATH + path, json=body or {"reason": REASON})
    assert response.status_code == status, response.text
    return response.json()


def refusal(h, *args, **options):
    return post(h, *args, **options)["error"]["code"]


def accept(h, link):
    reply = anonymous(h).post("/api/account-links/" + token_of({"one_time_link": link}), json={"password": PASSWORD})
    assert reply.status_code == 200, reply.text


@pytest.fixture
def owner_engine(platform, request):
    """Reads and prepares any organisation's rows; on PostgreSQL the application's own role sees one at a time."""
    if platform.app.state.engine.dialect.name == "postgresql":
        return request.getfixturevalue("pg").app.state.engine
    return platform.app.state.engine


@pytest.fixture
def harbour(platform):
    """The second organisation, set up through the platform, with its administrator signed in."""
    h, request = platform, value()
    made = post(h, body=request)
    accept(h, made["one_time_link"])
    client, status = sign_in(h, "avery.quill", PASSWORD)
    assert status == 200
    return h, request["id"], client


def listed(h):
    return {row["id"]: row for row in h.get("operator", PATH)["organisations"]}


@pytest.mark.unit
def test_first_department_timezone_contract_preserves_valid_choices_and_accepts_omission():
    request = value()
    assert s.PlatformOrganisationCreate.model_validate(request).timezone == "Europe/Dublin"
    del request["timezone"]
    omitted = s.PlatformOrganisationCreate.model_validate(request)
    assert omitted.timezone is None and omitted.model_dump() == request
    for invalid in (None, "", "Unknown/Zone", "../UTC", 42):
        with pytest.raises(ValueError, match="timezone"):
            s.PlatformOrganisationCreate.model_validate({**request, "timezone": invalid})


def test_creation_default_ignores_the_operators_tenant_and_uses_utc_without_configuration(platform, monkeypatch):
    h, request = platform, value()
    monkeypatch.delenv("ROTA_DEFAULT_TIMEZONE", raising=False)
    org = h.seed["organisation_id"]
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, org)
        upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
               setting_key="default_timezone", value="Pacific/Kiritimati", state="override")
    assert h.get("operator", "/api/me")["organisation"]["timezone"] == "Etc/GMT-2"
    assert h.get("operator", PATH)["creation_timezone"] == {"value": "UTC", "locked": False}
    del request["timezone"]
    assert post(h, body=request)["organisation"]["timezone"] == "UTC"
    assert listed(h)[org]["timezone"] == "Etc/GMT-2"


def test_creation_rechecks_the_lock_and_replays_the_original_result_after_reset(platform, monkeypatch):
    h, request = platform, value()
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "Etc/GMT+11")
    set_installation_timezone(h, "Pacific/Kiritimati")
    assert h.get("operator", PATH)["creation_timezone"] == {"value": "Pacific/Kiritimati", "locked": False}
    set_installation_timezone(h, "Pacific/Kiritimati", "locked")
    assert h.get("operator", PATH)["creation_timezone"] == {"value": "Pacific/Kiritimati", "locked": True}
    before = h.users.read_bytes()
    assert refusal(h, body=request, status=409) == "SETTING_LOCKED"
    assert h.users.read_bytes() == before and request["id"] not in listed(h)
    del request["timezone"]
    first = post(h, body=request)
    assert first["organisation"]["timezone"] == "Pacific/Kiritimati"
    set_installation_timezone(h, None, "inherit")
    assert h.get("operator", PATH)["creation_timezone"] == {"value": "Etc/GMT+11", "locked": False}
    set_installation_timezone(h, "UTC", "locked")
    again = post(h, body=request)
    assert again["organisation"] == first["organisation"] and again["one_time_link"] is None
    assert listed(h)[request["id"]]["timezone"] == "Pacific/Kiritimati"


def test_creation_refuses_invalid_installation_values_before_writing(platform, monkeypatch):
    h, request = platform, value()
    del request["timezone"]
    before = h.users.read_bytes()
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "Invalid/Zone")
    assert h.get("operator", PATH, status=422)["error"]["code"] == "SETTING_VALUE_INVALID"
    assert refusal(h, body=request, status=422) == "SETTING_VALUE_INVALID"
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "UTC")
    assert request["id"] not in listed(h) and h.users.read_bytes() == before


def test_an_invalid_stored_default_cannot_be_masked_by_an_explicit_zone(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.InstallationSetting(setting_key="default_timezone", state="locked", value="Invalid/Zone"))
    assert h.get("operator", PATH, status=422)["error"]["code"] == "SETTING_VALUE_INVALID"
    assert refusal(h, body=value(), status=422) == "SETTING_VALUE_INVALID"
    assert h.get("admin", PATH, status=403)["error"]["code"] == "FORBIDDEN"


def test_a_new_organisation_is_ready_for_its_invited_administrator(harbour):
    h, organisation, client = harbour
    me = client.get("/api/me").json()
    assert me["organisation"]["id"] == organisation and me["organisation"]["timezone"] == "Europe/Dublin"
    assert {"admin", s.INSTALLATION_ADMIN_ROLE} <= set(me["roles"]) and "operator" not in me["roles"]
    assert client.get("/api/access").status_code == 200
    row = listed(h)[organisation]
    assert (row["name"], row["departments"], row["sign_ins"], row["own"], row["paused_at"]) == (
        "Harbour Logistics (test)", 1, 1, False, None)
    assert row["paused_reason"] is None
    assert row["last_sign_in_at"] and row["first_admin"]["accepted_at"] and "email" not in row["first_admin"]
    assert listed(h)[h.seed["organisation_id"]]["own"] is True
    # The administrator starts with leave types and sees nobody from the first organisation.
    assert client.get("/api/catalogues").json()["leave_types"]
    text = client.get("/api/access").text + client.get("/api/directory").text
    assert h.seed["organisation_id"] not in text and "Fictional" not in text


def test_platform_list_is_cursor_paged_and_hides_administrator_identity(harbour):
    h, organisation, _ = harbour
    first = h.client("operator").get(PATH, params={"limit": 1})
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["organisations"]) == 1 and page["next_cursor"]
    second = h.client("operator").get(PATH, params={"limit": 1, "cursor": page["next_cursor"]})
    assert second.status_code == 200, second.text
    assert {row["id"] for row in page["organisations"]}.isdisjoint(
        {row["id"] for row in second.json()["organisations"]})
    searched = h.client("operator").get(PATH, params={"search": "harbour", "limit": 1}).json()
    row = next(row for row in searched["organisations"] if row["id"] == organisation)
    assert set(row["first_admin"]) == {"reference", "accepted_at", "invite_expires_at"}
    assert organisation not in row["first_admin"]["reference"]
    detail = h.client("operator").get(f"{PATH}/{organisation}").json()
    assert all(event["actor"] is None for event in detail["events"])


@pytest.mark.parametrize("path, collection, cursor, next_cursor", [
    (PATH, "organisations", "cursor", "next_cursor"),
    ("/api/feature-rollouts", "organisations", "organisation_cursor", "organisations_next_cursor"),
    (PATH + "/{organisation}/support", "departments", "department_cursor", "departments_next_cursor"),
])
def test_selector_pages_use_the_database_order_for_non_ascii_names(
        harbour, owner_engine, path, collection, cursor, next_cursor):
    h, organisation, _ = harbour
    # The first page exposes Python casefold vs SQL lower. The second must fit a full-length Unicode name.
    names = ["Cursor Straße A", "Cursor Straße B" + "界" * 145, "Cursor Straße C"]
    with transaction(owner_engine, write=True) as db:
        if collection == "departments":
            db.add_all(m.Department(organisation_id=organisation, name=name) for name in names)
        else:
            db.add_all(m.Organisation(name=name) for name in names)

    params = {"search": "Cursor", "limit": 1}
    for index, name in enumerate(names):
        response = h.client("operator").get(path.format(organisation=organisation), params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        assert [row["name"] for row in page[collection]] == [name]
        assert bool(page[next_cursor]) == (index < len(names) - 1)
        params[cursor] = page[next_cursor]
        if index == 0:
            changed = h.client("operator").get(path.format(organisation=organisation), params={**params, "search": "Other"})
            assert changed.status_code == 422 and changed.json()["error"]["code"] == "INVALID_CURSOR"


def test_every_step_is_audited_where_its_own_auditor_reads_it(harbour):
    h, organisation, client = harbour
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=client.get("/api/me").json()["identity_id"], role="auditor", starts_on=date(2020, 1, 1),
                             department_id=client.get("/api/me").json()["department"]["id"]))
    post(h, f"/{organisation}/pause", {"reason": PAUSE_REASON})
    post(h, f"/{organisation}/reactivate")
    seen = client.get("/api/audit").json()["events"]
    actions = {row["action"]: row for row in seen}
    assert {"organisation.create", "organisation.pause", "organisation.reactivate", "account.invite"} <= set(actions)
    assert actions["organisation.create"]["reason"] == REASON
    assert actions["organisation.pause"]["reason"] == PAUSE_REASON
    assert actions["organisation.reactivate"]["reason"] == REASON
    assert not any(row["action"].startswith("organisation.") for row in h.get("auditor", "/api/audit")["events"])
    detail = h.get("operator", f"{PATH}/{organisation}")
    assert [row["action"] for row in detail["events"]] == [
        "organisation.reactivate", "organisation.pause", "organisation.create"]
    assert all(row["reason"] is None and row["actor"] is None for row in detail["events"])
    assert PAUSE_REASON not in json.dumps(detail) and REASON not in json.dumps(detail)


def test_platform_audit_keeps_the_operator_and_the_destination_department(platform, owner_engine):
    h, request = platform, value()
    org = request["id"]
    operator = h.client("operator")
    headers = {"user-agent": "SyntheticOperator", "x-forwarded-for": "192.0.2.5", "x-request-id": "forged"}

    def change(path, body, trace):
        reply = operator.post(PATH + path, json=body, headers={**headers, "x-trace-id": trace})
        assert reply.status_code == 200, reply.text
        return reply

    created = change("", request, "create")
    assert post(h, body=request)["one_time_link"] is None
    resent = change(f"/{org}/invitation", {"reason": REASON}, "resend")
    paused = change(f"/{org}/pause", {"reason": REASON, "billed": True}, "pause")
    assert refusal(h, f"/{org}/pause", status=409) == "ORGANISATION_STATE"
    resumed = change(f"/{org}/reactivate", {"reason": REASON}, "reactivate")
    with transaction(owner_engine) as db:
        department = db.scalars(select(m.Department.id).where(m.Department.organisation_id == org)).one()
        link = db.scalars(select(m.AccountLink).where(
            m.AccountLink.token_hash == digest(token_of(resent.json())))).one()
        expected = {
            "organisation.create": (created, "create", "organisation", org),
            "account.invite": (created, "create", "account", link.identity_id),
            "account.resend": (resent, "resend", "account", link.identity_id),
            "organisation.pause": (paused, "pause", "organisation", org),
            "organisation.reactivate": (resumed, "reactivate", "organisation", org),
        }
        events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.in_(list(expected)))).all()
        assert sorted(event.action for event in events) == sorted(expected)
        for event in events:
            reply, trace, kind, target = expected[event.action]
            assert (event.organisation_id, event.department_id, event.actor_id) == (
                org, department, h.seed["identities"]["operator"])
            assert (event.target_type, event.target_id, event.reason) == (kind, target, REASON)
            assert (event.outcome, event.schema_version) == ("success", 1)
            assert event.request_id == event.correlation_id == reply.headers["x-correlation-id"] != "forged"
            assert (event.trace_id, event.ip_address, event.user_agent) == (trace, "testclient", "SyntheticOperator")
            assert event.support_grant_id is event.impersonator_id is None
            assert event.before_summary is event.after_summary is None
            assert event.detail["platform"] is True
        details = {event.action: event.detail for event in events}
        label = {"platform": True, "target_label": request["name"]}
        assert details["organisation.create"] == {**label, "first_admin_identity_id": link.identity_id}
        assert details["organisation.pause"] == details["organisation.reactivate"] == label
        assert details["account.resend"] == {"platform": True, "link_id": link.id}
        evidence = json.dumps(details)
        assert all(token_of(reply.json()) not in evidence for reply in (created, resent))
        assert request["first_admin"]["email"] not in evidence


def test_a_repeated_request_makes_one_organisation_and_no_second_link(platform):
    h, request = platform, value()
    set_installation_timezone(h, "Etc/GMT-11")
    first = post(h, body=request)
    assert first["organisation"]["timezone"] == request["timezone"]
    set_installation_timezone(h, "UTC", "locked")
    again = post(h, body=request)
    assert first["one_time_link"] and again["one_time_link"] is None
    assert first["organisation"]["sign_ins"] == 0 and first["organisation"]["last_sign_in_at"] is None
    assert again["organisation"] == first["organisation"]
    assert h.get("operator", PATH)["total"] == 2
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Identity).where(m.Identity.subject == "avery.quill")) == 1
        assert first["one_time_link"].rsplit("/", 1)[1] not in json.dumps([e.detail for e in db.scalars(select(m.AuditEvent))])
    assert refusal(h, body={**request, "name": "Something else (test)"}, status=409) == "ORGANISATION_EXISTS"


@pytest.mark.parametrize("change,status,code", [
    ({"name": " harbour LOGISTICS (test) "}, 409, "ORGANISATION_NAME_TAKEN"),
    ({"name": "Another (test)"}, 409, "USERNAME_TAKEN"),
    ({"timezone": "Mars/Olympus"}, 422, "SCHEMA_INVALID"),
    ({"name": "   "}, 422, "SCHEMA_INVALID"),
])
def test_a_refused_request_leaves_nothing_behind(platform, change, status, code):
    h = platform
    post(h, body=value())
    before = h.users.read_text(encoding="utf-8")
    assert refusal(h, body=value(**change), status=status) == code
    assert h.get("operator", PATH)["total"] == 2 and h.users.read_text(encoding="utf-8") == before


def test_a_new_invitation_replaces_the_earlier_link(platform):
    h, request = platform, value()
    first = post(h, body=request)["one_time_link"]
    second = post(h, f"/{request['id']}/invitation")["one_time_link"]
    assert first != second
    assert anonymous(h).get("/api/account-links/" + first.rsplit("/", 1)[1]).status_code == 404
    accept(h, second)
    assert "account.resend" in [row["action"] for row in h.get("operator", f"{PATH}/{request['id']}")["events"]]
    assert refusal(h, f"/{request['id']}/invitation", status=409)
    assert refusal(h, f"/{h.seed['organisation_id']}/invitation", status=409) == "NO_PLATFORM_INVITATION"


def test_pausing_stops_one_organisation_and_reactivating_restores_it(harbour, owner_engine):
    h, organisation, client = harbour
    receipt = post(h, f"/{organisation}/pause", {"reason": PAUSE_REASON, "billed": True})
    page = h.get("operator", PATH)
    detail = h.get("operator", f"{PATH}/{organisation}")
    paused = receipt["organisation"]
    listed_row = next(row for row in page["organisations"] if row["id"] == organisation)
    assert paused["id"] == organisation and paused["paused_at"]
    for row in (paused, listed_row, detail["organisation"]):
        assert row["paused_at"] == paused["paused_at"] and row["paused_reason"] is None
    assert PAUSE_REASON not in json.dumps([receipt, page, detail])
    assert detail["pause_billed"] is True
    with transaction(owner_engine) as db:
        assert db.get(m.Organisation, organisation).paused_reason == PAUSE_REASON
    refused = client.get("/api/me")
    assert (refused.status_code, refused.json()["error"]["code"]) == (401, "ORGANISATION_PAUSED")
    assert sign_in(h, "avery.quill", PASSWORD)[1] == 403
    assert h.client("staff").get("/api/me").status_code == 200
    assert refusal(h, f"/{organisation}/pause", status=409) == "ORGANISATION_STATE"
    reactivated = post(h, f"/{organisation}/reactivate")
    assert PAUSE_REASON not in json.dumps(reactivated) and REASON not in json.dumps(reactivated)
    active = reactivated["organisation"]
    assert active["paused_at"] is None and active["paused_reason"] is None
    with transaction(owner_engine) as db:
        assert db.get(m.Organisation, organisation).paused_reason is None
    assert client.get("/api/me").status_code == 200  # the same session, still signed in
    assert sign_in(h, "avery.quill", PASSWORD)[1] == 200
    assert refusal(h, f"/{organisation}/reactivate", status=409) == "ORGANISATION_STATE"


@pytest.mark.parametrize("trial_days, activated, extended", [(10, False, True), (-1, False, False), (10, True, False)])
def test_reactivating_gives_back_the_days_a_running_trial_was_paused(harbour, owner_engine, trial_days, activated, extended):
    """A trial that had ended before the pause stays ended, and a paid plan keeps its dates."""
    h, organisation, _ = harbour
    post(h, f"/{organisation}/pause")
    with transaction(owner_engine, write=True) as db:
        row = db.get(m.Organisation, organisation)
        row.paused_at -= timedelta(days=5)
        paused_on = aware(row.paused_at).astimezone(ZoneInfo(row.timezone)).date()
        ends = paused_on + timedelta(days=trial_days)
        plan = m.BillingPlan(name="Synthetic plan", currency="SAR", interval="month", price_minor=50000,
                             limits={"people": None, "departments": None}, available=True)
        db.add(plan)
        db.flush()
        db.add(m.OrganisationSubscription(organisation_id=organisation, plan_id=plan.id, terms={}, trial_ends_on=ends,
                                          started_on=paused_on - timedelta(days=4), activated_on=paused_on if activated else None))
    post(h, f"/{organisation}/reactivate")
    with transaction(owner_engine) as db:
        row = db.scalar(select(m.OrganisationSubscription).where(m.OrganisationSubscription.organisation_id == organisation))
        assert (row.trial_ends_on, row.revision) == ((ends + timedelta(days=5), 2) if extended else (ends, 1))
        assert row.activated_on == (paused_on if activated else None)


@pytest.mark.parametrize("default, chosen, billed", [
    (False, None, False), (True, None, True), (True, False, False), (False, True, True)])
def test_paused_days_are_billed_as_chosen_for_the_pause_or_else_as_the_settings_say(harbour, owner_engine, default, chosen, billed):
    h, organisation, _ = harbour
    with transaction(owner_engine, write=True) as db:
        db.add(m.InvoiceSettings(**SELLER, bill_paused=default))
    detail = h.get("operator", f"{PATH}/{organisation}")
    assert detail["pause_billed"] is default, "what the form for the next pause starts with"
    post(h, f"/{organisation}/pause", {"reason": REASON, **({} if chosen is None else {"billed": chosen})})
    assert h.get("operator", f"{PATH}/{organisation}")["pause_billed"] is billed
    with transaction(owner_engine, write=True) as db:
        row = db.get(m.Organisation, organisation)
        row.paused_at -= timedelta(days=5)
        starts = aware(row.paused_at).astimezone(ZoneInfo(row.timezone)).date() - timedelta(days=1)
        plan = m.BillingPlan(name="Synthetic plan", currency="SAR", interval="month", price_minor=50000,
                             limits={"people": None, "departments": None}, available=True)
        db.add(plan)
        db.flush()
        db.add(m.OrganisationSubscription(organisation_id=organisation, plan_id=plan.id, started_on=starts, activated_on=starts,
                                          terms={**PLAN, "person_price_minor": 0}, agreement=1))
    post(h, f"/{organisation}/reactivate")
    with transaction(owner_engine) as db:
        issued = db.scalars(select(m.BillingInvoice).where(m.BillingInvoice.organisation_id == organisation)).all()
        # A billed pause leaves the invoice to the worker, as for any organisation.
        assert [[line["description"] for line in row.lines] for row in issued] == ([] if billed else [["Synthetic plan", "4 paused days"]])
        assert db.get(m.Organisation, organisation).pause_billed is None
        assert not any("billed" in json.dumps(event.detail) for event in db.scalars(select(m.AuditEvent))), "support reads these"
    assert h.get("operator", f"{PATH}/{organisation}")["pause_billed"] is default


def test_signing_out_during_a_pause_ends_the_session_for_good(harbour):
    h, organisation, client = harbour
    token = client.cookies["rota_session"]
    post(h, f"/{organisation}/pause")
    forged = client.post("/auth/logout", headers={"x-csrf-token": "not-this-session"})
    assert (forged.status_code, forged.json()["error"]["code"]) == (403, "CSRF_FAILED")
    assert client.post("/auth/logout").json()["signed_out"] is True
    assert not {"rota_session", "rota_csrf"} & set(client.cookies)
    post(h, f"/{organisation}/reactivate")
    kept = anonymous(h).get("/api/me", headers={"cookie": f"rota_session={token}"})
    assert (kept.status_code, kept.json()["error"]["code"]) == (401, "SESSION_EXPIRED")


def test_a_session_ended_before_the_pause_still_signs_out_during_it(harbour):
    h, organisation, client = harbour
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Session).where(m.Session.token_hash == digest(client.cookies["rota_session"])).values(revoked=True))
    post(h, f"/{organisation}/pause")
    assert client.post("/auth/logout", headers={"x-csrf-token": "not-this-session"}).status_code == 403
    assert client.post("/auth/logout").json()["signed_out"] is True
    assert not {"rota_session", "rota_csrf"} & set(client.cookies)


def second_operator(h, client):
    me = client.get("/api/me").json()
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=me["identity_id"], role="operator", starts_on=date(2020, 1, 1),
                             department_id=me["department"]["id"]))


def test_two_operators_cannot_pause_each_other(harbour, monkeypatch):
    h, organisation, client = harbour
    second_operator(h, client)
    ours, both_admitted, write = h.client("operator"), Barrier(2, timeout=30), platform_organisations.retry_write

    def together(*args, **options):
        both_admitted.wait()
        return write(*args, **options)
    monkeypatch.setattr(platform_organisations, "retry_write", together)
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda pair: pair[0].post(f"{PATH}/{pair[1]}/pause", json={"reason": REASON}),
                                ((ours, organisation), (client, h.seed["organisation_id"]))))
    assert sorted(row.status_code for row in answers) == [200, 401], [row.text for row in answers]
    refused = next(row for row in answers if row.status_code == 401)
    assert refused.json()["error"]["code"] == "ORGANISATION_PAUSED"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Organisation).where(m.Organisation.paused_at.is_not(None))) == 1


@pytest.mark.parametrize("step", ["", "/pause", "/reactivate", "/invitation"])
def test_a_change_waiting_its_turn_stops_when_the_operator_role_has_gone(harbour, monkeypatch, step):
    h, organisation, _ = harbour
    if step == "/reactivate":
        post(h, f"/{organisation}/pause")
    h.client("operator")
    write = platform_organisations.retry_write

    def after_revocation(*args, **options):
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.RoleBinding).where(m.RoleBinding.role == "operator").values(revoked=True))
        return write(*args, **options)

    def state():
        with transaction(h.app.state.engine) as db:
            return ([tuple(row) for row in db.execute(select(m.Organisation.id, m.Organisation.paused_at))],
                    db.scalar(select(func.count()).select_from(m.AuditEvent)))
    before = state()
    monkeypatch.setattr(platform_organisations, "retry_write", after_revocation)
    body = value(name="Second (test)") if step == "" else None
    assert refusal(h, f"/{organisation}{step}" if step else "", body, status=403) == "FORBIDDEN"
    assert state() == before


def test_the_host_reactivates_an_organisation_nobody_can_sign_in_to(harbour, owner_engine, monkeypatch, capsys):
    h, organisation, client = harbour
    post(h, f"/{organisation}/pause")
    url = h.settings.database_url

    def run(*options):
        monkeypatch.setattr(sys, "argv", ["manage.py", "reactivate-organisation", "--database-url", url, *options])
        manage.main()

    for options, message in (((), "requires --organisation"), (("--organisation", organisation), "Enter a valid reason"),
                             (("--organisation", "Nowhere (test)", "--reason", REASON), "No single organisation")):
        with pytest.raises(SystemExit):
            run(*options)
        assert message in capsys.readouterr().err
    assert client.get("/api/me").status_code == 401
    run("--organisation", "harbour logistics (TEST)", "--reason", REASON)
    assert client.get("/api/me").status_code == 200
    latest = h.get("operator", f"{PATH}/{organisation}")["events"][0]
    assert (latest["action"], latest["actor"], latest["reason"]) == ("organisation.reactivate", None, None)
    with pytest.raises(SystemExit):
        run("--organisation", organisation, "--reason", REASON)
    assert "already active" in capsys.readouterr().err
    department = client.get("/api/me").json()["department"]["id"]
    with transaction(owner_engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "organisation.reactivate")).one()
        actor = db.get(m.Identity, event.actor_id)
        assert actor.disabled and (actor.issuer, actor.subject) == (
            system_command.MAINTENANCE_ISSUER, system_command.MAINTENANCE_SUBJECT)
        assert (event.organisation_id, event.department_id) == (organisation, department)
        assert (event.target_type, event.target_id, event.reason) == ("organisation", organisation, REASON)
        assert (event.outcome, event.schema_version) == ("success", 1)
        assert event.detail == {"platform": True, "maintenance": True,
                                "target_label": db.get(m.Organisation, organisation).name}
        assert event.detail["maintenance"] is event.detail["platform"] is True
        assert event.correlation_id and event.request_id == event.trace_id == event.correlation_id
        assert event.ip_address is event.user_agent is event.impersonator_id is event.support_grant_id is None


def test_only_the_right_password_learns_that_an_organisation_is_paused(harbour):
    h, organisation, _ = harbour
    post(h, f"/{organisation}/pause")
    wrong = anonymous(h).post("/auth/login", json={"username": "avery.quill", "password": "Synthetic wrong password 1"})
    assert wrong.status_code == 401 and "paused" not in wrong.text.lower()


def test_the_operators_own_organisation_cannot_be_paused(platform):
    own = platform.seed["organisation_id"]
    assert refusal(platform, f"/{own}/pause", status=409) == "OWN_ORGANISATION"
    assert platform.client("staff").get("/api/me").status_code == 200


def pause_directly(h, paused=True):
    """The seeded organisation holds the operator, so the page cannot pause it; these reads only need the state."""
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Organisation).where(m.Organisation.id == h.seed["organisation_id"]).values(
            paused_at=m.now() if paused else None))


def test_calendar_links_wait_while_the_organisation_is_paused(platform):
    h = platform
    person = h.get("staff", "/api/me")["person_id"]
    made = h.command("staff", "calendar_feed.create", {"expected_feed_id": None, "expected_person_id": person})
    url = made["path"]
    assert anonymous(h).get(url).status_code == 200
    pause_directly(h)
    assert anonymous(h).get(url).status_code == 403
    pause_directly(h, False)
    assert anonymous(h).get(url).status_code == 200


def test_agents_are_refused_while_the_organisation_is_paused(h, tmp_path):
    enable(h, tmp_path)
    headers = {"Authorization": "Bearer " + tokens_for(h)["access_token"]}
    assert call(h, "find_colleague", headers=headers).status_code == 200
    pause_directly(h)
    refused = call(h, "find_colleague", headers=headers)
    assert refused.status_code == 403 and "ORGANISATION_PAUSED" in refused.text
    pause_directly(h, False)
    assert call(h, "find_colleague", headers=headers).status_code == 200


def test_an_agent_keeps_its_connection_through_a_pause(h, tmp_path):
    enable(h, tmp_path)
    refresh = tokens_for(h)["refresh_token"]
    pause_directly(h)
    waiting = swap_token(h, refresh=refresh)
    assert (waiting.status_code, waiting.json()) == (503, {"error": "temporarily_unavailable"})
    pause_directly(h, False)
    assert swap_token(h, refresh=refresh).status_code == 200


def test_monitor_events_are_refused_while_the_organisation_is_paused(platform):
    h, token = platform, configure(platform)

    def send():
        return anonymous(h).post(EVENTS, json=EVENT, headers={"authorization": "Bearer " + token})
    pause_directly(h)
    refused = send()
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "ORGANISATION_PAUSED")
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.MonitorIncident)) == 0
    pause_directly(h, False)
    assert send().status_code < 300


def test_an_administrator_of_a_paused_organisation_is_no_way_back_in(h):
    with transaction(h.app.state.engine, write=True) as db:
        auth_configuration.require_break_glass(db, h.settings)
    pause_directly(h)
    with transaction(h.app.state.engine) as db, pytest.raises(Problem) as refused:
        auth_configuration.require_break_glass(db, h.settings)
    assert refused.value.code == "BREAK_GLASS_REQUIRED"


def test_queued_work_waits_while_the_organisation_is_paused(platform):
    h, workspace = platform, platform.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(workspace_id=workspace["id"], department_id=h.seed["department_id"], requested_by=h.seed["identities"]["coordinator"],
                    kind="validation", status="queued", input_fingerprint="0" * 64, input_snapshot={})
        db.add(job); db.flush()
        queued = job.id
    assert oldest_queued_job(h.app.state.engine)["job_id"] == queued
    pause_directly(h)
    assert oldest_queued_job(h.app.state.engine)["job_id"] is None
    pause_directly(h, False)
    assert oldest_queued_job(h.app.state.engine)["job_id"] == queued


@pytest.mark.parametrize("role", sorted(set(s.ROLE_NAMES) - {"operator"}))
def test_no_other_role_reads_or_changes_organisations(h, role):
    if role not in h.seed["identities"] and role != s.INSTALLATION_ADMIN_ROLE:
        from .governance_support import identity
        identity(h, role, [role])
    client, own = h.client(role), h.seed["organisation_id"]
    answers = [client.get(PATH), client.get(f"{PATH}/{own}"), client.post(PATH, json=value()),
               *(client.post(f"{PATH}/{own}/{step}", json={"reason": REASON}) for step in ("pause", "reactivate", "invitation"))]
    assert {(row.status_code, row.json()["error"]["code"]) for row in answers} == {(403, "FORBIDDEN")}


def test_one_organisation_cannot_change_what_every_organisation_shares(harbour):
    h, _, client = harbour
    # The second organisation's administrator holds the installation role, but only for its own settings.
    status = client.get("/api/admin/branding").json()
    assert status["can_edit"] is False and status["editor_role"] == "operator"
    upload = client.post("/api/admin/branding/images", content=b"x", headers={"content-type": "image/png"})
    assert (upload.status_code, upload.json()["error"]["code"]) == (403, "FORBIDDEN")
    config = client.get("/api/admin/auth-config")
    assert (config.status_code, config.json()["error"]["code"]) == (403, "FORBIDDEN")
    assert "Every organisation here shares this setting" in config.json()["error"]["message"]


def test_the_only_organisation_keeps_its_shared_settings(h):
    assert h.client(s.INSTALLATION_ADMIN_ROLE).get("/api/admin/branding").json()["can_edit"] is True


def test_a_department_can_be_added_only_to_the_operators_own_organisation(harbour):
    from .test_department_create import name_test_administrators
    h, organisation, _ = harbour
    name_test_administrators(h)
    own = h.get("operator", f"{PATH}/{h.seed['organisation_id']}")["department_admins"]
    ids = {row["id"] for row in own}
    assert {h.seed["identities"][role] for role in ("admin", "coordinator")} <= ids
    assert h.seed["identities"]["operator"] not in ids and "Avery Quill (test)" not in str(own)
    assert h.get("operator", f"{PATH}/{organisation}")["department_admins"] is None


def summary_departments(db):
    east = m.Organisation(name="East (test)", timezone="Pacific/Kiritimati")
    west = m.Organisation(name="West (test)", timezone="Pacific/Pago_Pago")
    db.add_all([east, west])
    db.flush()
    rows = [m.Department(organisation_id=org.id, name=name)
            for org, name in ((east, "First"), (east, "Second"), (west, "Third"))]
    db.add_all(rows)
    db.flush()
    return rows


def summary_identity(db, name, issuer="local-development", **fields):
    identity = m.Identity(subject=name, display_name=name, issuer=issuer, **fields)
    db.add(identity)
    db.flush()
    return identity


def grant(db, identity, department, *, role="staff", starts_on=date(2020, 1, 1), **fields):
    db.add(m.RoleBinding(identity_id=identity.id, department_id=department.id, role=role,
                         starts_on=starts_on, **fields))


def assert_summaries(h, expected):
    page = listed(h)
    for organisation, (people, last) in expected.items():
        for row in (page[organisation], h.get("operator", f"{PATH}/{organisation}")["organisation"]):
            assert row["sign_ins"] == people
            assert (aware(row["last_sign_in_at"]) if row["last_sign_in_at"] else None) == last


def test_separate_sign_ins_with_one_account(harbour, owner_engine, monkeypatch):
    h, organisation, client = harbour
    first = aware(listed(h)[organisation]["last_sign_in_at"])
    me = client.get("/api/me").json()
    with transaction(owner_engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=me["identity_id"], department_id=h.seed["department_id"],
                             role="staff", starts_on=date(2020, 1, 1)))
    second = freeze_clock(monkeypatch, first + timedelta(minutes=1))
    response = anonymous(h).post("/auth/login", json={
        "username": "avery.quill", "password": PASSWORD, "department_id": h.seed["department_id"]})
    assert response.status_code == 200, response.text
    assert_summaries(h, {organisation: (1, first)})
    assert aware(listed(h)[h.seed["organisation_id"]]["last_sign_in_at"]) == second


def test_console_counts_people_on_each_local_day(platform, owner_engine, monkeypatch):
    from apps.api.services.access import SWAP_AUTOMATION_ISSUER
    from scripts.system_command import MAINTENANCE_ISSUER

    # 4 October in the east, 2 October in the west.
    freeze_clock(monkeypatch, aware("2026-10-03T10:30:00Z"))
    with transaction(owner_engine, write=True) as db:
        east, second, west = summary_departments(db)
        person = m.Person(organisation_id=east.organisation_id, display_name="Member (test)")
        db.add(person)
        db.flush()
        member = summary_identity(db, "member", person_id=person.id)
        grant(db, member, east)
        grant(db, member, second)
        grant(db, member, second, role="auditor")
        grant(db, summary_identity(db, "alias", person_id=person.id), east)
        grant(db, summary_identity(db, "unlinked", id=person.id), east)
        grant(db, summary_identity(db, "disabled", disabled=True), east)
        grant(db, summary_identity(db, "revoked"), east, revoked=True)
        for issuer in (SWAP_AUTOMATION_ISSUER, MAINTENANCE_ISSUER):
            grant(db, summary_identity(db, "automated", issuer), east)
        grant(db, summary_identity(db, "west-member"), west)
        grant(db, summary_identity(db, "west-second"), west)
        east_id, west_id = east.organisation_id, west.organisation_id
    assert_summaries(platform, {east_id: (2, None), west_id: (2, None)})

    # Check starts separately from ends so using the wrong day cannot swap two people unnoticed.
    with transaction(owner_engine, write=True) as db:
        grant(db, summary_identity(db, "starting"), east, starts_on=date(2026, 10, 4))
        grant(db, summary_identity(db, "future"), east, starts_on=date(2026, 10, 5))
        grant(db, summary_identity(db, "west-start"), west, starts_on=date(2026, 10, 3))
    assert_summaries(platform, {east_id: (3, None), west_id: (2, None)})
    with transaction(owner_engine, write=True) as db:
        grant(db, summary_identity(db, "ending"), east, ends_on=date(2026, 10, 4))
        grant(db, summary_identity(db, "west-end"), west, ends_on=date(2026, 10, 3))
    assert_summaries(platform, {east_id: (3, None), west_id: (3, None)})


def test_console_sign_in_history_and_pause_receipts(platform, owner_engine, monkeypatch):
    moment = freeze_clock(monkeypatch, aware("2026-10-03T10:30:00Z"))
    first, latest = moment - timedelta(days=2), moment - timedelta(days=1)
    with transaction(owner_engine, write=True) as db:
        east, second, west = summary_departments(db)
        east_id, west_id = east.organisation_id, west.organisation_id
        member = summary_identity(db, "shared", last_sign_in_at=latest)
        grant(db, member, east)
        grant(db, member, west)
        grant(db, member, second, revoked=True)
        former = summary_identity(db, "former")
        grant(db, former, east, revoked=True)

        def event(department, at, actor=member, action="auth.sign_in", **fields):
            db.add(m.AuditEvent(department_id=department.id, created_at=at, actor_id=actor.id, action=action,
                                target_id=m.uid(), reason=REASON, correlation_id=m.uid(),
                                detail=fields.pop("detail", {"identity_id": actor.id}), **fields))

        # Durable history, including older sessions with no envelope or surviving session row.
        event(west, latest, organisation_id=west_id, outcome="success", target_type="session")
        event(east, moment, actor=former)
        event(east, moment, action="auth.sign_out")
        event(east, moment, outcome="failure")
        event(east, moment, target_type="account")
        event(east, moment, organisation_id=west_id)
        event(east, moment, detail={"identity_id": former.id})
        event(east, moment, support_grant_id=m.uid())
        event(east, moment, impersonator_id=m.uid())
        event(east, moment, detail={"identity_id": member.id, "context_switch": True})
        second_id, member_id = second.id, member.id

    assert_summaries(platform, {east_id: (1, None), west_id: (1, latest)})
    with transaction(owner_engine, write=True) as db:
        db.add(m.AuditEvent(department_id=second_id, created_at=first, actor_id=member_id, action="auth.sign_in",
                            target_id=m.uid(), reason=REASON, correlation_id=m.uid(), detail={"identity_id": member_id}))
    active = {east_id: (1, first), west_id: (1, latest)}
    assert_summaries(platform, active)
    paused = post(platform, f"/{east_id}/pause")["organisation"]
    assert (paused["sign_ins"], paused["last_sign_in_at"]) == (0, None)
    assert_summaries(platform, {east_id: (0, None), west_id: (1, latest)})
    restored = post(platform, f"/{east_id}/reactivate")["organisation"]
    assert (restored["sign_ins"], aware(restored["last_sign_in_at"])) == (1, first)
    assert_summaries(platform, active)
