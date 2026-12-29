"""A supervisor gives a duty away: the trainee named to them goes to the colleague who takes it, or nobody is offered it."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from apps.worker.main import deliver_notifications
from .governance_support import add_department_people, identity, swap_automation, transition
from .test_agreed_swap_continuation import ended_notices, newest, notices
from .test_open_offer_continuation import change_published_by_a_person
from .test_open_swaps import audience_ready
from .test_staff_swaps import (  # noqa: F401
    _w2a_swaps_pg_pool, _w2a_swaps_sqlite_pool, fixed_clock, h, manual_swap_workflow, pg)
from .unit_seed import fast_publish, fast_shift, fast_workspace

DAY = ("2026-10-04T08:00:00+02:00", "2026-10-04T12:00:00+02:00")
LATER = ("2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00")


def supervised_rota(h, *, require_pairing=True, overtime=False):
    """The giver supervises the trainee on one duty; the taker works on another day. Returns the publication and seats."""
    giver, taker, trainee = h.seed["people"]
    identity(h, "staff_two", ["staff"], taker)
    identity(h, "staff_three", ["staff"], trainee)
    typ = h.configure("assignment_types", {"name": "Synthetic supervised clinic", "starts_on": "2020-01-01", "definition": {
        "supervision": {"trainee_category_ids": [h.seed["trainee_category"]], "capability_id": h.seed["supervisor_capability"],
                        "trainees_per_supervisor": 1, "require_pairing": require_pairing}}})["record"]
    seat = {**dict(zip(("start", "end"), DAY)), "overtime": overtime}
    w = fast_shift(h, fast_workspace(h), *DAY, typ=typ["id"], people=[
        {**seat, "person_id": giver, "participation": "supervisor"},
        {**seat, "person_id": trainee, "participation": "trainee", "supervisor_person_id": giver}])["workspace"]
    w = fast_shift(h, w, *LATER, people=[taker])["workspace"]
    pid = fast_publish(h, w)["publication_id"]
    return pid, {p["person_id"]: p["id"] for p in on_the_day(h, pid)}, typ


def on_the_day(h, publication_id):
    shifts = h.get("coordinator", "/api/publications/" + publication_id)["snapshot"]["shifts"]
    return next(s for s in shifts if len(s["participants"]) == 2)["participants"]


def give(h, pid, assignment, to, status=200, role="staff"):
    return h.command(role, "swap.offer", {"kind": "give", "publication_id": pid, "assignment_id": assignment,
        "recipient_person_id": to, "expires_at": (m.now() + timedelta(days=1)).isoformat(), "reason": ""}, status=status)


def agreed(h, pid, assignment, to, giver="staff", taker="staff_two"):
    row = give(h, pid, assignment, to, role=giver)["swap"]
    row = transition(h, row, "accept", taker)["swap"]
    return transition(h, row, "confirm", giver)["swap"]


def notice(h, publication_id, role):
    with transaction(h.app.state.engine, write=True) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.event_key == "publication:" + publication_id))
        deliver_notifications(db, event)
        event_id = event.id
    return next(n for n in h.get(role, "/api/notifications")["notifications"] if n["outbox_id"] == event_id)


def names(h):
    with transaction(h.app.state.engine) as db:
        return [db.get(m.Person, pid).display_name for pid in h.seed["people"]]


def may_no_longer_supervise(db, h, person):
    for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == person,
            m.CapabilityGrant.capability_id == h.seed["supervisor_capability"])):
        grant.revoked = True
    db.flush()


def goes_through_with_the_trainee(h, require_pairing):
    giver, taker, trainee = h.seed["people"]
    pid, seats, _ = supervised_rota(h, require_pairing=require_pairing)
    result = transition(h, agreed(h, pid, seats[giver], taker), "prepare", "coordinator")
    assert result["swap"]["status"] == "reviewing" and result["validation"]["valid"]

    # The approver reads both changes: who has the duty, and who supervises the trainee now.
    sent = h.lifecycle(result["workspace"], "submit")
    (session,) = sent["change_diff"]["sessions"]
    before, after = ({p["person_id"]: p["supervisor_person_id"] for p in session[side]["participants"]}
                     for side in ("before", "after"))
    assert before == {giver: None, trainee: giver} and after == {taker: None, trainee: taker}

    approved = h.lifecycle(sent["workspace"], "approve", "approver")["workspace"]
    new = h.lifecycle(approved, "publish")["publication_id"]
    assert {p["person_id"]: p["supervisor_person_id"] for p in on_the_day(h, new)} == {taker: None, trainee: taker}

    # Each hears of their own part once: the trainee who supervises them now, the taker whom they supervise. The trainee
    # does not read that, or by whom, a duty was given away; the taker, one of the two, does in the rota's name. The
    # stored words name no supervisor and no trainee: the Inbox adds them.
    giver_name, taker_name, trainee_name = names(h)
    told, taken = notice(h, new, "staff_three"), notice(h, new, "staff_two")
    assert "new supervisor" in told["message"] and "you supervise 1 trainee" in taken["message"]
    of_the_trainee = told["title"] + told["message"]
    assert [name for name in (giver_name, taker_name, trainee_name) if name in of_the_trainee] == []
    assert "swap" not in of_the_trainee.lower()
    assert [name for name in (giver_name, taker_name) if name in taken["message"]] == []
    assert trainee_name not in taken["title"] + taken["message"]
    assert [d["supervisor"] for d in told["duty_changes"]["added"]] == [taker_name]
    assert [d["supervisor"] for d in told["duty_changes"]["removed"]] == [giver_name]
    assert [d["trainees"] for d in taken["duty_changes"]["added"]] == [[trainee_name]]


@pytest.mark.parametrize("require_pairing", [True, False])
def test_the_trainee_goes_to_whoever_takes_the_duty(h, require_pairing):  # noqa: F811
    goes_through_with_the_trainee(h, require_pairing)


@pytest.mark.postgres
def test_the_trainee_goes_to_whoever_takes_the_duty_on_postgres(pg):  # noqa: F811
    goes_through_with_the_trainee(pg, True)


def test_the_automatic_preparation_moves_the_trainee_too(h):  # noqa: F811
    giver, taker, trainee = h.seed["people"]
    pid, seats, _ = supervised_rota(h)
    swap_automation(h, prepare=True, publish=False)
    row = agreed(h, pid, seats[giver], taker)
    assert (row["status"], row["prepare_refusal"]) == ("reviewing", None)
    rows = h.detail({"id": row["workspace_id"]})["shifts"]
    links = {p["person_id"]: p["supervisor_person_id"] for s in rows if len(s["participants"]) == 2 for p in s["participants"]}
    assert links == {taker: None, trainee: taker}


@pytest.mark.parametrize("cause,code,words", [
    ("not qualified", "SUPERVISION_PAIRING", "without the required supervision"),
    ("no places", "SUPERVISOR_SCOPED_CAPACITY", "more trainees than allowed"),
    ("other rank", "SUPERVISION_RANK", "may not be paired")])
def test_a_colleague_who_may_not_supervise_the_trainee_is_not_offered(h, cause, code, words):  # noqa: F811
    giver, taker, _ = h.seed["people"]
    pid, seats, _ = supervised_rota(h)
    if cause == "not qualified":
        with transaction(h.app.state.engine, write=True) as db:
            may_no_longer_supervise(db, h, taker)
    elif cause == "no places":
        h.policy({"kind": "supervision_limit", "mode": "capacity", "maximum": 0}, {"person_id": taker})
    else:
        h.policy({"kind": "supervision_limit", "mode": "allowed_ranks", "trainee_category_ids": [h.seed["trainee_category"]]},
                 {"person_id": taker})
    path = f"/api/swaps/options?kind=give&assignment_id={seats[giver]}&recipient_id={taker}"
    choice = next(row for row in h.get("staff", path)["recipients"] if row["id"] == taker)
    assert choice["eligible"] is False and choice["findings"] == [{"code": swaps.COLLEAGUE_NOT_FREE, "message": swaps.COLLEAGUE_NOT_FREE_MESSAGE}]
    identity(h, "coordinator_staff", ["staff", "coordinator"], giver)
    exact = next(row for row in h.get("coordinator_staff", path)["recipients"] if row["id"] == taker)
    assert words in {f["code"]: f["message"] for f in exact["findings"]}[code]
    assert give(h, pid, seats[giver], taker, status=422)["error"]["code"] == "SWAP_INELIGIBLE"


def test_a_colleague_who_loses_the_qualification_before_the_preparation_stops_it_whole(h):  # noqa: F811
    """It stays agreed, as with every other refused preparation, and the coordinator reads the true reason."""
    giver, taker, _ = h.seed["people"]
    pid, seats, _ = supervised_rota(h)
    row = agreed(h, pid, seats[giver], taker)
    with transaction(h.app.state.engine, write=True) as db:
        may_no_longer_supervise(db, h, taker)
    refused = transition(h, row, "prepare", "coordinator", status=422)["error"]
    assert (refused["code"], refused["message"] + ".") == ("SWAP_INVALID", swaps.NO_SUPERVISOR)
    after = h.get("staff", "/api/swaps/" + row["id"])["swap"]
    assert (after["status"], after["workspace_id"]) == ("accepted", None)


def two_supervisors(h):
    """As supervised_rota, where the duty asks for no named pairs and a second supervisor is on it."""
    giver, taker, trainee = h.seed["people"]
    identity(h, "staff_two", ["staff"], taker)
    with transaction(h.app.state.engine, write=True) as db:
        second = m.Person(organisation_id=h.seed["organisation_id"], display_name="Fictional second supervisor")
        add_department_people(h, db, [second])
        base = {"department_id": h.seed["department_id"], "person_id": second.id, "starts_on": date(2020, 1, 1)}
        db.add_all([m.Membership(category_id=h.seed["category"], **base), m.Eligibility(service_id=h.seed["services"][0], **base),
                    m.CapabilityGrant(capability_id=h.seed["supervisor_capability"], granted_by=h.seed["identities"]["credentialer"],
                                      evidence="Synthetic", **base)])
        other = second.id
    typ = h.configure("assignment_types", {"name": "Synthetic clinic without pairs", "starts_on": "2020-01-01", "definition": {
        "supervision": {"trainee_category_ids": [h.seed["trainee_category"]], "capability_id": h.seed["supervisor_capability"],
                        "trainees_per_supervisor": 2, "require_pairing": False}}})["record"]
    seat = dict(zip(("start", "end"), DAY))
    w = fast_shift(h, fast_workspace(h), *DAY, typ=typ["id"], people=[
        {**seat, "person_id": giver, "participation": "supervisor"}, {**seat, "person_id": other, "participation": "supervisor"},
        {**seat, "person_id": trainee, "participation": "trainee", "supervisor_person_id": giver}])["workspace"]
    w = fast_shift(h, w, *LATER, people=[taker])["workspace"]
    pid = fast_publish(h, w)["publication_id"]
    shifts = sorted(h.get("coordinator", "/api/publications/" + pid)["snapshot"]["shifts"], key=lambda s: s["start"])
    return pid, {p["person_id"]: p["id"] for s in shifts for p in s["participants"]}


@pytest.mark.parametrize("kind", ["give", "exchange"])
@pytest.mark.parametrize("before", ["offer", "answer", "confirm", "prepare"])
def test_nobody_takes_the_duty_who_cannot_take_over_the_trainee_also_without_named_pairs(h, kind, before):  # noqa: F811
    """The second supervisor is enough for the duty, but nobody decided to give them the trainee."""
    giver, taker, _ = h.seed["people"]
    pid, seats = two_supervisors(h)

    def loses(step):
        if step == before:
            with transaction(h.app.state.engine, write=True) as db:
                may_no_longer_supervise(db, h, taker)
        return 422 if step == before else 200
    offer = {"kind": kind, "publication_id": pid, "assignment_id": seats[giver], "recipient_person_id": taker,
             "expires_at": (m.now() + timedelta(days=1)).isoformat(), "reason": ""}
    row = None
    for step, send in (("offer", lambda status: h.command("staff", "swap.offer", offer, status=status)),
                       ("answer", lambda status: transition(h, row, "accept", "staff_two", status=status) if kind == "give" else
                        transition(h, row, "counteroffer", "staff_two", {"assignment_id": seats[taker], "reason": ""}, status=status)),
                       ("confirm", lambda status: transition(h, row, "confirm", status=status)),
                       ("prepare", lambda status: transition(h, row, "prepare", "coordinator", status=status))):
        status = loses(step)
        reply = send(status)
        if status == 422:
            break
        row = reply["swap"]
    if step == "prepare":
        assert reply["error"]["message"] + "." == swaps.NO_SUPERVISOR
        return
    assert reply["error"]["details"]["findings"] == [{"code": swaps.COLLEAGUE_NOT_FREE, "message": swaps.COLLEAGUE_NOT_FREE_MESSAGE}]
    if step == "offer":
        path = f"/api/swaps/options?kind={kind}&assignment_id={seats[giver]}&recipient_id={taker}"
        assert next(choice for choice in h.get("staff", path)["recipients"] if choice["id"] == taker)["eligible"] is False
        identity(h, "coordinator_staff", ["staff", "coordinator"], giver)
        exact = next(choice for choice in h.get("coordinator_staff", path)["recipients"] if choice["id"] == taker)
        assert "SUPERVISION_PAIRING" in {f["code"] for f in exact["findings"]}


def test_a_colleague_of_a_rank_that_may_not_supervise_the_trainee_is_refused_beside_a_second_supervisor(h):  # noqa: F811
    """The trainee is not left without a named supervisor and not given to the second one: the duty stays as it is."""
    giver, taker, trainee = h.seed["people"]
    pid, seats = two_supervisors(h)
    h.policy({"kind": "supervision_limit", "mode": "allowed_ranks", "trainee_category_ids": [h.seed["trainee_category"]]}, {"person_id": taker})
    refused = give(h, pid, seats[giver], taker, status=422)["error"]["details"]["findings"]
    assert refused == [{"code": swaps.COLLEAGUE_NOT_FREE, "message": swaps.COLLEAGUE_NOT_FREE_MESSAGE}]
    identity(h, "coordinator_staff", ["staff", "coordinator"], giver)
    exact = next(choice for choice in h.get("coordinator_staff", f"/api/swaps/options?kind=give&assignment_id={seats[giver]}&recipient_id={taker}")["recipients"]
                 if choice["id"] == taker)["findings"]
    assert [(f["code"], f["message"]) for f in exact] == [("SUPERVISION_RANK", "The trainee and the supervisor on this duty may not be paired.")]
    shifts = h.get("coordinator", "/api/publications/" + pid)["snapshot"]["shifts"]
    assert {p["person_id"]: p["supervisor_person_id"] for s in shifts for p in s["participants"]}[trainee] == giver


def test_when_the_automatic_preparation_is_refused_all_read_the_true_reason(h, monkeypatch):  # noqa: F811
    giver, taker, _ = h.seed["people"]
    pid, seats, _ = supervised_rota(h)
    swap_automation(h, prepare=True, publish=False)
    prepare = swaps.automatically_prepare

    def after_the_agreement(db, row, **options):
        may_no_longer_supervise(db, h, taker)
        return prepare(db, row, **options)
    monkeypatch.setattr(swaps, "automatically_prepare", after_the_agreement)
    row = agreed(h, pid, seats[giver], taker)
    assert (row["status"], row["workspace_id"]) == ("accepted", None)
    audience_ready(h)
    for role in ("staff", "staff_two", "approver", "coordinator"):
        read = h.get(role, "/api/swaps/" + row["id"])
        expected = swaps.NO_SUPERVISOR.rstrip(".") if role in ("approver", "coordinator") else swaps.SWAP_REFUSED_MESSAGE
        assert read["swap"]["prepare_refusal"]["message"] == expected
        assert [event["reason"] for event in read["events"] if event["action"] == "prepare_refused"] == [expected]
        assert [n["title"] for n in notices(h, role)].count("Give-away needs coordinator attention") == 1
    assert ended_notices(h, "staff") == ended_notices(h, "staff_two") == []


def test_after_another_publication_it_ends_and_both_hear_the_true_reason_once(h):  # noqa: F811
    giver, taker, _ = h.seed["people"]
    pid, seats, _ = supervised_rota(h)
    swap_automation(h, prepare=True, publish=False)
    row = agreed(h, pid, seats[giver], taker)
    assert row["status"] == "reviewing"
    audience_ready(h)
    with transaction(h.app.state.engine, write=True) as db:
        may_no_longer_supervise(db, h, taker)
    shifts = h.get("coordinator", "/api/publications/" + pid)["snapshot"]["shifts"]
    other_duty, = next(s for s in shifts if len(s["participants"]) == 1)["participants"]
    change_published_by_a_person(h, pid, other_duty["id"], person_id=giver)
    audience_ready(h)
    assert newest(h, row["id"])["status"] == "withdrawn"
    for role in ("staff", "staff_two", "approver"):
        ended, = ended_notices(h, role)
        assert swaps.NO_SUPERVISOR in ended["message"]
        assert not [name for name in names(h) if name in ended["title"] + ended["message"]]


@pytest.mark.parametrize("gives", ["supervisor", "trainee"])
def test_the_colleague_comes_in_their_own_role_and_with_none_of_the_overtime(h, gives):  # noqa: F811
    """The place was the trainee's: whoever takes it is no trainee there and gets no supervisor, and the supervisor hears
    that they supervise nobody now. Of a supervisor's place only the trainee comes along."""
    giver, taker, trainee = h.seed["people"]
    pid, seats, _ = supervised_rota(h, overtime=True)
    assert all(p["overtime"] for p in on_the_day(h, pid))
    row = agreed(h, pid, seats[giver if gives == "supervisor" else trainee], taker, giver="staff" if gives == "supervisor" else "staff_three")
    new = h.publish(transition(h, row, "prepare", "coordinator")["workspace"])["publication_id"]
    now = {p["person_id"]: (p["participation"], p["overtime"], p["supervisor_person_id"]) for p in on_the_day(h, new)}
    if gives == "supervisor":
        assert now == {taker: ("supervisor", False, None), trainee: ("trainee", True, taker)}
        return
    assert now == {giver: ("supervisor", True, None), taker: ("supervisor", False, None)}
    assert "supervisor" not in notice(h, new, "staff_two")["message"]
    assert "you no longer supervise a trainee" in notice(h, new, "staff")["message"]
