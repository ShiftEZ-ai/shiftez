"""Overtime rules referencing date sets agree across eligibility, approval, rota check, and CP-SAT."""
import copy
from datetime import date

import pytest
from sqlalchemy import event

from packages.domain.cp_sat import generate as solver
from packages.domain.validation import evaluate
from .test_overtime_extra_cover import extra_type
from .test_overtime_volunteer import decide, eligibility, facts, offer
from .test_rule_catalogue_api import approve, line, propose
from .unit_seed import SqliteScenarioPool, fast_shift, fast_workspace


WEEK_START = "2026-10-04"
WEEK_END = "2026-10-11"
INSIDE = "2026-10-05"
OUTSIDE = "2026-10-06"
MORNING = ("08:00", "12:00")


def _preauth_roles(harness):
    for role in ("coordinator", "approver", "staff", "admin"):
        harness.client(role)


@pytest.fixture(scope="module")
def _sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp("overtime-date-sets"),
        template_path,
        seed,
        base_setup=_preauth_roles,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(_sqlite_pool):
    yield _sqlite_pool.prepare_test()


def _date_set_where(set_id, *, op="any", entry_names=None):
    atom = {"field": "date_set_ids", "op": op, "values": [set_id]}
    if entry_names is not None:
        atom["entry_names"] = list(entry_names)
    return {"match": "all", "conditions": [atom]}


def _overtime_limit(window=MORNING, **scope):
    return line(
        start_time=window[0],
        end_time=window[1],
        **scope,
        settings={"block_quota": {"starts_on": WEEK_START, "ends_on": WEEK_END, "overtime": "only"}},
        numbers={"max": {"value": 2, "level": "mandatory"}},
    )


def _overtime_rule(h, *, person=None, limits=None, volunteer_required=True, **scope):
    cap = approve(h, propose(h, "duties_per_period", limits or [_overtime_limit()])["record"])
    settings = {"required_policy_ids": [cap["id"]], "volunteer_required": volunteer_required}
    if person is not None and "who" not in scope:
        scope["who"] = {"match": "all", "conditions": [{"field": "person_ids", "op": "any", "values": [person]}]}
    standing = line(**scope, numbers={"apply": {"level": "medium"}}, settings={"allocation_overtime": settings})
    return approve(h, propose(h, "overtime_offers", [standing])["record"]), cap


def _two_day_candidate_snapshot(h):
    """Build a snapshot with one extra-cover morning shift on INSIDE and one on OUTSIDE."""
    duty_type = extra_type(h)["id"]
    workspace = fast_workspace(h, start=WEEK_START, end=WEEK_END)
    inside_shift = fast_shift(
        h,
        workspace,
        start=f"{INSIDE}T{MORNING[0]}:00+02:00",
        end=f"{INSIDE}T{MORNING[1]}:00+02:00",
        typ=duty_type,
        people=[],
    )
    outside_shift = fast_shift(
        h,
        inside_shift["workspace"],
        start=f"{OUTSIDE}T{MORNING[0]}:00+02:00",
        end=f"{OUTSIDE}T{MORNING[1]}:00+02:00",
        typ=duty_type,
        people=[],
    )
    data = h.snapshot(outside_shift["workspace"])
    return data, inside_shift["shift_id"], outside_shift["shift_id"]


def _check_overtime_on_shift(base_snapshot, shift_id, person):
    probe = copy.deepcopy(base_snapshot)
    target = next(shift for shift in probe["shifts"] if shift["id"] == shift_id)
    target["participants"].append(
        {
            "id": "synthetic-overtime-participant",
            "person_id": person,
            "start": target["start"],
            "end": target["end"],
            "overtime": True,
        }
    )
    return evaluate(probe)


def _assert_three_way_parity(h, person, *, allowed_day, blocked_day, expect_offer_days, volunteer_required):
    # 1. Eligibility API
    result = eligibility(h)
    assert result["eligible"] is True
    offered_days = {row["starts_on"] for row in result["offers"]}
    assert allowed_day in offered_days
    assert blocked_day not in offered_days
    if expect_offer_days is not None:
        assert offered_days == expect_offer_days

    # 2. Offer submission and approval API
    assert offer(h, dates=[blocked_day], status=400)["error"]["code"] == "OVERTIME_NOT_ELIGIBLE"
    assert offer(h, dates=[allowed_day, blocked_day], status=400)["error"]["code"] == "OVERTIME_NOT_ELIGIBLE"
    submitted = offer(h, dates=[allowed_day])["record"]
    assert submitted["status"] == "submitted"
    approved = decide(h, submitted)["record"]
    assert approved["status"] == "approved"
    assert len(facts(h)) == 1

    # 3. Rota check (validation.evaluate) and CP-SAT solver agree on both days
    snapshot, inside_id, outside_id = _two_day_candidate_snapshot(h)
    allowed_id = inside_id if allowed_day == INSIDE else outside_id
    blocked_id = outside_id if allowed_day == INSIDE else inside_id

    allowed_check = _check_overtime_on_shift(snapshot, allowed_id, person)
    blocked_check = _check_overtime_on_shift(snapshot, blocked_id, person)
    assert allowed_check["error_count"] == 0, allowed_check["findings"]
    assert "OVERTIME_NOT_ALLOWED" not in {f["code"] for f in allowed_check["findings"]}
    assert "OVERTIME_NOT_ALLOWED" in {f["code"] for f in blocked_check["findings"]}

    before = copy.deepcopy(snapshot)
    solved = solver(snapshot, 5, workers=1, deterministic=True)
    assert snapshot == before  # Solver never mutates caller snapshot
    assert len(solved["additions"]) == 1, solved
    added = solved["additions"][0]
    assert added["shift_id"] == allowed_id
    assert added["participant"]["person_id"] == person
    assert added["participant"]["overtime"] is True
    assert date.fromisoformat(added["participant"]["start"][:10]).isoformat() == allowed_day

    if not volunteer_required:
        # Without volunteer gate, even without the approved request fact, check and solver still agree.
        no_facts = copy.deepcopy(snapshot)
        no_facts["scheduling_facts"] = [f for f in no_facts["scheduling_facts"] if f["kind"] != "overtime_offer"]
        assert _check_overtime_on_shift(no_facts, allowed_id, person)["error_count"] == 0
        assert "OVERTIME_NOT_ALLOWED" in {f["code"] for f in _check_overtime_on_shift(no_facts, blocked_id, person)["findings"]}
        solved_standing = solver(no_facts, 5, workers=1, deterministic=True)
        assert len(solved_standing["additions"]) == 1 and solved_standing["additions"][0]["shift_id"] == allowed_id


@pytest.mark.parametrize("op", ["any", "none"], ids=["include", "exclude"])
@pytest.mark.parametrize("volunteer_required", [True, False], ids=["volunteer", "whenever-free"])
def test_overtime_date_set_include_and_exclude_agree_across_offer_check_and_solver(h, op, volunteer_required):
    person = h.seed["people"][0]
    days = h.configure(
        "date_sets",
        {
            "name": "Synthetic overtime date set",
            "entries": [{"name": "Synthetic holiday", "first_day": INSIDE, "last_day": INSIDE}],
        },
    )["record"]
    _overtime_rule(
        h,
        person=person,
        volunteer_required=volunteer_required,
        where=_date_set_where(days["id"], op=op),
    )
    allowed_day, blocked_day = (INSIDE, OUTSIDE) if op == "any" else (OUTSIDE, INSIDE)
    expect_days = {INSIDE} if op == "any" else None
    _assert_three_way_parity(
        h,
        person,
        allowed_day=allowed_day,
        blocked_day=blocked_day,
        expect_offer_days=expect_days,
        volunteer_required=volunteer_required,
    )


@pytest.mark.parametrize("op", ["any", "none"], ids=["include", "exclude"])
def test_pending_overtime_offer_rechecks_date_set_changes_at_approval(h, op):
    initial_day = INSIDE if op == "any" else OUTSIDE
    days = h.configure(
        "date_sets",
        {
            "name": "Synthetic dynamic date set",
            "entries": [{"name": "Synthetic day", "first_day": initial_day, "last_day": initial_day}],
        },
    )["record"]
    _overtime_rule(h, where=_date_set_where(days["id"], op=op))

    # For op="any", INSIDE is eligible; for op="none", INSIDE is outside the set so INSIDE is eligible.
    pending = offer(h, dates=[INSIDE])["record"]
    assert pending["status"] == "submitted"

    # Flip membership of INSIDE in the date set so the pending request is no longer eligible.
    flipped_day = OUTSIDE if op == "any" else INSIDE
    updated_entry = {**days["entries"][0], "first_day": flipped_day, "last_day": flipped_day}
    changed = h.command(
        "admin",
        "date_set.entry.update",
        {"entry": updated_entry, "reason": "Move synthetic date set entry"},
        days["id"],
        days["revision"],
    )["record"]

    assert INSIDE not in {row["starts_on"] for row in eligibility(h)["offers"]}
    assert offer(h, dates=[INSIDE], status=400)["error"]["code"] == "OVERTIME_NOT_ELIGIBLE"
    assert decide(h, pending, status=400)["error"]["code"] == "OVERTIME_NOT_ELIGIBLE"
    assert facts(h) == []

    # Restore original date-set entry; approval now succeeds.
    restored_entry = {**changed["entries"][0], "first_day": initial_day, "last_day": initial_day}
    h.command(
        "admin",
        "date_set.entry.update",
        {"entry": restored_entry, "reason": "Restore synthetic date set entry"},
        changed["id"],
        changed["revision"],
    )
    assert decide(h, pending)["record"]["status"] == "approved"
    assert len(facts(h)) == 1


@pytest.mark.parametrize("op", ["any", "none"], ids=["include", "exclude"])
def test_overtime_date_set_entry_names_and_required_limit_agree(h, op):
    person = h.seed["people"][0]
    days = h.configure(
        "date_sets",
        {
            "name": "Synthetic named date set",
            "entries": [
                {"name": "Named holiday A", "first_day": INSIDE, "last_day": INSIDE},
                {"name": "Named holiday B", "first_day": OUTSIDE, "last_day": OUTSIDE},
            ],
        },
    )["record"]
    # Date-set filter placed on the required limit using a specific entry_name.
    _overtime_rule(
        h,
        person=person,
        limits=[_overtime_limit(where=_date_set_where(days["id"], op=op, entry_names=["Named holiday A"]))],
        volunteer_required=True,
    )
    allowed_day, blocked_day = (INSIDE, OUTSIDE) if op == "any" else (OUTSIDE, INSIDE)
    expect_days = {INSIDE} if op == "any" else None
    _assert_three_way_parity(
        h,
        person,
        allowed_day=allowed_day,
        blocked_day=blocked_day,
        expect_offer_days=expect_days,
        volunteer_required=True,
    )


def test_overtime_eligibility_batches_date_sets_in_one_query(h):
    days = h.configure(
        "date_sets",
        {
            "name": "Synthetic batched date set",
            "entries": [
                {"name": "Day one", "first_day": "2026-10-05", "last_day": "2026-10-05"},
                {"name": "Day two", "first_day": "2026-10-12", "last_day": "2026-10-12"},
            ],
        },
    )["record"]
    _overtime_rule(
        h,
        limits=[
            line(
                start_time=MORNING[0],
                end_time=MORNING[1],
                settings={"block_quota": {"starts_on": "2026-10-04", "ends_on": "2026-10-18", "overtime": "only"}},
                numbers={"max": {"value": 4, "level": "mandatory"}},
            )
        ],
        where=_date_set_where(days["id"], op="any"),
    )
    date_set_queries = []

    def before_cursor_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "FROM date_sets" in statement:
            date_set_queries.append(statement)

    event.listen(h.app.state.engine, "before_cursor_execute", before_cursor_execute)
    try:
        reply = h.get(
            "staff",
            f"/api/requests/overtime-eligibility?starts_on=2026-10-04&ends_on=2026-10-18&person_id={h.seed['people'][0]}",
        )
    finally:
        event.remove(h.app.state.engine, "before_cursor_execute", before_cursor_execute)

    assert len(date_set_queries) == 1, date_set_queries
    assert reply["eligible"] is True
    assert {row["starts_on"] for row in reply["offers"]} == {"2026-10-05", "2026-10-12"}
