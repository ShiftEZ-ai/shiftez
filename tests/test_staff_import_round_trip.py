"""People written to the staff spreadsheet format and imported again change nothing; one edited cell is one change."""
import csv
import io
import json

from packages.domain.reports import csv_text
from apps.api.services.staff_import import COLUMNS
from tests.test_staff_import import preview

# Accents, right-to-left names, leading zeros, and text a spreadsheet would read as a formula.
PEOPLE = (
    {"display_name": "Zoë Ångström-Núñez", "staff_number": "000417", "short_code": "ZAN", "pager": "0042",
     "title": "Médecin", "work_email": "zoe.angstrom@example.test", "tags": ["Équipe de nuit"], "rota_name": "Zoë Å."},
    {"display_name": "ليلى الاختبارية", "staff_number": "0099", "short_code": "LYL", "pager": "0007",
     "title": "طبيبة", "rota_aliases": ["ليلى", "Leyla, \"test\"; alias"]},
    {"display_name": "=SUM(A1:A2) Synthetic", "staff_number": "-0012", "short_code": "SUM", "pager": "+0044",
     "title": "@synthetic", "rota_name": "=Synthetic", "tags": ["=Synthetic tag"]},
    # An apostrophe the person typed is part of the name, also before formula text.
    {"display_name": "'=SUM(A1:A2) Typed", "staff_number": "'0100", "short_code": "TYP", "pager": "0100",
     "title": "'@synthetic", "rota_name": "''=Synthetic"},
)
CHANGES = ("new_people", "updated_people", "rank_changes", "programme_memberships", "eligibilities", "skills")


def exported(h):
    """The department's current people in the import's own columns, as the server's one CSV writer (which also writes the
    import template) puts them in a file. The product has no people download of its own; the Sheet's copy is covered in
    test_browser_bulk_sheet.py."""
    data = h.get("admin", "/api/catalogues?people_scope=department")
    named = {kind: {row["id"]: row["name"] for row in data[kind]}
             for kind in ("categories", "services", "capabilities", "programmes")}
    held = lambda kind, person: [row for row in data[kind] if row["person_id"] == person["id"]]  # noqa: E731
    rows = []
    for person in data["people"]:
        if person["display_name"] not in {row["display_name"] for row in PEOPLE}:
            continue
        cells = {key: person.get(key) or "" for key in COLUMNS if key not in {"tags", "rota_aliases"}}
        cells |= {"tags": "; ".join(person["tags"]), "rota_aliases": json.dumps(person["rota_aliases"], ensure_ascii=False)}
        for rank in held("memberships", person):
            cells |= {"rank": named["categories"][rank["category_id"]], "rank_from": rank["starts_on"]}
        for programme in held("programme_memberships", person):
            cells |= {"programme": named["programmes"][programme["programme_id"]],
                      "programme_from": programme["starts_on"], "programme_last_day": "2027-06-30"}
        for clinic in held("eligibilities", person):
            cells |= {"clinics": named["services"][clinic["service_id"]], "clinics_from": clinic["starts_on"]}
        for skill in held("grants", person):
            cells |= {"skills": named["capabilities"][skill["capability_id"]], "skills_from": skill["starts_on"],
                      "skill_evidence": skill["evidence"]}
        rows.append([cells[key] for key in COLUMNS])
    return csv_text([COLUMNS, *rows])


def test_importing_exported_people_changes_nothing_and_one_edit_is_one_change(h):
    rank = h.configure("categories", {"name": "Médecin résident", "starts_on": "2020-01-01"})["record"]
    clinic = h.configure("services", {"name": "Clínica número 07", "starts_on": "2020-01-01"})["record"]
    skill = h.configure("capabilities", {"name": "إشراف", "starts_on": "2020-01-01"})["record"]
    programme = h.configure("programmes", {"name": "Programme d'été", "starts_on": "2026-01-01",
                                           "ends_on": "2028-01-01"})["record"]
    for value in PEOPLE:
        person = h.configure("people", value)["record"]["id"]
        dated = {"person_id": person, "starts_on": "2026-02-03"}
        h.command("coordinator", "membership.create", {**dated, "category_id": rank["id"]})
        h.command("credentialer", "eligibility.create", {**dated, "service_id": clinic["id"]})
        h.command("credentialer", "grant.create", {**dated, "capability_id": skill["id"], "evidence": "Synthetic minutes"})
        h.configure("programme_memberships", {**dated, "programme_id": programme["id"], "ends_on": "2027-07-01"})

    text = exported(h)
    unchanged = preview(h, text)
    assert [(row["errors"], row["person"]["action"], row["person"]["changes"]) for row in unchanged["rows"]] == [
        ({}, "same", {})] * len(PEOPLE)
    assert {row["person"]["by"] for row in unchanged["rows"]} == {"staff_number"}
    assert {key: unchanged["summary"][key] for key in CHANGES} == dict.fromkeys(CHANGES, 0)
    assert unchanged["summary"]["rows"] == len(PEOPLE)

    rows = list(csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline="")))
    row = next(row for row in rows if row[COLUMNS.index("staff_number")] == "0099")
    row[COLUMNS.index("pager")] = "0008"
    out = io.StringIO(newline="")
    csv.writer(out).writerows(rows)
    edited = preview(h, out.getvalue(), name="Synthetic edited list")
    assert {row["data"]["display_name"]: row["person"]["changes"] for row in edited["rows"] if row["person"]["changes"]} == {
        "ليلى الاختبارية": {"pager": ["0007", "0008"]}}
    assert {key: edited["summary"][key] for key in CHANGES} == {**dict.fromkeys(CHANGES, 0), "updated_people": 1}
