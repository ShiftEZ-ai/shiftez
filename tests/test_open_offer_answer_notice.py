"""Whoever made an open swap offer hears that a colleague answered it and that they confirm next, once, while it is so."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import pwa
from apps.api.services.audit_log import former_staff_label
from apps.worker import main as worker
from packages.domain.time import aware
from tests.outbox_support import mature_undo_notifications, process_one_after_undo as process_one
from .clock_support import freeze_clock
from .governance_support import transition
from .test_agreed_swap_continuation import newest, unrelated_change
from .test_former_staff_label import leave
from .test_open_offer_continuation import change_published_by_a_person
from .test_open_swaps import (_base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, audience_ready, both, h,  # noqa: F401
                              payload, pg, reply)
from .test_staff_swaps import fixed_clock  # noqa: F401

TITLE = "Your open offer has an answer"
KINDS = pytest.mark.parametrize("kind", ["exchange", "give"])


def answered(h, kind="give", later=timedelta()):
    """An open offer of the first person's duty that the second person has answered. `later` moves its deadline."""
    publication, first, second, _ = _base_source_pair(h)
    offer = payload(publication, first, kind)
    offer["expires_at"] = (aware(offer["expires_at"]) + later).isoformat()
    row = h.command("staff", "swap.offer", offer)["swap"]
    audience_ready(h)
    return publication, first, reply(h, row, second)


def deliver(h):
    for _ in range(60):
        if not process_one(h.app.state.engine):
            return


def asked(h, role="staff"):
    return [n for n in h.get(role, "/api/notifications")["notifications"] if n["title"] == TITLE]


def unread(h):
    """The Inbox and the bell count the same."""
    counts = {h.get("staff", "/api/notifications")["unread_total"], h.get("staff", "/api/pulse")["unread"]}
    assert len(counts) == 1
    return counts.pop()


def stored(h):
    with transaction(h.app.state.engine) as db:
        return list(db.scalars(select(m.Notification).where(m.Notification.title == TITLE)))


def goes_out(h):
    """Whether a push or an email of the notice would still be sent."""
    note, = stored(h)
    with transaction(h.app.state.engine) as db:
        return pwa.notification_reaches(db, db.get(m.Notification, note.id))


@KINDS
def test_the_one_who_offered_is_told_whose_answer_which_duty_and_until_when(both, kind):  # noqa: F811
    h = both  # noqa: F811
    _, _, row = answered(h, kind)
    deliver(h)
    notice, = asked(h)
    with transaction(h.app.state.engine) as db:
        name = db.get(m.Person, h.seed["people"][1]).display_name
        zone = db.get(m.Organisation, h.seed["organisation_id"]).timezone
    deadline = aware(row["expires_at"]).astimezone(ZoneInfo(zone))
    assert notice["message"].startswith(f"{name} answered your open offer. Your duty: ")
    assert notice["message"].endswith(f"You need to confirm by {deadline:%a %d %b %Y %H:%M}.")
    assert ("In return: " in notice["message"]) == (kind == "exchange")
    assert notice["link"] == {"swap_id": row["id"]}
    # Everybody else who was asked reads what they read before, and no name.
    for role in ("staff_two", "staff_three", "coordinator", "approver"):
        assert not asked(h, role)
    other = [n for n in h.get("staff_three", "/api/notifications")["notifications"] if n["title"].endswith(" offer taken")]
    assert len(other) == 1 and name not in other[0]["message"]
    assert "Shared participant" not in notice["message"]


@KINDS
def test_it_goes_away_once_they_confirmed(both, kind):  # noqa: F811
    h = both  # noqa: F811
    _, _, row = answered(h, kind)
    deliver(h)
    before = unread(h)
    assert len(asked(h)) == 1 and goes_out(h)
    transition(h, row, "confirm")
    assert not asked(h) and not goes_out(h) and unread(h) == before - 1
    assert [n for n in h.get("staff_three", "/api/notifications")["notifications"] if n["title"].endswith(" offer taken")]


@pytest.mark.parametrize("step,role", [("withdraw", "staff_two"), ("withdraw", "staff"), ("undo", "staff_two"), ("reject", "coordinator")])
def test_it_goes_away_when_the_offer_ends_or_the_answer_is_taken_back(h, step, role):  # noqa: F811
    _, _, row = answered(h)
    deliver(h)
    assert len(asked(h)) == 1
    transition(h, row, step, role)
    assert not asked(h) and not goes_out(h)


def test_it_goes_away_when_another_swap_for_the_duty_is_agreed(h):  # noqa: F811
    publication, first, _ = answered(h)
    deliver(h)
    named = h.command("staff", "swap.offer", {**payload(publication, first, "give"),
                                              "recipient_person_id": h.seed["people"][2]})["swap"]
    named = transition(h, named, "accept", "staff_three")["swap"]
    assert len(asked(h)) == 1
    transition(h, named, "confirm")
    assert not asked(h) and not goes_out(h)


def test_it_goes_away_by_itself_when_the_deadline_passes(both, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    _, _, row = answered(h)
    deliver(h)
    before = unread(h)
    assert len(asked(h)) == 1
    late = aware(row["expires_at"]) + timedelta(minutes=1)
    freeze_clock(monkeypatch, lambda: late)
    assert not asked(h) and not goes_out(h) and unread(h) == before - 1


def test_it_is_asked_up_to_the_deadline_itself(both, monkeypatch):  # noqa: F811
    """Exact to the microsecond, in the list and for a push or an email alike: a deadline within a second is not taken
    for the second it falls in."""
    h = both  # noqa: F811
    _, _, row = answered(h, later=timedelta(microseconds=500_000))
    deliver(h)
    deadline = aware(row["expires_at"])
    assert deadline.microsecond
    for moment, due in ((deadline - timedelta(microseconds=1), True), (deadline, False)):
        freeze_clock(monkeypatch, lambda: moment)
        assert (len(asked(h)), goes_out(h)) == (int(due), due)


def without_the_staff_role(h, who):
    with transaction(h.app.state.engine, write=True) as db:
        at = {"department_id": h.seed["department_id"], "identity_id": h.seed["identities"][who]}
        for binding in db.scalars(select(m.RoleBinding).filter_by(role="staff", **at)):
            binding.revoked = True
        db.add(m.RoleBinding(role="auditor", starts_on=date(2020, 1, 1), **at))  # the sign-in itself stays


def archived(h, publication):
    with transaction(h.app.state.engine) as db:
        rota = db.get(m.Workspace, db.get(m.Publication, publication).workspace_id)
        ident, revision = rota.id, rota.revision
    h.command("coordinator", "workspace.archive", {"reason": "Synthetic"}, target=ident, revision=revision)


@pytest.mark.parametrize("why", ["whoever offered is no staff any more", "whoever answered is no staff any more", "the rota is archived",
                                 "whoever answered has left", "the duty went to somebody else"])
def test_it_goes_away_when_the_swap_can_no_longer_be_confirmed(both, why):  # noqa: F811
    """However that came about: the list, the number, a push and an email ask the swap itself."""
    h = both  # noqa: F811
    publication, _, row = answered(h)
    deliver(h)
    before = unread(h)
    assert len(asked(h)) == 1 and goes_out(h)
    if why == "the rota is archived":
        archived(h, publication)
    elif why == "whoever answered has left":
        leave(h, h.seed["people"][1])
    elif why == "the duty went to somebody else":
        change_published_by_a_person(h, publication, row["first_assignment_id"], person_id=h.seed["people"][2])
    else:
        without_the_staff_role(h, "staff" if why.startswith("whoever offered") else "staff_two")
    assert not asked(h) and not goes_out(h)
    assert not why.endswith("is no staff any more") or unread(h) == before - 1
    deliver(h)
    assert not asked(h) and not goes_out(h)


@pytest.mark.parametrize("delivered", [True, False], ids=["after the worker", "before the worker"])
def test_it_is_back_when_a_decline_is_undone(both, delivered):  # noqa: F811
    h = both  # noqa: F811
    _, _, row = answered(h)
    if delivered:
        deliver(h)
    declined = transition(h, row, "reject", "coordinator")["swap"]
    assert not asked(h)
    again = transition(h, declined, "undo", "coordinator")["swap"]
    deliver(h)
    assert again["status"] == "counteroffered" and len(asked(h)) == 1 and goes_out(h)
    transition(h, again, "confirm")
    assert not asked(h) and not goes_out(h)


@pytest.mark.parametrize("who", ["staff_three", "staff_two"], ids=["somebody else", "the same colleague"])
def test_a_second_answer_is_asked_about_and_the_first_one_not_again(h, who):  # noqa: F811
    _, _, row = answered(h)
    deliver(h)
    first, = asked(h)
    again = transition(h, row, "undo", "staff_two")["swap"]
    audience_ready(h)
    assert not asked(h)
    reply(h, again, None, who)
    deliver(h)
    second, = asked(h)
    assert second["id"] != first["id"]


@pytest.mark.parametrize("damage", ["missing", "null"])
def test_a_stored_notice_without_its_deadline_asks_the_swap_and_the_inbox_opens(both, damage):  # noqa: F811
    h = both  # noqa: F811
    _, _, row = answered(h)
    deliver(h)
    others = len(h.get("staff", "/api/notifications")["notifications"]) - 1
    note, = stored(h)
    with transaction(h.app.state.engine, write=True) as db:
        event = db.get(m.Outbox, note.outbox_id)
        event.payload = {**{k: v for k, v in event.payload.items() if k != "answer_by"}, **({"answer_by": None} if damage == "null" else {})}
    assert len(asked(h)) == 1 and goes_out(h)
    transition(h, row, "confirm")
    assert not asked(h) and not goes_out(h)
    assert len(h.get("staff", "/api/notifications")["notifications"]) == others
    unread(h)
    h.command("staff", "notification.ack_all", {})
    # Everybody else reads their copy of the same notice as before.
    assert [n for n in h.get("staff_three", "/api/notifications")["notifications"] if n["title"].endswith(" offer taken")]


@pytest.mark.parametrize("done", ["confirmed", "too late"])
def test_nothing_is_asked_that_is_done_or_too_late_before_the_worker_comes(h, monkeypatch, done):  # noqa: F811
    _, _, row = answered(h)
    if done == "confirmed":
        transition(h, row, "confirm")
    else:
        late = aware(row["expires_at"]) + timedelta(minutes=1)
        freeze_clock(monkeypatch, lambda: late)
    deliver(h)
    assert not stored(h)


def test_another_publication_brings_no_second_notice_and_the_first_still_settles(both):  # noqa: F811
    h = both  # noqa: F811
    publication, _, row = answered(h)
    deliver(h)
    first, = asked(h)
    unrelated_change(h, publication)
    deliver(h)
    swap = newest(h, row["id"])
    assert swap["id"] != row["id"] and swap["status"] == "counteroffered"
    assert [n["id"] for n in asked(h)] == [first["id"]] and len(stored(h)) == 1
    transition(h, swap, "confirm")
    assert not asked(h) and not goes_out(h)


@pytest.mark.postgres
def test_two_workers_at_once_tell_them_once(pg):  # noqa: F811
    answered(pg)
    engine, barrier = pg.app.state.engine, threading.Barrier(2)
    with transaction(engine, write=True) as db:
        mature_undo_notifications(db)

    def work(_):
        barrier.wait()
        return worker.dispatch_pending(engine)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(work, range(2)))
    deliver(pg)
    assert len(stored(pg)) == 1 and len(asked(pg)) == 1


def test_a_colleague_who_left_is_not_named_in_it_any_more(h):  # noqa: F811
    answered(h)
    deliver(h)
    with transaction(h.app.state.engine) as db:
        name = db.get(m.Person, h.seed["people"][1]).display_name
    assert asked(h)[0]["message"].startswith(name)
    leave(h, h.seed["people"][1])
    shown = [n for n in h.get("staff", "/api/notifications")["notifications"] if n["title"] == TITLE]
    assert all(name not in n["message"] for n in shown)


def test_the_label_replaces_only_the_name():
    from apps.api.services.notification_names import OPEN_ANSWER, _one_name
    words = OPEN_ANSWER.format("Dr. Synthetic Name") + "Your duty: Clinic · Sun 04 Oct 2026 08:00–12:00. You need to confirm by Sat 03 Oct 2026 08:00."
    label = former_staff_label("b")
    assert _one_name(NS(title=TITLE, message=words), "swap", {}, label) == {
        "message": words.replace("Dr. Synthetic Name", label)}
