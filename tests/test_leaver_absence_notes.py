"""Removing a leaver's personal details and the notes and document references on their absence reports: cleared unless
the organisation chose to keep them. The choice is one organisation setting, with its permission, history and Undo."""
import json

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .conftest import grant_branding_editor
from .test_leaver_contacts import DATABASES, anonymise, leave
from .test_organisation_settings import organisation, save
from .test_settings_history import entries, said
from .test_settings_history import save as save_department

SETTING = "clear_leaver_absence_notes"
TEXTS = {"note": "Synthetic absence note", "document_reference": "SYNTH-DOCUMENT-4471"}
PRIVATE_REASON = "Synthetic private absence reason"


@pytest.fixture(params=DATABASES)
def database(request):
    return request.getfixturevalue(request.param)


def reported(h):
    """The first person's own report of an absence from a published duty."""
    publication = h.publish(h.shift(h.workspace())["workspace"])["publication_id"]
    duty = h.get("coordinator", f"/api/publications/{publication}")["snapshot"]["shifts"][0]["participants"][0]["id"]
    report = h.command("staff", "request.create", {"kind": "absence_report", "publication_id": publication,
        "assignment_id": duty, "category": "sick", "reason": PRIVATE_REASON, **TEXTS})["record"]
    return h.seed["people"][0], report["id"]


def stored(h, request_id):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.RequestRecord, request_id)
        return row.private_reason, dict(row.details)


def another_report(h, request_id):
    """The same report by somebody who stays."""
    with transaction(h.app.state.engine, write=True) as db:
        own = db.get(m.RequestRecord, request_id)
        row = m.RequestRecord(department_id=own.department_id, person_id=h.seed["people"][1], kind=own.kind, start=own.start,
                              end=own.end, private_reason=PRIVATE_REASON, created_by=own.created_by, details=dict(own.details))
        db.add(row)
        db.flush()
        return row.id


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_removal_clears_absence_notes_and_document_references(database, bulk):
    h = database
    save_department(h, leave_reason_display="details")  # the widest reading: whoever decides sees every text there is
    person_id, report = reported(h)
    other = another_report(h, report)
    _, before = stored(h, report)
    assert {key: before[key] for key in TEXTS} == TEXTS
    anonymise(h, leave(h, person_id), bulk)
    reason, after = stored(h, report)
    # The duty, the evidence rule and the kind of absence stay, as the type of a leave does.
    assert reason == "" and after == {key: value for key, value in before.items() if key not in TEXTS}
    assert after["reporter_category"] == "sick"
    shown = h.get("approver", f"/api/requests/all?id={report}")["item"]
    assert shown["details"]["absence_reason"] == "sick"
    assert not [text for text in (*TEXTS.values(), PRIVATE_REASON) if text in json.dumps(shown)]
    assert stored(h, other) == (PRIVATE_REASON, before)


def test_removal_clears_a_category_that_is_typed_text(h):
    person_id, report = reported(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RequestRecord, report)
        row.details = {**row.details, "reporter_category": "Synthetic typed category"}
    anonymise(h, leave(h, person_id))
    assert "reporter_category" not in stored(h, report)[1]


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_an_organisation_may_keep_them_and_the_private_reason_still_goes(database, bulk):
    h = database
    grant_branding_editor(h)
    person_id, report = reported(h)
    _, before = stored(h, report)
    save(h, settings={SETTING: False})
    anonymise(h, leave(h, person_id), bulk)
    assert stored(h, report) == ("", before)


def test_the_setting_starts_on_and_its_undo_brings_clearing_back(database):
    h = database
    grant_branding_editor(h)
    before = organisation(h)
    assert chosen(h) is True
    saved = save(h, settings={SETTING: False})
    assert chosen(h) is False
    # Nothing a rota is planned from changed; a page read before the save is refused.
    assert (saved["organisation"]["revision"], saved["organisation"]["input_revision"]) == (before["revision"] + 1, before["input_revision"])
    h.command("admin", "organisation.settings", {"settings": {SETTING: True}, "reason": "Synthetic stale save"},
              before["id"], before["revision"], status=409)
    save(h, **saved["previous"])
    assert chosen(h) is True
    person_id, report = reported(h)
    anonymise(h, leave(h, person_id))
    assert not TEXTS.keys() & stored(h, report)[1].keys()


def test_only_an_organisation_admin_changes_it_and_only_to_on_or_off(h):
    assert save(h, status=403, settings={SETTING: False})["error"]["code"] == "ORGANISATION_ADMIN_REQUIRED"
    grant_branding_editor(h)
    for value in (0, "off", "false"):
        save(h, status=422, settings={SETTING: value})
    assert chosen(h) is True


def chosen(h):
    """The setting as the Organisation page reads it, which is also what the confirmation of a removal is told."""
    value = h.get("admin", "/api/organisation")["settings"][SETTING]
    assert h.get("admin", "/api/me")[SETTING] is value
    return value


def test_whoever_removes_details_is_told_the_setting_without_the_organisation_role(h):
    assert h.client("admin").get("/api/organisation").status_code == 403
    assert h.get("admin", "/api/me")[SETTING] is True
    assert h.get("staff", "/api/me")[SETTING] is None


def test_its_history_says_who_changed_it_from_what_to_what_and_why(h):
    grant_branding_editor(h)
    start = organisation(h)["week_start"]
    save(h, week_start=(start + 1) % 7)  # the first kept save has nothing before it to compare with
    save(h, settings={SETTING: False}, reason="Synthetic records policy")
    save(h, week_start=start)
    after, changed = entries(h, section="organisation")[:2]
    assert said(changed) == {SETTING: ("default", False)} and changed["reason"] == "Synthetic records policy"
    assert said(after) == {"week_start": ((start + 1) % 7, start)}
