"""Cold Year reads keep the same days and absence counts without transferring individual warnings (#5088)."""
import json
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from random import Random
from uuid import NAMESPACE_OID, uuid5

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services import schedule_view
from .governance_support import add_department_people, identity, second_department

YEAR = date(2027, 1, 1), date(2028, 1, 1)
FIRST = date(2027, 1, 2)
WEEKS = 4


def clear_caches():
    for cache in (schedule_view._summaries, schedule_view._schedule_etags, schedule_view._operational_cache):
        cache.clear()


def at(day, hour):
    return datetime.combine(day, time(hour), UTC)


def duty_id(rota, day, k, person=""):
    return str(uuid5(NAMESPACE_OID, f"synthetic-year-{rota}-{day}-{k}-{person}"))


def year_department(h, rotas=13, *, people=24, per_day=4, on=2, leave=0):
    """`rotas` published four-week rotas in a row, `per_day` sessions a day with `on` people each, and `leave` of every
    ten people away the whole year. Each rota also holds what a narrower read could miss: a duty worked in segments, one
    its series closed, one it could close but did not, and a person who has left since. Returns the publication ids,
    oldest first."""
    from packages.domain.validation import evaluate
    rng, seed = Random(5088), h.seed
    contracts = evaluate(h.snapshot(h.workspace("Contracts only")))["contracts"]
    found = []
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, seed["department_id"])
        extra = [m.Person(organisation_id=department.organisation_id, display_name=f"Synthetic year person {i:03}")
                 for i in range(people - len(seed["people"]))]
        add_department_people(h, db, extra)
        staff = [*seed["people"], *(p.id for p in extra)]
        typ = db.get(m.AssignmentType, seed["type"])
        frozen, author = record(typ), seed["identities"]["coordinator"]
        for n in range(rotas):
            first = FIRST + timedelta(weeks=WEEKS * n)
            w = m.Workspace(department_id=department.id, name=f"Year rota {n + 1}", starts_on=first,
                            ends_on=first + timedelta(weeks=WEEKS), created_by=author, last_edited_by=author)
            db.add(w)
            db.flush()
            links, assignments, coverage, findings, placed, issued = [], [], [], [], set(), []
            for day in range(7 * WEEKS):
                for k in range(per_day):
                    start = at(first + timedelta(days=day), (6, 11, 18)[k % 3])
                    end, sid = start + timedelta(hours=3), duty_id(n, day, k)
                    series = day in (2, 3) and k == 0
                    if series:
                        issued.append({"id": sid, "series_state_frozen": True, "closed": day == 2, "closure_reason": None,
                                       "usual_assignee_unavailability": []})
                    db.add(m.Shift(id=sid, workspace_id=w.id, assignment_type_id=typ.id, type_revision=typ.revision,
                                   type_snapshot=frozen, location_id=seed["locations"][k % 2], start=start, end=end, attributes={},
                                   series_snapshot={"definition": {"usual_assignees_fixed": True, "default_person_ids": staff[:1]}}
                                   if series else None))
                    links.append(m.ShiftService(shift_id=sid, service_id=seed["services"][k % 2]))
                    chosen = [staff[0], staff[1]][:on] if day in (2, 3, 4) and k == 0 else rng.sample(staff, on)
                    placed.update(chosen)
                    parts = [{"start": (start + timedelta(minutes=a)).isoformat(), "end": (start + timedelta(minutes=b)).isoformat()}
                             for a, b in ((0, 60), (120, 180))] if day == 4 and k == 0 else []
                    assignments += [m.Assignment(id=duty_id(n, day, k, i), shift_id=sid, person_id=pid, start=start, end=end, segments=parts)
                                    for i, pid in enumerate(chosen)]
                    gap = k == 0 and day % 5 == 0
                    coverage.append({"shift_id": sid, "start": start.isoformat(), "end": end.isoformat(),
                                     "status": "closed" if series and day == 2 else "gap" if gap else "covered", "required": on + gap, "scheduled": on,
                                     "available_eligible": on})
                    if gap:
                        findings.append({"code": "COVERAGE_GAP", "message": "One more person is needed", "severity": "error",
                                         "shift_id": sid, "person_id": None, "start": start.isoformat()})
                    elif k == 1 and day % 7 == 0:
                        findings.append({"code": "MIN_REST", "message": "Too little rest", "severity": "warning",
                                         "shift_id": sid, "person_id": chosen[0], "start": start.isoformat()})
            db.flush()
            db.add_all(links + assignments)
            w.status = "published"
            names = {p.id: record(p) for p in db.scalars(select(m.Person).where(m.Person.id.in_(placed)))}
            publication = m.Publication(workspace_id=w.id, department_id=department.id, sequence=n + 1, starts_on=w.starts_on,
                ends_on=w.ends_on, current=True, published_by=author, snapshot={"people": names, "shifts": issued},
                validation={"evaluated_at": "2026-10-01T00:00:00+00:00", "valid": False, "contracts": contracts,
                            "coverage": coverage, "findings": findings}, fingerprint="0" * 64)
            db.add(publication)
            db.flush()
            db.add_all([m.PublicationPerson(publication_id=publication.id, person_id=pid) for pid in placed])
            found.append(publication.id)
        for i, pid in enumerate(staff):
            if i % 10 < leave:
                db.add(m.Availability(person_id=pid, department_id=department.id, start=at(YEAR[0], 0), end=at(YEAR[1], 0),
                                      kind="recorded_leave", private_reason="Synthetic long leave", recorded_by=author))
    return found


@contextmanager
def statements(h):
    seen = []

    def note(conn, cursor, statement, parameters, context, many):
        seen.append(" ".join(statement.split()))
    engine = h.app.state.engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


def absences(h, db, staff):
    """Short, retracted, back-to-back, not-counting and weekly absences beside the long leave."""
    seed, author = h.seed, h.seed["identities"]["coordinator"]

    def away(person, a, b, **values):
        db.add(m.Availability(**{"person_id": person, "department_id": seed["department_id"], "start": a, "end": b,
            "kind": "recorded_leave", "private_reason": "Synthetic absence", "recorded_by": author, **values}))
    for n in range(13):
        first = FIRST + timedelta(weeks=WEEKS * n)
        segments = at(first + timedelta(days=4), 6)
        away(staff[1], segments + timedelta(minutes=30), segments + timedelta(minutes=150))  # across the pause between two parts
        away(staff[1], at(first + timedelta(days=10), 0), at(first + timedelta(days=11), 0))
        away(staff[1], at(first + timedelta(days=11), 0), at(first + timedelta(days=12), 7))
        away(staff[2], at(first + timedelta(days=5), 0), at(first + timedelta(days=20), 0), retracted=True)
        away(staff[2], at(first + timedelta(days=5), 0), at(first + timedelta(days=20), 0), counts_as_unavailable=False)
    db.add(m.AvailabilityPattern(department_id=seed["department_id"], person_id=staff[3], weekdays=[0, 2], start_time="08:00",
                                 end_time="13:00", starts_on=YEAR[0], ends_on=None, status="active", created_by=author))


def leaves(h, db, person):
    """Remove one person's details as an audited erasure leaves them: every rota they were on is then reworded."""
    row = db.get(m.Person, person)
    row.display_name = "Former staff"
    db.add(m.AuditEvent(department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"], action="person.anonymise",
                        target_id=person, reason="Synthetic leaver", detail={}, correlation_id="synthetic-year"))


@pytest.fixture(scope="module", params=["h", pytest.param("pg", id="postgresql", marks=pytest.mark.postgres)])
def year(request, scale_harness):
    """Thirteen published rotas, about a third of the people away all year."""
    h = scale_harness(request.param)
    publications = year_department(h, people=30, per_day=5, on=3, leave=4)
    with transaction(h.app.state.engine, write=True) as db:
        staff = sorted(db.scalars(select(m.PublicationPerson.person_id).distinct()))
        others = [pid for pid in staff if pid not in h.seed["people"]]
        absences(h, db, [h.seed["people"][0], h.seed["people"][1], *others[:2]])
        leaves(h, db, others[-1])
        replaced = db.get(m.Publication, publications[5])
        replaced.effective_until = replaced.ends_on - timedelta(days=9)
    return h, publications


def url(end=YEAR[1], start=YEAR[0], extra="", *, compact=True):
    path = f"/api/schedule/days?start={start}&end={end}{extra}"
    return path + "&include_warnings=false" if compact else path


def cold(h, role, path):
    """One read with nothing remembered: its response and its statements."""
    client = h.client(role)
    client.get("/api/me")
    clear_caches()
    with statements(h) as seen:
        response = client.get(path)
    assert response.status_code == 200, response.text
    return response, seen


def facts(operational):
    return {key: value for key, value in operational.items() if key not in ("as_of", "warnings")}


@pytest.mark.parametrize("role", ["coordinator", "auditor", "staff"])
def test_cold_year_queries_grow_only_by_the_extra_shift_link_batch(year, role):
    h, _ = year
    one, single = cold(h, role, url(FIRST + timedelta(weeks=WEEKS)))
    four, few = cold(h, role, url(FIRST + timedelta(weeks=4 * WEEKS)))
    thirteen, many = cold(h, role, url())
    assert [len(r.json()["sources"]) for r in (one, four, thirteen)] == [1, 4, 13]

    # Only the shared 1,000-shift link batches may grow. Staff load only their own shifts.
    def links(sql):
        return sum("FROM assignments" in text and "UNION ALL" in text and "shift_services" in text for text in sql)

    assert links(single) == links(few) == 1
    assert links(many) == (1 if role == "staff" else 2)
    assert len(single) == len(few)
    assert len(many) - links(many) == len(few) - links(few)
    assert len(many) <= 36
    # Only a check to be reworded for somebody who left is read whole.
    assert sum("publications.validation" in text and "FROM publications" in text for text in many) <= 2


def test_a_year_of_heavy_leave_counts_its_warnings_without_listing_them(year):
    h, publications = year
    response, _ = cold(h, "coordinator", url())
    body = response.json()
    assert sum(s["operational"]["conflicting_assignments"] for s in body["sources"]) > 1000
    assert all(s["operational"]["warnings"] == [] and s["operational"]["affected_sessions"] for s in body["sources"])
    assert len(json.dumps([s["operational"] for s in body["sources"]])) < 10_000
    # The default, even for this same year and a warm cache, still includes the individual warnings.
    client = h.client("coordinator")
    full = client.get(url(compact=False), headers={"if-none-match": response.headers["etag"]})
    assert full.status_code == 200 and full.headers["etag"] != response.headers["etag"]
    assert len(response.content) * 10 < len(full.content)
    detailed = full.json()
    assert detailed["days"] == body["days"]
    assert [source["id"] for source in detailed["sources"]] == publications
    for source, small in zip(detailed["sources"], body["sources"], strict=True):
        operational = source["operational"]
        assert len({w["key"] for w in operational["warnings"]}) == operational["conflicting_assignments"] > 0
        assert facts(operational) == facts(small["operational"])
    assert client.get(url(), headers={"if-none-match": full.headers["etag"]}).status_code == 200


def test_a_partial_read_cannot_truncate_a_later_year(year):
    h, _ = year
    cold(h, "coordinator", url(FIRST + timedelta(days=3), FIRST + timedelta(days=1)))
    warm = h.get("coordinator", url())["days"]
    assert FIRST.isoformat() in warm and (FIRST + timedelta(days=6)).isoformat() in warm
    assert warm == cold(h, "coordinator", url())[0].json()["days"]


@pytest.mark.parametrize("role, extra", [("coordinator", ""), ("approver", ""), ("auditor", ""), ("staff", ""),
                                         ("staff", "&include_colleagues=true")])
def test_the_year_equals_the_canonical_overlap_reader_and_its_own_rotas(year, role, extra):
    """Compare the compact response with canonical warnings and each rota read on its own."""
    from apps.api.auth import authenticate
    from apps.api.services.published_operational import project
    h, publications = year
    body = cold(h, role, url(extra=extra))[0].json()
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, h.client(role).cookies["rota_session"])
        zone, rows = schedule_view.sources(db, actor, *YEAR, include_colleagues=bool(extra))
        pubs = [row for _, row, _ in rows]
        whole = schedule_view.viewer_published_shifts(db, actor, pubs, zone, *YEAR, team=role != "staff")
        expected = project(db, actor, pubs, whole, zone, *YEAR)
    assert [s["id"] for s in body["sources"]] == [p.id for p in pubs] and set(expected) == set(publications)
    for source in body["sources"]:
        ident = source["id"]
        assert source["operational"]["warnings"] == []
        assert facts(source["operational"]) == facts(expected[ident])
    assert all(row["warnings"] for row in expected.values())
    days = {}
    for n in range(len(publications)):
        first = max(FIRST + timedelta(weeks=WEEKS * n), YEAR[0])
        end = min(first + timedelta(weeks=WEEKS), YEAR[1])
        days.update(cold(h, role, url(end, first, extra, compact=False))[0].json()["days"])
    assert body["days"] == dict(sorted(days.items())) and len(body["days"]) > 100
    if role == "staff":
        assert all(entry["errors"] == entry["warnings"] == entry["open"] == 0 and "places_open" not in entry
                   for entries in body["days"].values() for entry in entries)


def test_another_department_neither_sees_nor_changes_the_year(year):
    h, _ = year
    before = cold(h, "coordinator", url())[0].json()
    other = second_department(h)
    identity(h, "separate-planner", ["coordinator"], department=other)
    author, separate_duty = h.seed["identities"]["separate-planner"], duty_id("separate", 0, 0)
    with transaction(h.app.state.engine, write=True) as db:
        first = db.scalars(select(m.Shift).where(m.Shift.id == duty_id(0, 10, 0))).one()
        w = m.Workspace(department_id=other, name="Separate rota", starts_on=FIRST, ends_on=FIRST + timedelta(weeks=WEEKS),
                        created_by=author, last_edited_by=author)
        db.add(w)
        db.flush()
        db.add(m.Shift(id=separate_duty, workspace_id=w.id, assignment_type_id=first.assignment_type_id,
                       type_revision=first.type_revision, type_snapshot=first.type_snapshot, location_id=first.location_id,
                       start=first.start, end=first.end, attributes={}))
        db.flush()
        db.add(m.Assignment(shift_id=separate_duty, person_id=h.seed["people"][1], start=first.start, end=first.end))
    separate = cold(h, "separate-planner", url())[0].json()
    assert [s["id"] for s in separate["sources"]] == [w.id] and separate["sources"][0]["kind"] == "draft"
    assert [e["sessions"] for entries in separate["days"].values() for e in entries] == [1]
    after = cold(h, "coordinator", url())[0].json()
    assert after["days"] == before["days"]
    assert [facts(s["operational"]) for s in after["sources"]] == [facts(s["operational"]) for s in before["sources"]]


def test_a_year_tag_still_answers_304_and_moves_with_an_absence_it_only_counts(year):
    h, _ = year
    client = h.client("coordinator")
    first = client.get(url())
    tag = {"if-none-match": first.headers["etag"]}
    with statements(h) as seen:
        assert client.get(url(), headers=tag).status_code == 304
    assert not any("FROM shifts" in text or "FROM assignments" in text for text in seen)
    clear_caches()
    assert client.get(url(), headers=tag).status_code == 304
    with transaction(h.app.state.engine, write=True) as db:
        duty = db.scalars(select(m.Assignment).join(m.Shift).where(m.Shift.start < at(FIRST + timedelta(weeks=WEEKS), 0),
            *(~m.Assignment.person_id.in_(select(away.person_id)) for away in (m.Availability, m.AvailabilityPattern)))
            .order_by(m.Assignment.start, m.Assignment.id)).first()
        db.add(m.Availability(person_id=duty.person_id, department_id=h.seed["department_id"], start=duty.start, end=duty.end,
            kind="recorded_leave", private_reason="Synthetic late absence", recorded_by=h.seed["identities"]["coordinator"]))
    moved = client.get(url(), headers=tag)
    assert moved.status_code == 200 and moved.headers["etag"] != first.headers["etag"]

    def total(response):
        return sum(s["operational"]["conflicting_assignments"] for s in response.json()["sources"])
    assert total(moved) > total(first)
