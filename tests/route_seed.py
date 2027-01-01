"""Repeatable synthetic data for the route screens (tests/route_screens.py): the same IDs and instants on every run."""
from contextlib import contextmanager
from datetime import timedelta
import os
import random
from types import SimpleNamespace
from urllib.parse import urlsplit
import uuid

from packages.contracts.schemas import ROLE_NAMES
from packages.domain import time as app_time

from .conftest import TEST_NOW

NOW = app_time.aware(TEST_NOW)
RESET_ACCOUNT_PASSWORD = "obviously-fake-reset-password-456!"


class Stopped:
    """What packages.domain.time.now() adds to the machine clock. The sum is a set instant, whatever the machine says.

    `step`: each reading is that much later, so records written one after another keep their order."""

    def __init__(self, instant, step=timedelta(0)):
        self.instant, self.step = instant, step

    def __radd__(self, _machine):
        self.instant += self.step
        return self.instant


@contextmanager
def repeatable(seed):
    """IDs come from a seeded generator and every clock reading is one millisecond after the last.

    A colour or an order derived from a record's ID would otherwise differ between two runs of one commit."""
    offset, system = app_time._offset, uuid.os
    # uuid4 reads os.urandom through its module, so this reaches every `from uuid import uuid4` and nothing else.
    uuid.os = SimpleNamespace(**{**vars(os), "urandom": random.Random(seed).randbytes})
    app_time._offset = Stopped(NOW, timedelta(milliseconds=1))
    try:
        yield
    finally:
        app_time._offset, uuid.os = offset, system


def stop_clock():
    """From here on the app reads one unmoving instant, after everything the seed wrote."""
    app_time._offset = Stopped(NOW + timedelta(minutes=1))


def add_accounts(h):
    """One account per role, a recent worker heartbeat, so no page reports missing background workers, and what a
    department can switch on: score checking (the AI provider section and the score check page say "Not available"
    without it), agent access, and the rule catalogue, without which Rules is the earlier page."""
    from apps.api import models as m
    from apps.api.db import transaction
    from .governance_support import identity

    for role in ROLE_NAMES:
        if role not in h.seed["identities"]:
            identity(h, role, [role])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id="synthetic-worker", started_at=NOW, last_seen_at=NOW, passes=1))
        department = db.get(m.Department, h.seed["department_id"])
        department.score_check_enabled = department.agent_access_enabled = True
        department.display_settings = {**(department.display_settings or {}), "rule_catalogue": True}


def add_rules(h, first, service):
    """A limit for everyone, a rank and one person, a plain safety rule, and staffing that differs at one clinic."""
    from .test_browser_rule_catalogue_v2 import line, v2_rule

    def only(field, value):
        return {"match": "all", "conditions": [{"field": field, "op": "any", "values": [value]}]}

    def limit(most, **more):
        return line({"max": {"value": most, "level": "mandatory"}}, **more)

    week = {"measure": "duties", "period": {"kind": "calendar_week"}}
    v2_rule(h, "workload_limit", [limit(7, **week), limit(6, who=only("category_ids", h.seed["category"]), **week),
                                  limit(4, who=only("person_ids", first), **week)])
    v2_rule(h, "days_in_a_row", [limit(6)])
    v2_rule(h, "people_per_session", [limit(4), limit(3, where=only("service_ids", service))])


def add_plan(h):
    """The organisation on a paid plan. An earlier commit, which this file also fills (scripts/route_screens.py), may not
    have plans yet."""
    from packages.contracts import schemas

    if not hasattr(schemas, "PLAN_LIMITS"):
        return
    if hasattr(h, "assured_client"):
        h.assured_client()
    if hasattr(schemas, "InvoiceSettingsInput"):  # a plan with a price needs these first
        h.command("operator", "billing.settings.save", {
            "name": "Synthetic seller", "address": "1 Synthetic Street", "tax_name": "VAT", "tax_rate_bp": 1500,
            "due_days": 14, "reason": "Synthetic"})
    plan = h.command("operator", "billing.plan.save", {
        "name": "Department", "currency": "SAR", "interval": "month", "price_minor": 50000, "person_price_minor": 1500,
        "trial_days": 14, "limits": {"people": 50, "departments": 2}, "available": True, "reason": "Synthetic"})["record"]
    h.command("billing", "billing.plan.choose", {"trial": False, "subscription_revision": None, "reason": "Synthetic"},
              plan["id"], plan["revision"])


def populate(h):
    """A small working department: something to see on every page. Returns the addresses that need a record's ID."""
    from sqlalchemy import update
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_accounts import anonymous, token_of

    first, second, third = h.seed["people"]
    service, other_service = h.seed["services"][:2]
    location, duty = h.seed["locations"][0], h.seed["type"]
    year = {"starts_on": "2026-01-01", "ends_on": "2027-01-01"}

    def add(kind, role="admin", /, **value):
        return h.configure(kind, value, role=role)["record"]

    def hours(day, start=8, end=12):
        return f"2026-10-{day:02}T{start:02}:00:00+02:00", f"2026-10-{day:02}T{end:02}:00:00+02:00"

    programme = add("programmes", name="Community care programme", starts_on="2026-01-01")
    cohort = add("cohorts", name="Year 1", programme_id=programme["id"], **year)
    rotation_type = add("rotation_types", name="Inpatient block", short_name="IP", starts_on="2026-01-01")
    add("programme_memberships", person_id=second, programme_id=programme["id"], **year)
    add("rotations", "coordinator", person_id=second, cohort_id=cohort["id"], service_id=other_service,
        department_available=True, starts_on="2026-10-04", ends_on="2026-11-01")
    add("rotation_templates", name="Two-block plan", programme_id=programme["id"],
        blocks=[{"rotation_type_id": rotation_type["id"], "length": 4}, {"service_id": service, "length": 4}])
    add("mentorships", "coordinator", person_id=second, mentor_id=third, starts_on="2026-10-01", ends_on="2026-11-01",
        strength="preferred", assignment_type_ids=[duty])
    add("programme_calendar_entries", name="Teaching block", kind="academic_block", programme_id=programme["id"],
        starts_on="2026-10-12", ends_on="2026-10-16")

    tag = add("tags", name="On_Call", labels=["people", "services"])
    h.command("admin", "tag.members", {"add": [{"kind": "people", "id": first}, {"kind": "services", "id": service}],
                                       "reason": "Synthetic"}, tag["id"], tag["revision"])
    add("date_sets", name="Public holidays", entries=[
        {"name": "Autumn holiday", "repeat": "once", "first_day": "2026-10-08", "last_day": "2026-10-08"}])
    add("resource_pools", name="Shared equipment", capacity=1, location_id=location, starts_on="2020-01-01")
    teaching = add("event_types", name="Teaching session", starts_on="2020-01-01")
    start, end = hours(14, 13, 14)
    add("events", "coordinator", event_type_id=teaching["id"], heading="Journal club", start=start, end=end, location_id=location)
    start, end = hours(10, 0, 23)
    h.command("coordinator", "closure.create", {"location_id": h.seed["locations"][1], "start": start, "end": end,
                                                "reason": "Painting"})
    add("department_content", name="Fire drill on Tuesday", starts_on="2026-01-01", notify=False)
    add("recurring_series", name="Weekly morning clinic", assignment_type_id=duty, location_id=location,
        starts_on="2026-10-04", ends_on="2026-12-01", definition={
            "timezone": "Etc/GMT-2", "anchor": "2026-10-04", "service_ids": [service],
            "days": [{"weekday": 1, "start_time": "08:00", "end_time": "12:00"}]})
    add_rules(h, first, service)
    add_plan(h)

    def leave(day, reason):
        start, end = hours(day, 8, 17)
        return h.command("staff", "request.create", {"person_id": first, "start": start, "end": end,
                                                     "private_reason": reason})["record"]

    waiting = leave(19, "Synthetic conference")
    decided = leave(21, "Synthetic appointment")
    h.command("approver", "request.decide", {"decision": "approve", "reason": "Cover is arranged"},
              decided["id"], decided["revision"])
    h.command("staff", "wish.create", {"person_id": first, "first_day": "2026-10-27", "last_day": "2026-10-27",
                                       "kind": "prefer_off", "points": 1})
    h.command("staff", "feedback.create", {"kind": "problem", "message": "The week starts on the wrong day",
                                           "route": "/schedule"})

    rota = h.workspace("Published rota", "2026-10-04", "2026-10-11")
    for day, person in zip(range(4, 9), (first, second, third, first, second)):
        rota = h.shift(rota, *hours(day), people=[person])["workspace"]
        rota = h.shift(rota, *hours(day, 13, 17), people=[third if person != third else first], service=1,
                       location=1)["workspace"]
    publication = h.publish(rota)["publication_id"]
    draft = h.workspace("Draft rota", "2026-10-11", "2026-10-18")
    draft = h.shift(draft, *hours(12), people=[first])["workspace"]
    draft = h.shift(draft, *hours(13), people=[])["workspace"]
    h.lifecycle(draft, "validate")

    def invite(username):
        return h.command("admin", "account.invite", {
            "display_name": "Fictional " + username, "email": username + "@example.test", "username": username,
            "roles": ["staff"], "reason": "Synthetic account"})

    pending, accepted = invite("invited"), invite("resetting")
    with anonymous(h) as client:
        reply = client.post("/api/account-links/" + token_of(accepted), json={"password": RESET_ACCOUNT_PASSWORD})
        assert reply.status_code == 200, "Could not accept the synthetic invitation"
    reset = h.command("admin", "account.reset_link", {"reason": "Synthetic reset"}, accepted["record"]["id"])

    # No worker runs here. Operations redraws every ten seconds while a notification waits, so a slow capture could meet
    # it half drawn: they are delivered, as the worker the page reports as running would have done.
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Outbox).where(m.Outbox.state == "queued").values(state="available_in_app"))

    return {"person": first, "programme": programme["id"], "request": waiting["id"], "draft": draft["id"],
            "publication": publication, "invite": urlsplit(pending["one_time_link"]).path,
            "reset": urlsplit(reset["one_time_link"]).path}
