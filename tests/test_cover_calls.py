"""Unit coverage for the one-tap cover reservation boundary."""
from datetime import UTC, datetime
from types import SimpleNamespace

from apps.api import models as m
from apps.api.commands import command_roles
from apps.api.services import cover
from packages.contracts import schemas as s


class FakeDB:
    def __init__(self):
        self.rows = []
        self.assignment = None

    def add(self, row):
        if getattr(row, "id", None) is None:
            row.id = f"row-{len(self.rows) + 1}"
        row.revision = getattr(row, "revision", None) or 1
        row.created_at = getattr(row, "created_at", None) or datetime.now(UTC)
        self.rows.append(row)

    def flush(self):
        return None

    def scalar(self, _query):
        return None

    def get(self, model, _ident):
        if model is m.Assignment:
            return self.assignment
        return next((row for row in self.rows if isinstance(row, model)), None)


def actor(*roles, person_id=None):
    return SimpleNamespace(identity_id="actor", department_id="dept", person_id=person_id,
                           roles=frozenset(roles), permits=lambda *wanted: bool(set(wanted) & set(roles)))


def test_cover_commands_keep_reservation_and_approval_roles_separate():
    assert command_roles(s.Command(kind="cover.start")) == ["coordinator"]
    assert command_roles(s.Command(kind="cover.take")) == ["staff"]
    assert command_roles(s.Command(kind="cover.approve")) == ["approver"]
    assert "reason" not in s.CoverTakeInput.model_fields


def test_start_broadcasts_only_eligible_people(monkeypatch):
    db = FakeDB()
    publication = SimpleNamespace(id="pub", current=True, department_id="dept", snapshot={})
    assignment = SimpleNamespace(id="assignment", person_id="absent", start=datetime(2027, 1, 2, tzinfo=UTC),
                                end=datetime(2027, 1, 2, 1, tzinfo=UTC))
    monkeypatch.setattr(cover, "_publication", lambda *_: publication)
    monkeypatch.setattr(cover, "_assignment", lambda *_: ({"id": "shift"}, {"id": "assignment", "person_id": "absent"}))
    monkeypatch.setattr(cover.swaps, "eligible_staff", lambda *_args, **_kwargs: {"person-safe"})
    monkeypatch.setattr(cover, "_identity_ids", lambda *_: ["identity-safe"])
    db.assignment = assignment
    monkeypatch.setattr(db, "scalar", lambda *_: None)
    result = cover.start(db, actor("coordinator"), s.CoverStartInput(
        publication_id="00000000-0000-0000-0000-000000000001",
        assignment_id="00000000-0000-0000-0000-000000000002"))
    assert result["broadcast_count"] == 1
    assert [row.person_id for row in db.rows if isinstance(row, m.CoverInvite)] == ["person-safe"]
    event = next(row for row in db.rows if isinstance(row, m.Outbox))
    assert event.kind == "cover_offer"
    assert event.payload["person_ids"] == ["person-safe"]


def test_take_leaves_call_reviewing_until_approver_confirms(monkeypatch):
    db = FakeDB()
    now = datetime(2027, 1, 2, tzinfo=UTC)
    call = m.CoverCall(id="call", department_id="dept", publication_id="pub", assignment_id="assignment",
                       duty_lineage_id="shift", seat_key="person:absent", seat_person_id="absent",
                       seat_start=now, seat_end=now, started_by="coordinator")
    invite = m.CoverInvite(id="invite", department_id="dept", call_id="call", person_id="safe", state="asked",
                           notify_at=now)
    call.status, call.revision, call.created_at = "open", 1, now
    invite.revision, invite.created_at = 1, now
    monkeypatch.setattr(cover, "_call", lambda *_args, **_kwargs: call)
    monkeypatch.setattr(cover, "_publication", lambda *_: SimpleNamespace(id="pub", current=True, department_id="dept", snapshot={}))
    monkeypatch.setattr(cover.swaps, "Eligibility", lambda *_: SimpleNamespace(
        recipient=lambda *_args, **_kwargs: {"eligible": True, "findings": []}))
    monkeypatch.setattr(db, "scalar", lambda *_: invite)
    result = cover.take(db, actor("staff", person_id="safe"), "call")
    assert result["approval_required"] is True
    assert call.status == "reviewing"
    assert invite.state == "taken"
