"""One duty is promised once: an agreed swap ends the other open swaps for its duties, and nobody can agree a second one."""
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from tests.outbox_support import process_one_after_undo as process_one
from .clock_support import freeze_clock
from .governance_support import transition
from .test_open_swaps import _open_swaps_pg_pool, _open_swaps_sqlite_pool  # noqa: F401
from .test_staff_swaps import (  # noqa: F401
    _w2a_swaps_pg_pool, _w2a_swaps_sqlite_pool, fixed_clock, h, manual_swap_workflow, pg, source_pair)

STAFF = ("staff", "staff_two", "staff_three")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def offers(request):
    """The rota of the open offers, where the department prepares and publishes by itself."""
    if request.param == "sqlite":
        yield request.getfixturevalue("_open_swaps_sqlite_pool").prepare_test()  # noqa: F811
    else:
        with request.getfixturevalue("_open_swaps_pg_pool").test_harness() as harness:  # noqa: F811
            yield harness


def duties(h):
    """Three colleagues with one duty each: the publication, and who holds which duty by sign-in."""
    pid, _, _, source = source_pair(h, third=True)
    seats = {p["person_id"]: p["id"] for shift in source["shifts"] for p in shift["participants"]}
    return pid, {who: seats[person] for who, person in zip(STAFF, h.seed["people"])}


def offer(h, who, pid, duty, to, kind="exchange", status=200):
    return h.command(who, "swap.offer", {"kind": kind, "publication_id": pid, "assignment_id": duty,
        "recipient_person_id": h.seed["people"][STAFF.index(to)] if to else None,
        "expires_at": (m.now() + timedelta(days=1)).isoformat(), "reason": "Private words between two people"}, status=status)


def answered(h, who, pid, seats, to, kind):
    row = offer(h, who, pid, seats[who], to, kind)["swap"]
    if kind == "give":
        return transition(h, row, "accept", to)["swap"]
    return transition(h, row, "counteroffer", to, {"assignment_id": seats[to], "reason": ""})["swap"]


def state(h, row, role="coordinator"):
    return h.get(role, "/api/swaps/" + row["id"])["swap"]["status"]


def two_half_answered(h, side):
    """Two swaps for one duty that each wait for one confirmation: (who confirms, swap) twice."""
    pid, seats = duties(h)
    if side == "offered":  # one person gives the same duty to two colleagues
        return pid, seats, [("staff", answered(h, "staff", pid, seats, to, "give")) for to in ("staff_two", "staff_three")]
    # two people get the same duty in return
    return pid, seats, [(who, answered(h, who, pid, seats, "staff_two", "exchange")) for who in ("staff", "staff_three")]


def notices(h, who, row):
    return [n for n in h.get(who, "/api/notifications")["notifications"] if n["link"].get("swap_id") == row["id"]]


@pytest.mark.parametrize("side", ["offered", "returned"])
def test_the_first_agreement_ends_the_other_swap_for_the_same_duty(h, side):  # noqa: F811
    _, _, ((first_by, first), (second_by, second)) = two_half_answered(h, side)
    agreed = transition(h, first, "confirm", first_by)
    assert agreed["swap"]["status"] == "accepted" and agreed["ended_offers"] == 1
    assert state(h, second) == "withdrawn"
    assert transition(h, second, "confirm", second_by, status=409)["error"]["code"] == "STALE_REVISION"
    ended = h.get("staff_three", "/api/swaps/" + second["id"])
    assert ended["events"][-1]["action"] == "superseded"
    assert transition(h, ended["swap"], "undo", second_by, status=409)["error"]["code"] == "SWAP_UNDO_UNAVAILABLE"


def test_the_people_of_an_ended_swap_hear_it_once_and_not_who_agreed_the_other(h):  # noqa: F811
    _, _, ((first_by, first), (_, second)) = two_half_answered(h, "returned")
    transition(h, first, "confirm", first_by)
    for _ in range(60):
        if not process_one(h.app.state.engine):
            break
    with transaction(h.app.state.engine) as db:
        winner = db.get(m.Person, h.seed["people"][0]).display_name
    for who in ("staff_two", "staff_three"):
        (told,) = [n for n in notices(h, who, second) if n["title"] == "Swap ended"]
        assert winner not in told["message"] and "Private words" not in told["message"]
    # Whoever was still to confirm the ended swap is not asked for it any more.
    assert not [n for n in notices(h, "staff_three", second) if "You need to confirm" in n["message"]]
    for who in ("staff", "coordinator", "approver"):
        assert not [n for n in notices(h, who, second) if n["title"] == "Swap ended"]
    history = h.get("staff_three", "/api/swaps/" + second["id"])["events"]
    assert history[-1]["actor_id"] != h.seed["identities"]["staff"]


def test_an_open_offer_for_the_same_duty_ends_and_an_unrelated_one_stays(h):  # noqa: F811
    pid, seats = duties(h)
    everybody = offer(h, "staff", pid, seats["staff"], None, "give")["swap"]
    unrelated = offer(h, "staff_three", pid, seats["staff_three"], None, "give")["swap"]
    row = answered(h, "staff", pid, seats, "staff_two", "give")
    transition(h, row, "confirm", "staff")
    assert (state(h, everybody), state(h, unrelated)) == ("withdrawn", "offered")


def test_a_promised_duty_can_neither_be_offered_nor_chosen_until_the_swap_is_withdrawn(h):  # noqa: F811
    pid, seats = duties(h)
    row = transition(h, answered(h, "staff", pid, seats, "staff_two", "exchange"), "confirm", "staff")["swap"]
    for who, to in (("staff", "staff_three"), ("staff_two", "staff_three")):
        refused = offer(h, who, pid, seats[who], to, "give", status=409)["error"]
        assert refused["code"] == "SWAP_DUTY_PROMISED" and refused["message"] == "This duty is already part of another agreed swap."
        assert seats[who] not in {a["assignment_id"] for a in h.get(who, "/api/swaps/options")["assignments"]}
        h.get(who, "/api/swaps/options?assignment_id=" + seats[who], status=409)
    # A colleague whose only duty is promised has nothing to give in return, said before the offer is sent.
    choices = h.get("staff_three", "/api/swaps/options?kind=exchange&assignment_id=" + seats["staff_three"])["recipients"]
    assert not [c for c in choices if c["eligible"] and c["id"] in h.seed["people"][:2]]
    transition(h, row, "withdraw", "staff")
    again = offer(h, "staff", pid, seats["staff"], "staff_three", "give")["swap"]
    assert transition(h, again, "accept", "staff_three")["swap"]["status"] == "counteroffered"


def test_an_agreed_swap_holds_its_duty_past_the_offer_deadline(h, monkeypatch):  # noqa: F811
    """The deadline is for the answers. Once agreed, the swap waits for its approval until the first duty begins."""
    pid, seats = duties(h)
    row = transition(h, answered(h, "staff", pid, seats, "staff_two", "give"), "confirm", "staff")["swap"]
    later = swaps.aware(row["expires_at"]) + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: later)
    assert offer(h, "staff", pid, seats["staff"], "staff_three", "give", status=409)["error"]["code"] == "SWAP_DUTY_PROMISED"
    begun = swaps.aware(row["offered_assignment"]["start"]) + timedelta(minutes=1)
    freeze_clock(monkeypatch, lambda: begun)
    with transaction(h.app.state.engine) as db:
        assert swaps.promised_duties(db, row["department_id"], [pid]) == set()


def test_undo_of_an_agreement_leaves_the_ended_swap_ended_and_the_duty_free_to_offer(h):  # noqa: F811
    pid, seats, ((_, first), (_, second)) = two_half_answered(h, "offered")
    agreed = transition(h, first, "confirm", "staff")["swap"]
    again = transition(h, agreed, "undo", "staff")["swap"]
    assert (again["status"], state(h, second)) == ("counteroffered", "withdrawn")
    assert offer(h, "staff", pid, seats["staff"], "staff_three", "give")["swap"]["status"] == "offered"


def test_undo_of_a_withdrawal_does_not_make_a_second_agreement(h):  # noqa: F811
    pid, seats = duties(h)
    row = transition(h, answered(h, "staff", pid, seats, "staff_two", "give"), "confirm", "staff")["swap"]
    gone = transition(h, row, "withdraw", "staff_two")["swap"]
    half = answered(h, "staff", pid, seats, "staff_three", "give")
    # Only half answered: the agreement comes back and ends it.
    again = transition(h, gone, "undo", "staff_two")["swap"]
    assert (again["status"], state(h, half)) == ("accepted", "withdrawn")
    gone = transition(h, again, "withdraw", "staff_two")["swap"]
    other = transition(h, answered(h, "staff", pid, seats, "staff_three", "give"), "confirm", "staff")["swap"]
    assert transition(h, gone, "undo", "staff_two", status=409)["error"]["code"] == "SWAP_DUTY_PROMISED"
    assert state(h, other) == "accepted"


def test_an_agreement_ends_nothing_in_another_department(h):  # noqa: F811
    """The rows are read by department, not only by duty: a row that names the duty from elsewhere stays as it is."""
    from .governance_support import second_department
    pid, seats = duties(h)
    row = answered(h, "staff", pid, seats, "staff_two", "give")
    elsewhere = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        agreed = db.get(m.SwapRequest, row["id"])
        assert swaps.promised_duties(db, elsewhere, [pid]) == set()
    transition(h, row, "confirm", "staff")
    with transaction(h.app.state.engine) as db:
        assert swaps.promised_duties(db, agreed.department_id, [pid]) == {seats["staff"]}
        assert swaps.promised_duties(db, elsewhere, [pid]) == set()


@pytest.mark.postgres
@pytest.mark.parametrize("side", ["offered", "returned"])
def test_of_two_confirmations_at_the_same_moment_exactly_one_wins(pg, side):  # noqa: F811
    _, _, pair = two_half_answered(pg, side)
    clients = {who: pg.client(who) for who, _ in pair}
    barrier = threading.Barrier(2)

    def confirm(item):
        who, row = item
        barrier.wait()
        reply = clients[who].post("/api/commands", headers={"idempotency-key": str(uuid.uuid4())}, json={
            "kind": "swap.confirm", "target_id": row["id"], "expected_revision": row["revision"], "payload": {"reason": ""}})
        return reply.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, pair)) == [200, 409]
    assert sorted(state(pg, row) for _, row in pair) == ["accepted", "withdrawn"]
    with transaction(pg.app.state.engine) as db:
        ended = list(db.scalars(select(m.Outbox.event_key).where(m.Outbox.event_key.endswith(":superseded"))))
    assert len(ended) == 1


def test_of_two_agreements_from_before_one_can_be_withdrawn_and_then_the_other_undone(h, monkeypatch):  # noqa: F811
    """Undo of one would leave an offer that nobody can confirm beside the other agreement, so it is refused. Withdrawing one
    works, and frees the duty for the Undo of the other."""
    pid, seats = duties(h)
    with monkeypatch.context() as earlier:
        for rule in ("require_unpromised", "end_others"):
            earlier.setattr(swaps, rule, lambda *_args, **_kwargs: 0)
        one, other = (transition(h, answered(h, "staff", pid, seats, to, "give"), "confirm")["swap"] for to in ("staff_two", "staff_three"))
    refused = transition(h, one, "undo", status=409)["error"]
    assert (refused["code"], refused["message"]) == ("SWAP_DUTY_PROMISED", swaps.DUTY_PROMISED + " Withdraw it instead.")
    one = transition(h, one, "withdraw")["swap"]
    assert (state(h, one), state(h, other)) == ("withdrawn", "accepted")
    assert transition(h, one, "undo", status=409)["error"]["message"] == swaps.DUTY_PROMISED  # it is withdrawn already
    assert transition(h, other, "undo")["swap"]["status"] == "counteroffered"


def test_an_answer_from_before_beside_an_agreement_can_be_withdrawn_by_whoever_gave_it(h, monkeypatch):  # noqa: F811
    pid, seats = duties(h)
    with monkeypatch.context() as earlier:
        for rule in ("require_unpromised", "end_others"):
            earlier.setattr(swaps, rule, lambda *_args, **_kwargs: 0)
        agreed = transition(h, answered(h, "staff", pid, seats, "staff_two", "give"), "confirm")["swap"]
        half = answered(h, "staff", pid, seats, "staff_three", "give")
    assert transition(h, half, "undo", "staff_three", status=409)["error"]["message"].endswith(" Withdraw it instead.")
    transition(h, half, "withdraw", "staff_three")
    assert (state(h, half), state(h, agreed)) == ("withdrawn", "accepted")


def test_two_agreements_from_before_go_on_together_and_the_published_one_ends_the_other_once(offers, monkeypatch):  # noqa: F811
    """v0.1.5 could store two agreements for one duty. A publication carries both on, as neither duty changed. Then one of
    them is published: the other ends, everybody it concerns hears the true reason once, and the worker does not repeat it."""
    from . import test_agreed_swap_continuation as going_on
    from .test_open_swaps import _base_source_pair, audience_ready
    h = offers  # noqa: F811
    publication, first, _, _ = _base_source_pair(h)
    with monkeypatch.context() as earlier:
        for rule in ("require_unpromised", "end_others"):
            earlier.setattr(swaps, rule, lambda *_args, **_kwargs: 0)
        winner = going_on.agree(h, publication, first, None, "give")
        row = going_on.give(h, publication, first, recipient=h.seed["people"][2])
        other = transition(h, transition(h, row, "accept", "staff_three")["swap"], "confirm")["swap"]
    audience_ready(h)
    going_on.unrelated_change(h, publication)
    audience_ready(h)
    winner, other = (going_on.newest(h, old["id"]) for old in (winner, other))
    assert winner["status"] == other["status"] == "reviewing" and winner["publication_id"] == other["publication_id"] != publication
    with transaction(h.app.state.engine) as db:
        name = db.get(m.Person, h.seed["people"][1]).display_name  # who got the duty, and is not in the other swap

    going_on.approve(h, winner)
    audience_ready(h)
    for _ in range(3):  # the worker looks again, and again
        assert going_on.watched(h) == 0
        audience_ready(h)
        assert going_on.newest(h, winner["id"])["status"] == "published"
        ended = going_on.newest(h, other["id"])
        assert (ended["id"], ended["status"]) == (other["id"], "withdrawn")
        for role in ("staff", "staff_three", "approver"):
            notice, = going_on.ended_notices(h, role)
            assert swaps.DUTY_REASSIGNED in notice["message"] and name not in notice["message"]
        assert going_on.ended_notices(h, "staff_two") == []
    with transaction(h.app.state.engine) as db:
        current = going_on.newest(h, winner["id"])["result_publication_id"]
        assert swaps.promised_duties(db, h.seed["department_id"], [publication, other["publication_id"], current]) == set()
