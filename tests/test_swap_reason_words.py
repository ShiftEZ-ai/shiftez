"""What both people of a swap read about why it was refused or ended: the same words, whatever else is the case that day."""
from datetime import date, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from .governance_support import add_department_people, identity, swap_automation, transition
from .test_agreed_swap_continuation import ended_notices, newest, notices, watched
from .test_give_away_with_trainee import DAY, LATER, may_no_longer_supervise
from .test_open_swaps import audience_ready
from .test_staff_swaps import _w2a_swaps_sqlite_pool, fixed_clock, h, manual_swap_workflow  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace

WAITS = "Swaps wait until the rota has been corrected."


class Clinic:
    """One supervised duty: S with their trainee T, and R with theirs, P. The colleague C and the trainee N come from outside."""

    def __init__(self, h, gives):  # noqa: F811
        self.h, self.ids = h, dict(zip("SCT", h.seed["people"]))
        with transaction(h.app.state.engine, write=True) as db:
            for name, rank in (("R", "category"), ("P", "trainee_category"), ("N", "trainee_category")):
                person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Fictional " + name)
                add_department_people(h, db, [person])
                base = {"department_id": h.seed["department_id"], "person_id": person.id, "starts_on": date(2020, 1, 1)}
                db.add_all([m.Membership(category_id=h.seed[rank], **base), m.Eligibility(service_id=h.seed["services"][0], **base)])
                if name == "R":
                    db.add(m.CapabilityGrant(capability_id=h.seed["supervisor_capability"], evidence="Synthetic",
                                             granted_by=h.seed["identities"]["credentialer"], **base))
                self.ids[name] = person.id
        self.giver, self.taker = ("S", "C") if gives == "a supervisor" else ("T", "N")
        self.sign_in = {self.giver: "staff" if self.giver == "S" else "staff_giver", self.taker: "staff_taker"}
        for name, role in self.sign_in.items():
            if role != "staff":
                identity(h, role, ["staff"], self.ids[name])
        typ = h.configure("assignment_types", {"name": "Synthetic supervised clinic", "starts_on": "2020-01-01", "definition": {
            "supervision": {"trainee_category_ids": [h.seed["trainee_category"]], "capability_id": h.seed["supervisor_capability"],
                            "trainees_per_supervisor": 1, "require_pairing": True}}})["record"]
        seat = dict(zip(("start", "end"), DAY))
        w = fast_shift(h, fast_workspace(h), *DAY, typ=typ["id"], people=[
            {**seat, "person_id": self.ids[name], "participation": "trainee" if under else "supervisor",
             "supervisor_person_id": self.ids[under] if under else None} for name, under in (("S", None), ("T", "S"), ("R", None), ("P", "R"))])["workspace"]
        w = fast_shift(h, w, *LATER, people=[self.ids[self.taker]])["workspace"]
        self.publication = fast_publish(h, w)["publication_id"]
        self.shifts = sorted(h.get("coordinator", "/api/publications/" + self.publication)["snapshot"]["shifts"], key=lambda s: s["start"])

    def agree(self):
        seat = next(p["id"] for p in self.shifts[0]["participants"] if p["person_id"] == self.ids[self.giver])
        row = self.h.command(self.sign_in[self.giver], "swap.offer", {"kind": "give", "publication_id": self.publication,
            "assignment_id": seat, "recipient_person_id": self.ids[self.taker],
            "expires_at": (m.now() + timedelta(days=1)).isoformat(), "reason": ""})["swap"]
        row = transition(self.h, row, "accept", self.sign_in[self.taker])["swap"]
        return transition(self.h, row, "confirm", self.sign_in[self.giver])["swap"]

    def happens(self, *causes):
        for cause in causes:
            if cause == "a rule":
                self.h.policy({"kind": "min_rest", "hours": 24})
            elif cause.endswith(" not qualified"):
                with transaction(self.h.app.state.engine, write=True) as db:
                    may_no_longer_supervise(db, self.h, self.ids[cause[0]])
                    db.get(m.Organisation, self.h.seed["organisation_id"]).input_revision += 1
            else:
                self.h.command("coordinator", "availability.record", {"person_id": self.ids[cause], "kind": "recorded_leave",
                    "start": DAY[0], "end": DAY[1], "private_reason": "Synthetic private cause"})

    def read(self, swap_id, titles):
        """{who: everything the two read about it}: on the swap, in its history and in the Inbox, with how many notices of
        swaps they have by now."""
        found = {}
        for name, role in self.sign_in.items():
            read = self.h.get(role, "/api/swaps/" + swap_id)
            found[name] = [read["swap"]["prepare_refusal"], [event["reason"] for event in read["events"] if event["action"] in ("prepare_refused", "ended")],
                           [n["message"] for n in notices(self.h, role) if n["title"].endswith(titles)],
                           (read["swap"]["status"], read["swap"]["effective_status"], [n["title"] for n in notices(self.h, role)])]
        return found


def refused(pool, gives, *causes):
    """What is read once the preparation is refused, by hand and by itself."""
    clinic = Clinic(pool.prepare_test(), gives)
    row = clinic.agree()
    clinic.happens(*causes)
    by_hand = transition(clinic.h, row, "prepare", "coordinator", status=422)["error"]["message"]
    with transaction(clinic.h.app.state.engine, write=True) as db:
        swaps.automatically_prepare(db, db.get(m.SwapRequest, row["id"]))
    audience_ready(clinic.h)
    return by_hand, clinic.read(row["id"], " needs coordinator attention")


def ended(pool, gives, *causes):
    """What is read once the worker has checked the swap again: by the two, and by whoever decides."""
    clinic = Clinic(pool.prepare_test(), gives)
    swap_automation(clinic.h, prepare=True, publish=False)
    row = clinic.agree()
    assert row["status"] == "reviewing"
    audience_ready(clinic.h)
    clinic.happens(*causes)
    assert watched(clinic.h) == 1
    audience_ready(clinic.h)
    swap = newest(clinic.h, row["id"])
    assert swap["status"] == "withdrawn"
    decides = {role: ended_notices(clinic.h, role)[0]["message"] for role in ("approver", "coordinator")}
    return clinic.read(swap["id"], " ended"), decides


@pytest.mark.parametrize("gives,plain,more", [
    ("a supervisor", ("a rule",), ("C",)), ("a supervisor", ("a rule",), ("R",)), ("a trainee", ("a rule",), ("S",)),
    ("a supervisor", ("R not qualified",), ("R",)), ("a trainee", ("S not qualified",), ("S",)),
    ("a supervisor", ("C not qualified",), ("C not qualified", "C")), ("a supervisor", ("C not qualified",), ("C not qualified", "R"))])
def test_a_refused_preparation_reads_the_same(_w2a_swaps_sqlite_pool, h, gives, plain, more):  # noqa: F811
    by_hand, read = refused(_w2a_swaps_sqlite_pool, gives, *plain)
    assert (by_hand, read) == refused(_w2a_swaps_sqlite_pool, gives, *more)
    assert (swaps.NO_SUPERVISOR.rstrip(".") in str(read)) == ("C not qualified" in plain)
    assert all(refusal and events and inbox for refusal, events, inbox, _ in read.values())


@pytest.mark.parametrize("gives,other", [("a supervisor", "R"), ("a trainee", "S")])
def test_a_problem_with_somebody_else_reads_the_same_whatever_it_is(_w2a_swaps_sqlite_pool, h, gives, other):  # noqa: F811
    """One answer for a supervisor who is not in the swap: away, or no longer allowed to supervise."""
    read, decides = ended(_w2a_swaps_sqlite_pool, gives, other)
    for _, (reason,), (message,), _ in read.values():
        assert reason == WAITS and WAITS in message
    assert all(WAITS in message for message in decides.values())
    assert (read, decides) == ended(_w2a_swaps_sqlite_pool, gives, other + " not qualified")


@pytest.mark.parametrize("away,same", [("R", "SC"), ("C", "S")])
def test_a_reason_about_the_two_reads_the_same(_w2a_swaps_sqlite_pool, h, away, same):  # noqa: F811
    """Whoever is away themselves can read that as another reason."""
    plain, _ = ended(_w2a_swaps_sqlite_pool, "a supervisor", "C not qualified")
    more, _ = ended(_w2a_swaps_sqlite_pool, "a supervisor", "C not qualified", away)
    assert {name: plain[name] for name in same} == {name: more[name] for name in same}
    assert swaps.NO_SUPERVISOR in str(plain["S"])
