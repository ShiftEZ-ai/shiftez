"""What both people of a swap read about why it was refused or ended: the same words, whatever else is the case that day."""
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning, swaps
from packages.domain.time import aware
from .legacy_lead import historical_type
from .governance_support import add_department_people, identity, swap_automation, transition
from .test_assignment_override_reason import event_row, resident
from .test_agreed_swap_continuation import ended_notices, newest, notices, watched
from .test_cross_rota_scoped_rest_safety import published_elsewhere
from .test_give_away_with_trainee import DAY, LATER, may_no_longer_supervise
from .test_older_problems_stop import switch_older_problems
from .test_open_swaps import audience_ready
from .test_staff_swaps import _seed_ticks, _w2a_swaps_sqlite_pool, fixed_clock, h, manual_swap_workflow  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace

WAITS = "Swaps wait until the rota has been corrected."
EVENING = ("2026-10-05T16:00:00+02:00", "2026-10-05T20:00:00+02:00")


def everybody(h):  # noqa: F811
    """{name: id}: S, C, T and R have the skill to supervise, P and N are trainees by rank, H is neither."""
    ids = dict(zip("SCT", h.seed["people"]))
    with transaction(h.app.state.engine, write=True) as db:
        for name, rank in (("R", "category"), ("P", "trainee_category"), ("N", "trainee_category"), ("H", "category")):
            person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Fictional " + name)
            add_department_people(h, db, [person])
            base = {"department_id": h.seed["department_id"], "person_id": person.id, "starts_on": date(2020, 1, 1)}
            db.add_all([m.Membership(category_id=h.seed[rank], **base), m.Eligibility(service_id=h.seed["services"][0], **base)])
            if name == "R":
                db.add(m.CapabilityGrant(capability_id=h.seed["supervisor_capability"], evidence="Synthetic",
                                         granted_by=h.seed["identities"]["credentialer"], **base))
            ids[name] = person.id
    return ids


class Clinic:
    """One supervised duty: S with their trainee T, and R with theirs, P. The colleague C and the trainee N come from outside."""

    def __init__(self, h, gives, kind="give", more=False, skills=0, r_by=None):  # noqa: F811
        """`more`: C also works the next evening, and H has a duty elsewhere at the time of the supervised one. `skills`: so many
        on that duty need the skill that S, R, T and C have.
        `r_by`: nobody chose the role of R, who supervises there by skill ("skill"), or whom Auto-schedule placed ("auto")."""
        self.h, self.ids, self.kind = h, everybody(h), kind
        self.giver, self.taker = ("S", "C") if gives == "a supervisor" else ("T", "N")
        self.sign_in = {self.giver: "staff" if self.giver == "S" else "staff_giver", self.taker: "staff_taker"}
        for name, role in self.sign_in.items():
            if role != "staff":
                identity(h, role, ["staff"], self.ids[name])
        typ = h.configure("assignment_types", {"name": "Synthetic supervised clinic", "starts_on": "2020-01-01", "definition": {
            "supervision": {"trainee_category_ids": [h.seed["trainee_category"]], "capability_id": h.seed["supervisor_capability"],
                            "trainees_per_supervisor": 1, "require_pairing": True},
            **({"requirements": [{"from_minute": 0, "to_minute": None, "minimum": 1, "target": 1, "maximum": 6, "distinct_capability_seats": False,
                                  "capabilities": [{"capability_id": h.seed["supervisor_capability"], "minimum": skills}]}]} if skills else {})}})["record"]
        seat = dict(zip(("start", "end"), DAY))
        w = fast_shift(h, fast_workspace(h), *DAY, typ=typ["id"], people=[
            {**seat, "person_id": self.ids[name], "participation": "trainee" if under else "staff" if r_by and name == "R" else "supervisor",
             "supervisor_person_id": self.ids[under] if under else None} for name, under in (("S", None), ("T", "S"), ("R", None), ("P", "R"))])["workspace"]
        if r_by == "auto":
            with transaction(h.app.state.engine, write=True) as db:
                place = db.scalar(select(m.Assignment).where(m.Assignment.person_id == self.ids["R"]))
                place.participation, place.source = "supervisor", "auto_schedule"
        w = fast_shift(h, w, *LATER, people=[self.ids[self.taker]])["workspace"]
        if more:
            w = fast_shift(h, w, *EVENING, people=[self.ids["C"]])["workspace"]
            w = fast_shift(h, w, *DAY, location=1, people=[self.ids["H"]])["workspace"]
        self.publication = fast_publish(h, w)["publication_id"]
        self.shifts = sorted(h.get("coordinator", "/api/publications/" + self.publication)["snapshot"]["shifts"], key=lambda s: s["start"])

    def seat(self, name, at=DAY):
        shifts = self.h.get("coordinator", "/api/publications/" + self.publication)["snapshot"]["shifts"]
        return next(p["id"] for s in shifts if aware(s["start"]) == aware(at[0]) for p in s["participants"] if p["person_id"] == self.ids[name])

    def offer(self):
        return self.h.command(self.sign_in[self.giver], "swap.offer", {"kind": self.kind, "publication_id": self.publication,
            "assignment_id": self.seat(self.giver), "recipient_person_id": self.ids[self.taker],
            "expires_at": (m.now() + timedelta(days=1)).isoformat(), "reason": ""})["swap"]

    def answer(self, row, status=200):
        if self.kind == "give":
            return transition(self.h, row, "accept", self.sign_in[self.taker], status=status)
        return transition(self.h, row, "counteroffer", self.sign_in[self.taker], {"assignment_id": self.seat(self.taker, LATER), "reason": ""}, status=status)

    def agree(self):
        return transition(self.h, self.answer(self.offer())["swap"], "confirm", self.sign_in[self.giver])["swap"]

    def happens(self, *causes):
        for cause in causes:
            if cause == "a rule":
                self.h.policy({"kind": "min_rest", "hours": 30})  # C works the next day
            elif cause == "a duty then":
                there = next(s for s in self.shifts if self.ids["H"] in {p["person_id"] for p in s["participants"]})
                staged = self.h.command("coordinator", "publication.change", {"kind": "add", "shift_id": there["id"], "person_id": self.ids["C"],
                                                                             "reason": "Synthetic second person"}, target=self.publication)
                sent = self.h.command("coordinator", "publication.changes.submit", {"reason": "Review"}, target=self.publication,
                                      revision=staged["workspace"]["revision"])
                approved = self.h.lifecycle(sent["workspace"], "approve", "approver")["workspace"]
                self.publication = self.h.lifecycle(approved, "publish")["publication_id"]
            elif isinstance(cause, tuple):
                hinder(self.h, self.ids[cause[0]], cause[1])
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
    assert (swaps.NO_SUPERVISOR.rstrip(".") in by_hand) == ("C not qualified" in plain)
    assert all(refusal == {"code": "SWAP_INELIGIBLE", "message": swaps.SWAP_REFUSED_MESSAGE}
               and events == [swaps.SWAP_REFUSED_MESSAGE] and inbox for refusal, events, inbox, _ in read.values())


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


def hinder(h, person, kind):  # noqa: F811
    """`person` cannot take the duty of that day, for one of the reasons that nobody else may tell apart."""
    if kind == "leave":
        h.command("coordinator", "availability.record", {"person_id": person, "kind": "recorded_leave", "start": DAY[0], "end": DAY[1],
                                                         "private_reason": "Synthetic private cause"})
    elif kind == "protected time":
        h.policy({"kind": "restriction", "weekdays": [6], "start_time": "08:00", "end_time": "12:00"}, {"person_id": person})
    elif kind == "an event":
        event_row(h, settings={"blocks_duties": True}, audience={"person_ids": [person]})
    else:
        _, value, _ = resident(h, "allowed", create=False)
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.Rotation(department_id=h.seed["department_id"], **{**value, "person_id": person,
                "starts_on": date(2026, 10, 4), "ends_on": date(2026, 10, 5)}, department_available=False))
            db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1


@pytest.mark.parametrize("step", ["offer", "answer", "confirm", "prepare"])
@pytest.mark.parametrize("kind", ["leave", "an event", "another programme"])
def test_every_hindrance_of_the_colleague_reads_the_same(_w2a_swaps_sqlite_pool, h, kind, step):  # noqa: F811
    """At each step, and in the list of colleagues: as protected time does, which is one of them."""
    def said(kind):
        clinic = Clinic(_w2a_swaps_sqlite_pool.prepare_test(), "a supervisor")
        seat = next(p["id"] for p in clinic.shifts[0]["participants"] if p["person_id"] == clinic.ids["S"])
        offer = {"kind": "give", "publication_id": clinic.publication, "assignment_id": seat, "recipient_person_id": clinic.ids["C"],
                 "expires_at": (m.now() + timedelta(days=1)).isoformat(), "reason": ""}
        row = None
        for at, send in (("offer", lambda status: clinic.h.command("staff", "swap.offer", offer, status=status)),
                         ("answer", lambda status: transition(clinic.h, row, "accept", "staff_taker", status=status)),
                         ("confirm", lambda status: transition(clinic.h, row, "confirm", status=status)),
                         ("prepare", lambda status: transition(clinic.h, row, "prepare", "coordinator", status=status))):
            if at == step:
                hinder(clinic.h, clinic.ids["C"], kind)
                break
            row = send(200)["swap"]
        refused = send(422)["error"]
        listed = clinic.h.get("staff", f"/api/swaps/options?kind=give&assignment_id={seat}")["recipients"] if at == "offer" else []
        return (refused["code"], refused["message"], None if at == "prepare" else refused["details"],
                [{key: value for key, value in choice.items() if key not in ("id", "display_name")} for choice in listed if choice["id"] == clinic.ids["C"]])
    code, message, details, listed = said(kind)
    if step == "answer":
        # Answering as the hindered colleague themselves names their own reason.
        assert code == "SWAP_INELIGIBLE" and details["findings"] and message == details["findings"][0]["message"]
        return
    assert (code, message, details, listed) == said("protected time")
    if step != "prepare":
        assert message == swaps.COLLEAGUE_NOT_FREE_MESSAGE and [f["message"] for f in details["findings"]] == [message]
        assert all(choice["message"] == message for choice in listed) and bool(listed) == (step == "offer")


ABSENCES = ("leave", "protected time", "an event", "another programme")
OF_THE_TWO = {"too little rest": "a rule", "not qualified": "C not qualified", "not free": ("C", "leave"), "a duty then": "a duty then"}


def starting_swap(pool, kind, step, skills, r_by):
    """Restore the offered or agreed swap before introducing any of the competing reasons."""
    def build(target):
        clinic = Clinic(target, "a supervisor", kind, more=True, skills=skills, r_by=r_by)
        if step == "ended":
            swap_automation(target, prepare=True, publish=False)
            row = clinic.agree()
            audience_ready(target)
        else:
            row = clinic.offer()
        clinic.h = None  # Only copy the clinic data. Each comparison needs a fresh app and clients.
        return clinic, row

    harness = pool.prepare_test()
    clinic, row = pool.restore((starting_swap, kind, step, skills, r_by), build, clock_context=_seed_ticks)
    clinic.h = harness
    return clinic, row


def test_a_repeat_starts_from_the_same_offer_without_the_previous_leave(_w2a_swaps_sqlite_pool):
    def offered():
        return starting_swap(_w2a_swaps_sqlite_pool, "give", "offer and answer", 0, None)

    clinic, row = offered()
    first_app = clinic.h.app
    clinic.happens(("C", "leave"))
    assert clinic.answer(row, status=422)["error"]["code"] == "SWAP_INELIGIBLE"
    recipient = clinic.ids.pop("C")

    fresh, again = offered()
    assert fresh.h.app is not first_app and fresh.ids["C"] == recipient
    assert again == row
    assert fresh.answer(again)["swap"]["id"] == row["id"]


def told(pool, kind, step, *causes, skills=0, r_by=None):
    """Whatever the two read at this step: in the list of colleagues and at the answer, or once the agreed swap has ended."""
    clinic, row = starting_swap(pool, kind, step, skills, r_by)
    h = clinic.h  # noqa: F811
    if step == "ended":
        clinic.happens(*causes)
        watched(h)
        audience_ready(h)
        swap = newest(h, row["id"])
        assert swap["status"] == "withdrawn"
        history = {name: [item.get("reason") for item in h.get(role, "/api/requests/all?id=" + swap["id"])["history"]] for name, role in clinic.sign_in.items()}
        return clinic.read(swap["id"], " ended"), history
    clinic.happens(*causes)
    row = newest(h, row["id"])
    options = h.get("staff", f"/api/swaps/options?kind={kind}&assignment_id={clinic.seat('S')}")
    if (kind, *causes[:1]) == ("exchange", "a duty then"):  # that very duty can be given in return, so the list offers it
        return None, None, clinic.answer(row, status=422)["error"]
    listed, = [{key: value for key, value in choice.items() if key != "id"} for choice in options["recipients"] if choice["id"] == clinic.ids["C"]]
    return listed, options["no_eligible_recipients_reason"], clinic.answer(row, status=422)["error"]


@pytest.fixture(scope="module")
def without_it():
    """What the two read without the absence, once for each reason."""
    return {}


@pytest.mark.parametrize("absence", ABSENCES)
@pytest.mark.parametrize("step", ["offer and answer", "ended"])
@pytest.mark.parametrize("kind", ["give", "exchange"])
@pytest.mark.parametrize("reason", list(OF_THE_TWO))
def test_a_reason_that_concerns_the_two_colleagues_is_the_only_one_they_read(_w2a_swaps_sqlite_pool, h, without_it, reason, kind, step, absence):  # noqa: F811
    """The whole text is the same, whatever else is the case with somebody who is not in the swap."""
    key = (reason, kind, step)
    if key not in without_it:
        without_it[key] = told(_w2a_swaps_sqlite_pool, kind, step, OF_THE_TWO[reason])
    both = told(_w2a_swaps_sqlite_pool, kind, step, OF_THE_TWO[reason], ("R", absence))
    assert both == without_it[key] and WAITS not in str(both)


@pytest.mark.parametrize("absence", ABSENCES)
@pytest.mark.parametrize("step", ["offer and answer", "ended"])
def test_with_no_reason_of_their_own_they_read_the_neutral_sentence(_w2a_swaps_sqlite_pool, h, step, absence):  # noqa: F811
    read = told(_w2a_swaps_sqlite_pool, "give", step, ("R", absence))
    if step == "ended":
        assert all(reason == WAITS for _, (reason,), _, _ in read[0].values())
        return
    listed, _, answer = read
    neutral = [{"code": "SWAP_WAITS", "message": WAITS}]
    assert listed["message"] == swaps.COLLEAGUE_NOT_FREE_MESSAGE
    assert listed["findings"] == [{"code": swaps.COLLEAGUE_NOT_FREE, "message": listed["message"]}]
    assert (answer["message"], answer["details"]["findings"]) == (WAITS, neutral)


@pytest.mark.parametrize("kind", ["give", "exchange"])
def test_a_duty_at_that_time_is_named_with_its_time_and_nothing_that_follows_from_it(_w2a_swaps_sqlite_pool, h, kind):  # noqa: F811
    listed, _, answer = told(_w2a_swaps_sqlite_pool, kind, "offer and answer", "a duty then")
    if listed is not None:
        assert listed["findings"] == [{"code": swaps.COLLEAGUE_NOT_FREE, "message": swaps.COLLEAGUE_NOT_FREE_MESSAGE}]
        assert listed["message"] == swaps.COLLEAGUE_NOT_FREE_MESSAGE
    said, = answer["details"]["findings"]
    assert said["code"] == "TIME_OVERLAP" and "another duty Sun 04 Oct 08:00." in said["message"] == answer["message"]


def test_a_duty_of_another_department_at_that_time_reads_as_not_free(_w2a_swaps_sqlite_pool, h):  # noqa: F811
    """Staff here cannot see that duty."""
    clinic = Clinic(_w2a_swaps_sqlite_pool.prepare_test(), "a supervisor")
    typ = clinic.h.configure("assignment_types", {"name": "Synthetic duty elsewhere", "starts_on": "2020-01-01", "definition": {}})["record"]["id"]
    published_elsewhere(clinic.h, ("Rota elsewhere", ("2026-10-04", "2026-10-11"), DAY, typ), clinic.ids["C"])
    options = clinic.h.get("staff", f"/api/swaps/options?kind=give&assignment_id={clinic.seat('S')}")
    choice = next(choice for choice in options["recipients"] if choice["id"] == clinic.ids["C"])
    safe = {"code": swaps.COLLEAGUE_NOT_FREE, "message": swaps.COLLEAGUE_NOT_FREE_MESSAGE}
    assert (choice["eligible"], choice["message"], choice["findings"]) == (False, safe["message"], [safe])
    assert "elsewhere" not in str(options)


@pytest.mark.parametrize("absence", ABSENCES)
@pytest.mark.parametrize("kind", ["give", "exchange"])
@pytest.mark.parametrize("r_by", ["skill", "auto"])
def test_a_supervisor_whose_role_nobody_chose_is_as_little_their_reason(_w2a_swaps_sqlite_pool, h, without_it, r_by, kind, absence):  # noqa: F811
    """R is stored as staff where a planner placed them, and supervises by skill: away, they are still about somebody else."""
    key = (r_by, kind)
    if key not in without_it:
        without_it[key] = told(_w2a_swaps_sqlite_pool, kind, "offer and answer", "a rule", r_by=r_by)
    assert told(_w2a_swaps_sqlite_pool, kind, "offer and answer", "a rule", ("R", absence), r_by=r_by) == without_it[key]
    assert "too little rest" in str(without_it[key]) and "supervision" not in str(without_it[key])
    alone = told(_w2a_swaps_sqlite_pool, kind, "offer and answer", ("R", absence), r_by=r_by)
    assert WAITS in str(alone) and "supervision" not in str(alone)


@pytest.mark.parametrize("kind", ["give", "exchange"])
def test_the_colleagues_own_protected_time_is_said_alone_on_a_duty_that_lacks_a_supervisor(_w2a_swaps_sqlite_pool, h, kind):  # noqa: F811
    listed, _, refused = told(_w2a_swaps_sqlite_pool, kind, "offer and answer", ("C", "protected time"), ("R", "leave"), r_by="skill")
    own = [{"code": swaps.COLLEAGUE_NOT_FREE, "message": swaps.COLLEAGUE_NOT_FREE_MESSAGE}]
    assert (listed["findings"], listed["message"]) == (own, swaps.COLLEAGUE_NOT_FREE_MESSAGE)
    # Answering as C names C's own protected time alone, never R's leave or missing supervision.
    assert [f["code"] for f in refused["details"]["findings"]] == ["RESTRICTION"] and "supervision" not in str(refused)


@pytest.mark.parametrize("absence", ABSENCES)
@pytest.mark.parametrize("on_duty,refused", [("PR", "N"), ("SRP", "H")], ids=["a trainee gives", "a supervisor gives"])
def test_who_supervises_by_skill_and_is_away_is_no_reason_of_the_two(h, on_duty, refused, absence):  # noqa: F811
    """All roles by rank and skill. The first on the duty gives it away; R supervises there too. While R is away nobody can take
    it, and nobody reads that supervision is missing. That C, who may supervise, is refused too is only today's answer: a problem
    that the rota had before stops every swap."""
    ids, giver = everybody(h), on_duty[0]
    for name, role in ((giver, "staff_giver"), ("C", "staff_taker"), (refused, "staff_other")):
        if name != "S":
            identity(h, role, ["staff"], ids[name])
    typ = h.configure("assignment_types", {"name": "Synthetic clinic without pairs", "starts_on": "2020-01-01", "definition": {
        "supervision": {"trainee_category_ids": [h.seed["trainee_category"]], "capability_id": h.seed["supervisor_capability"],
                        "trainees_per_supervisor": 1, "require_pairing": False}}})["record"]
    w = fast_shift(h, fast_workspace(h), *DAY, typ=typ["id"], people=[ids[name] for name in on_duty])["workspace"]
    pid = fast_publish(h, w)["publication_id"]
    places = h.get("coordinator", "/api/publications/" + pid)["snapshot"]["shifts"][0]["participants"]
    assert {p["participation"] for p in places} == {"staff"}
    seat = next(p["id"] for p in places if p["person_id"] == ids[giver])

    def read():
        rows = h.get("staff" if giver == "S" else "staff_giver", f"/api/swaps/options?kind=give&assignment_id={seat}")["recipients"]
        return {name: (row["eligible"], [f["code"] for f in row["findings"]], row["message"]) for name in ("C", refused) for row in rows if row["id"] == ids[name]}
    assert read() == {"C": (True, [], None), refused: (True, [], None)}
    hinder(h, ids["R"], absence)
    # With older problems allowed by default, C (who may supervise) can take the seat without worsening the rota,
    # while `refused` still reads only the neutral wait. With the setting on, both wait without naming supervision.
    assert read() == {"C": (True, [], None), refused: (False, [swaps.COLLEAGUE_NOT_FREE], swaps.COLLEAGUE_NOT_FREE_MESSAGE)}
    switch_older_problems(h, True)
    assert read() == dict.fromkeys(("C", refused), (False, [swaps.COLLEAGUE_NOT_FREE], swaps.COLLEAGUE_NOT_FREE_MESSAGE))


@pytest.mark.parametrize("absence", ABSENCES)
@pytest.mark.parametrize("step", ["offer and answer", "ended"])
def test_a_skill_that_the_swap_takes_from_the_duty_concerns_the_two(_w2a_swaps_sqlite_pool, h, without_it, step, absence):  # noqa: F811
    """Three there need the skill. C has it no more: that is said, whatever else is the case with R, who has it too."""
    key = ("skill", step)
    if key not in without_it:
        without_it[key] = told(_w2a_swaps_sqlite_pool, "give", step, "C not qualified", skills=3)
    both = told(_w2a_swaps_sqlite_pool, "give", step, "C not qualified", ("R", absence), skills=3)
    assert both == without_it[key] and WAITS not in str(both)
    assert step == "ended" or "This swap would leave a duty without the required skills." in str(both)


@pytest.mark.parametrize("step", ["offer and answer", "ended"])
def test_a_skill_that_only_somebody_else_does_not_bring_that_day_is_no_reason_of_the_two(_w2a_swaps_sqlite_pool, h, step):  # noqa: F811
    read = told(_w2a_swaps_sqlite_pool, "give", step, ("R", "leave"), skills=3)
    assert WAITS in str(read) and "required skills" not in str(read)


def returns(pool, monkeypatch, duties, first):
    """What S reads about an exchange with C, who has these duties to give back; `first`: whose id comes first."""
    h = pool.prepare_test()  # noqa: F811
    s, c, t = h.seed["people"]
    w, numbered = fast_shift(h, fast_workspace(h), *DAY, people=[s])["workspace"], planning.command_id
    for place, name in enumerate(duties):
        day = [at.replace("-04T", f"-0{5 + place}T") for at in DAY]
        monkeypatch.setattr(planning, "command_id", lambda db, digit="05"[name != first]: digit + numbered(db)[1:])
        w = fast_shift(h, w, *day, people=[c, *{"shared": [s], "somebody away": [t]}.get(name, [])], service=name == "S not allowed")["workspace"]
        monkeypatch.setattr(planning, "command_id", numbered)
    pid = fast_publish(h, w)["publication_id"]
    identity(h, "staff_taker", ["staff"], c)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.Eligibility).where(m.Eligibility.person_id == s, m.Eligibility.service_id == h.seed["services"][1]))
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
    for place, name in enumerate(duties):
        if name.endswith("away"):
            h.command("coordinator", "availability.record", {"person_id": s if name == "S away" else t, "kind": "recorded_leave", "private_reason": "Synthetic",
                "start": DAY[0].replace("-04T", f"-0{5 + place}T"), "end": DAY[1].replace("-04T", f"-0{5 + place}T")})
    if "somebody away" in duties:
        switch_older_problems(h, True)
    shifts = sorted(h.get("coordinator", "/api/publications/" + pid)["snapshot"]["shifts"], key=lambda row: row["start"])
    assert min(shifts[1:], key=lambda row: row["id"]) is shifts[1 + duties.index(first)]
    seat = shifts[0]["participants"][0]["id"]
    identity(h, "planner", ["staff", "coordinator"], s)
    options = h.get("planner", f"/api/swaps/options?kind=exchange&assignment_id={seat}")
    listed, = [{key: value for key, value in choice.items() if key != "id"} for choice in options["recipients"] if choice["id"] == c]
    refused = h.command("planner", "swap.offer", {"kind": "exchange", "publication_id": pid, "assignment_id": seat, "recipient_person_id": c,
                                                "expires_at": (m.now() + timedelta(hours=1)).isoformat(), "reason": ""}, status=422)["error"]
    return listed, options["no_eligible_recipients_reason"], refused


@pytest.mark.parametrize("duties,codes", [
    (("shared", "somebody away"), [swaps.SWAP_WAITS]), (("shared", "S away"), ["UNAVAILABLE"]),
    (("somebody away", "S away"), ["UNAVAILABLE"]), (("shared",), ["DUPLICATE_PARTICIPATION"]),
    (("S not allowed", "S away"), ["NOT_ELIGIBLE", "UNAVAILABLE"]), (("S away", "S not allowed"), ["UNAVAILABLE", "NOT_ELIGIBLE"])])
def test_of_several_duties_to_give_back_the_reasons_never_follow_the_ids(_w2a_swaps_sqlite_pool, h, monkeypatch, duties, codes):  # noqa: F811
    """A duty that the reader works on already was never one to get back: it counts only where there is no other."""
    read, *again = [returns(_w2a_swaps_sqlite_pool, monkeypatch, duties, first) for first in duties]
    assert [f["code"] for f in read[0]["findings"]] == [f["code"] for f in read[2]["details"]["findings"]] == codes
    assert read[0]["message"] == read[0]["findings"][0]["message"] and all(other == read for other in again)


MADE, THERE = "made by the swap", "there before it"


@pytest.mark.parametrize("code,when", [
    # One person comes for one: somebody who counts as the other did leaves no head count short, and who does not is refused for that.
    ("COVERAGE_GAP", THERE), *((code, when) for code in ("SCOPED_COVERAGE_GAP", "DISTINCT_PERSON_GAP", "LEAD_GAP") for when in (MADE, THERE))])
def test_what_a_duty_lacks_concerns_the_two_only_where_the_swap_makes_it(h, code, when):  # noqa: F811
    """S gives C a duty that T is on too. Made by the swap: C does not count as S did. There before it: T is away."""
    s, c, t = h.seed["people"]
    skill, other = h.seed["supervisor_capability"], h.seed["capability"]
    clauses = [{"capability_id": each, "minimum": 1} for each in (skill, other)] if code == "DISTINCT_PERSON_GAP" else []
    typ = historical_type(h, {"name": "Synthetic clinic", "starts_on": "2020-01-01", "definition": {
        "requirements": [{"from_minute": 0, "to_minute": None, "minimum": 2 if code == "COVERAGE_GAP" else 1, "target": None, "maximum": 6,
                          "distinct_capability_seats": bool(clauses), "capabilities": clauses}],
        **({"lead": {"minimum": 1, "maximum": None, "capability_ids": [skill], "category_ids": []}} if code == "LEAD_GAP" else {})}})
    w = fast_shift(h, fast_workspace(h), *DAY, typ=typ["id"], people=[
        {**dict(zip(("start", "end"), DAY)), "person_id": person, "team_lead": code == "LEAD_GAP" and person == (s if when == MADE else t)}
        for person in (s, t)])["workspace"]
    pid = fast_publish(h, w)["publication_id"]
    identity(h, "staff_taker", ["staff"], c)
    with transaction(h.app.state.engine, write=True) as db:
        if when == MADE and code != "SCOPED_COVERAGE_GAP":
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == c)):
                grant.revoked = True
        elif when == MADE:
            db.scalar(select(m.Membership).where(m.Membership.person_id == c)).category_id = h.seed["trainee_category"]
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
    if code == "SCOPED_COVERAGE_GAP":
        h.policy({"kind": "minimum_cover", "minimum": 2}, {"category_ids": [h.seed["category"]]})
    if when == THERE:
        hinder(h, t, "leave")
    seat = next(p["id"] for row in h.get("coordinator", "/api/publications/" + pid)["snapshot"]["shifts"] for p in row["participants"] if p["person_id"] == s)
    if when == THERE:
        # With older problems allowed by default, a qualified colleague is not stopped by a gap that was there before.
        listed = next(choice for choice in h.get("staff", f"/api/swaps/options?kind=give&assignment_id={seat}")["recipients"] if choice["id"] == c)
        assert listed["eligible"] is True
        switch_older_problems(h, True)
    reads_a_gap(h, {"publication_id": pid, "assignment_id": seat}, "staff", c, code, when)


def reads_a_gap(h, offer, role, taker, code, when):  # noqa: F811
    path = f"/api/swaps/options?kind=give&assignment_id={offer['assignment_id']}"
    listed = next(choice for choice in h.get(role, path)["recipients"] if choice["id"] == taker)
    refused = h.command(role, "swap.offer", {**offer, "kind": "give", "recipient_person_id": taker, "reason": "",
                                             "expires_at": (m.now() + timedelta(hours=1)).isoformat()}, status=422)["error"]
    # Staff read the one answer about the colleague; a coordinator reads the exact gap the swap would make.
    assert listed["message"] == swaps.COLLEAGUE_NOT_FREE_MESSAGE and refused["details"]["findings"] == listed["findings"]
    assert listed["findings"] == [{"code": swaps.COLLEAGUE_NOT_FREE, "message": swaps.COLLEAGUE_NOT_FREE_MESSAGE}]
    giver_person = next(p["person_id"] for row in h.get("coordinator", "/api/publications/" + offer["publication_id"])["snapshot"]["shifts"]
                        for p in row["participants"] if p["id"] == offer["assignment_id"])
    identity(h, "coordinator_staff", ["staff", "coordinator"], giver_person)
    exact = next(choice for choice in h.get("coordinator_staff", path)["recipients"] if choice["id"] == taker)
    if when == THERE:
        assert {f["code"] for f in exact["findings"]} == {swaps.SWAP_WAITS}
        return
    codes = [code, *(["LEAD_NOT_QUALIFIED"] if code == "LEAD_GAP" else [])]  # the lead's place goes along, and C may not lead
    words = "This swap fails a required scheduling check. Ask the coordinator to arrange cover."
    assert sorted((f["code"], f["message"]) for f in exact["findings"]) == [(each, words) for each in codes]


@pytest.mark.parametrize("when", [MADE, THERE])
def test_an_uneven_spread_of_trainees_concerns_the_two_only_where_the_swap_makes_it(h, when):  # noqa: F811
    """S and R have one trainee each. Made by the swap: T gives the duty to N, who is no trainee any more. There before it: P is away."""
    clinic = Clinic(h, "a trainee" if when == MADE else "a supervisor")
    if when == MADE:
        with transaction(h.app.state.engine, write=True) as db:
            db.scalar(select(m.Membership).where(m.Membership.person_id == clinic.ids["N"])).category_id = h.seed["category"]
            db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
    h.policy({"kind": "spread_evenly", "holder": "supervisors", "within": "session", "mode": "levelled", "maximum_gap": 0})
    if when == THERE:
        hinder(h, clinic.ids["P"], "leave")
    reads_a_gap(h, {"publication_id": clinic.publication, "assignment_id": clinic.seat(clinic.giver)}, clinic.sign_in[clinic.giver],
                clinic.ids[clinic.taker], "SUPERVISION_LEVEL", when)


def test_every_code_is_on_one_side():
    """About one of the two, about somebody else, or about the duty itself. The gaps are tried on real duties."""
    preview = object.__new__(swaps.Eligibility)
    preview.shifts = {"duty": {"participants": [{"person_id": who, "participation": "supervisor"} for who in ("GIVER", "THIRD")]}}
    preview.data, preview.handed, preview.changed, people = {}, {("duty", "HANDED")}, {"duty"}, {"GIVER", "TAKER"}

    def of_the_rota(code, person):
        return preview.of_the_rota({"code": code, "person_id": person, "shift_id": "duty"}, people)
    for code in set(swaps.AUDIENCE_WORDS) - swaps.GAPS - {swaps.SWAP_WAITS}:
        assert of_the_rota(code, "THIRD") and not of_the_rota(code, "HANDED"), code
        assert of_the_rota(code, "TAKER") == (code == "SUPERVISION_PAIRING"), code  # they come as a trainee, and THIRD cannot take them
        assert not of_the_rota(code, None), code
