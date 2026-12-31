"""Live consent and employee-tool visibility for every product role."""
import json

from pydantic import TypeAdapter
import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.agent_tools import tool_routes
from apps.api.db import transaction
from packages.contracts import schemas as s

from .clock_support import freeze_clock
from .governance_support import identity
from .test_agent_oauth import browser_start, enable, set_agent_access, tokens_for
from .test_agent_transport import advertised, call, conforms, failure
from .test_announcement_receipts import notice
from .test_home_team_payload import supervision_type
from .test_leave_balances import configure as configure_allowances
from .test_requests_unified import leave


DAY, NEXT_DAY = "2026-10-04", "2026-10-05"
SYSTEM_ONLY = (*s.SYSTEM_ROLES, s.INSTALLATION_ADMIN_ROLE, s.BILLING_ROLE)
HIDDEN_NUMBER = "5550100"


def publish_paired_duty(h):
    holder, colleague, _ = h.seed["people"]
    start, end = DAY + "T08:00:00+03:00", DAY + "T12:00:00+03:00"
    participants = [
        {"person_id": holder, "start": start, "end": end, "participation": "trainee", "supervisor_person_id": colleague},
        {"person_id": colleague, "start": start, "end": end, "participation": "supervisor"},
    ]
    duty = h.shift(h.workspace(), start, end, people=participants, typ=supervision_type(h))
    h.publish(duty["workspace"])


def hide_colleague_number(h, colleague):
    with transaction(h.app.state.engine, write=True) as db:
        contact_type = db.scalar(select(m.ContactType).where(
            m.ContactType.department_id == h.seed["department_id"], m.ContactType.legacy_field == "work_phone"))
        contact_type.visibility = {"mode": "roles", "roles": ["coordinator"]}
        contact_type_id = contact_type.id
    h.command("admin", "person.contact.set", {
        "person_id": colleague, "contact_type_id": contact_type_id,
        "value": HIDDEN_NUMBER, "reason": "Synthetic contact visibility",
    })


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_live_role_grant_reads_exactly_what_the_screen_shows(h, tmp_path, monkeypatch, role):
    freeze_clock(monkeypatch)
    enable(h, tmp_path)
    person, colleague, other = h.seed["people"]
    viewer = "employee_agent_" + role
    identity(h, viewer, [role], person)
    screen = h.client(viewer)
    if role in SYSTEM_ONLY:
        assert browser_start(h, screen) == "/#agent-consent?error=account"
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(func.count()).select_from(m.AgentGrant)) == 0
        return

    publish_paired_duty(h)
    hide_colleague_number(h, colleague)
    leave(h, day=NEXT_DAY)
    leave(h, "coordinator", other, NEXT_DAY)
    configure_allowances(h, 10)
    notice(h, {"roles": ["coordinator"]}, name="Synthetic team notice")
    access = tokens_for(h, screen)["access_token"]
    headers = {"Authorization": "Bearer " + access}
    dates = {"start": DAY, "end": NEXT_DAY}
    personal = {"person_id": person}
    calendar = h.client("staff").get("/api/calendar", params={**dates, **personal})
    assert calendar.status_code == 200
    duty, = [row for row in calendar.json()["events"] if row["kind"] == "duty"]
    session_id = duty["shift_id"]
    cases = {
        "my_schedule": (dates, {**dates, **personal}),
        "get_duty": ({"date": DAY, "session_id": session_id}, {**dates, "session_id": session_id}),
        "find_colleague": ({}, {}),
        "get_colleague": ({"person_id": colleague}, {}),
        "my_requests": ({}, personal),
        "announcements": ({}, {}),
        "my_notifications": ({}, {}),
        "my_leave_balances": ({}, {}),
    }
    routes = tool_routes(h.app.routes)
    schemas = advertised(h, headers=headers)
    assert cases.keys() == routes.keys() == schemas.keys()
    validated = set()
    for name, (arguments, query) in cases.items():
        tool = routes[name]
        response = screen.get(tool.spec.path.format(person_id=colleague), params=query)
        reply = call(h, name, arguments, headers=headers)
        assert reply.status_code == 200, reply.text
        result = reply.json()["result"]
        if response.status_code != 200:
            assert response.status_code in {403, 404}, response.text
            assert failure(result) == response.json()["error"]
            continue
        TypeAdapter(tool.route.response_model).validate_json(response.content, strict=True)
        expected = {"items": response.json()} if tool.wraps_list else response.json()
        assert conforms(schemas[name], result) == expected
        validated.add(name)
        assert json.loads(result["content"][0]["text"]) == expected
        if role == "staff" and name == "get_duty":
            session, = expected["shifts"]
            assert session["id"] == session_id
            assert {row["person_id"] for row in session["participants"]} == {person, colleague}
        if role == "staff" and name in {"find_colleague", "get_colleague"}:
            assert HIDDEN_NUMBER not in reply.text
        if role == "coordinator" and name == "find_colleague":
            # Positive control: the role the contact type names receives the number staff cannot see.
            assert HIDDEN_NUMBER in reply.text
    if role == "staff":
        # Every advertised schema, including the wrapped leave balance list and the request union, is exercised.
        assert validated == set(schemas)
        assert call(h, "my_leave_balances", headers=headers).json()["result"]["structuredContent"]["items"]
        kinds = {row["kind"] for row in call(h, "my_requests", headers=headers).json()["result"]["structuredContent"]["items"]}
        assert "leave" in kinds


def test_disabled_department_returns_no_employee_schedule_for_a_live_grant(h, tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    enable(h, tmp_path)
    publish_paired_duty(h)
    access = tokens_for(h)["access_token"]
    headers = {"Authorization": "Bearer " + access}
    dates = {"start": DAY, "end": NEXT_DAY}
    visible = call(h, "my_schedule", dates, headers=headers)
    assert visible.status_code == 200
    assert any(event["kind"] == "duty" for event in visible.json()["result"]["structuredContent"]["events"])

    set_agent_access(h, "admin", False)
    denied = call(h, "my_schedule", dates, headers=headers)
    assert denied.status_code == 403
    assert set(denied.json()) == {"error"}
    assert denied.json()["error"]["code"] == "AGENT_ACCESS_OFF"


def test_employee_reads_stop_when_the_grant_holder_loses_the_person_link(h, tmp_path):
    enable(h, tmp_path)
    identity(h, "unlinked_employee_agent", ["staff"])
    assert browser_start(h, h.client("unlinked_employee_agent")) == "/#agent-consent?error=account"
    access = tokens_for(h)["access_token"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed["identities"]["staff"]).person_id = None
    denied = call(h, "my_notifications", headers={"Authorization": "Bearer " + access})
    assert denied.status_code == 401
    assert 'error="invalid_token"' in denied.headers["www-authenticate"]
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.AgentCall)) == 0
