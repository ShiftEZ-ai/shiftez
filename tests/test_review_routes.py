from .clock_support import freeze_clock
from datetime import UTC, datetime, timedelta
import copy
from types import SimpleNamespace
import uuid
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity, route
from apps.worker.main import deliver_notifications


def submitted(h):
    return h.lifecycle(h.shift(h.workspace())["workspace"], "submit")["workspace"]


def test_submitting_a_rota_notifies_the_first_reviewer_once(h):
    w = submitted(h)
    with transaction(h.app.state.engine, write=True) as db:
        event = db.scalar(select(m.Outbox).where(
            m.Outbox.event_key.like(f"review:{w['id']}:%"),
            m.Outbox.payload["action"].as_string() == "submitted"))
        assert event is not None and event.payload['action'] == 'submitted'
        deliver_notifications(db, event)
        notes = list(db.scalars(select(m.Notification).where(
            m.Notification.outbox_id == event.id)))
    assert h.seed['identities']['approver'] in {note.identity_id for note in notes}
    assert len(notes) == len({note.identity_id for note in notes})
    assert notes[0].title.endswith('ready for review')


def test_effective_route_requires_all_sequential_reviewers(h):
    identity(h, "programme", ["programme_lead"])
    route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"},
              {"key": "clinical", "label": "Clinical review", "role": "approver"}])
    w = submitted(h)
    assert h.lifecycle(w, "approve", "approver", status=403)["error"]["code"] == "REVIEW_STEP_ROLE"
    w = h.lifecycle(w, "approve", "programme")["workspace"]
    assert w["status"] == "submitted"
    progress = h.get("programme", "/api/workspaces/" + w["id"])["review_progress"]
    assert progress["steps"][0]["complete"] and progress["pending_step"]["key"] == "clinical"
    assert h.lifecycle(w, "publish", status=409)["error"]["code"] == "WORKFLOW_STATE"
    w = h.lifecycle(w, "approve", "approver")["workspace"]
    assert w["status"] == "approved"
    pub = h.lifecycle(w, "publish")
    assert pub["sequence"] == 1
    assert "review_snapshot" not in h.get("staff", "/api/publications/" + pub["publication_id"])["snapshot"]["workspace"]


def test_quorum_requires_distinct_reviewers_and_preserves_idempotent_receipts(h):
    identity(h, "reviewer_two", ["approver"])
    route(h, [{"key": "clinical", "label": "Two reviewers", "approvals_required": 2}])
    w = submitted(h)
    key = str(uuid.uuid4()); payload = {"reason": "First independent review"}
    result = h.command("approver", "workspace.approve", payload, w["id"], w["revision"], key=key)
    assert h.command("approver", "workspace.approve", payload, w["id"], w["revision"], key=key) == result
    w = result["workspace"]
    assert w["status"] == "submitted"
    assert h.lifecycle(w, "approve", "approver", status=409)["error"]["code"] == "DUPLICATE_REVIEWER"
    w = h.lifecycle(w, "approve", "reviewer_two")["workspace"]
    assert h.lifecycle(w, "publish")["publication_id"]



def test_three_person_quorum_opens_one_notice_per_seat(h):
    identity(h, "reviewer_two", ["approver"])
    identity(h, "reviewer_three", ["approver"])
    route(h, [{"key": "clinical", "label": "Three reviewers", "approvals_required": 3}])
    w = submitted(h)
    def active_review_rows():
        with transaction(h.app.state.engine) as db:
            return list(db.scalars(select(m.Outbox).where(
                m.Outbox.kind == "review",
                m.Outbox.payload["workspace_id"].as_string() == w["id"],
                m.Outbox.state.in_(("queued", "retry", "available_in_app")))))
    assert len(active_review_rows()) == 1
    for reviewer in ("approver", "reviewer_two"):
        w = h.lifecycle(w, "approve", reviewer)["workspace"]
        assert w["status"] == "submitted"
        assert len(active_review_rows()) == 1
    w = h.lifecycle(w, "approve", "reviewer_three")["workspace"]
    assert w["status"] == "approved"
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.Outbox).where(
            m.Outbox.kind == "review",
            m.Outbox.payload["workspace_id"].as_string() == w["id"])))
        assert len(rows) == 3
        assert all(row.payload["step_key"] == "clinical" for row in rows)


def test_one_person_cannot_fill_two_seats_using_other_accounts(h):
    person = h.seed["people"][2]
    identity(h, "review_a", ["approver"], person)
    identity(h, "review_b", ["approver"], person)
    route(h, [{"key": "clinical", "label": "Two people", "approvals_required": 2}])
    w = h.lifecycle(submitted(h), "approve", "review_a")["workspace"]
    assert h.lifecycle(w, "approve", "review_b", status=409)["error"]["code"] == "DUPLICATE_REVIEWER"


def test_every_candidate_contributor_is_excluded_not_only_last_editor(h):
    identity(h, "middle_editor", ["coordinator", "approver"])
    w = h.shift(h.workspace())["workspace"]
    shift_id = h.detail(w)["shifts"][0]["id"]
    w = h.command("middle_editor", "shift.action", {"workspace_id": w["id"], "shift_ids": [shift_id],
        "action": "lock", "reason": "Middle contributor change"}, revision=w["revision"])["workspace"]
    w = h.command("coordinator", "shift.action", {"workspace_id": w["id"], "shift_ids": [shift_id],
        "action": "unlock", "reason": "Later contributor change"}, revision=w["revision"])["workspace"]
    w = h.lifecycle(w, "submit")["workspace"]
    assert h.lifecycle(w, "approve", "middle_editor", status=403)["error"]["code"] == "SELF_APPROVAL"


def test_self_approval_via_another_account_bound_to_same_person_is_blocked(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed["identities"]["coordinator"]).person_id = h.seed["people"][2]
    identity(h, "editor_other_account", ["approver"], h.seed["people"][2])
    w = submitted(h)
    assert h.lifecycle(w, "approve", "editor_other_account", status=403)["error"]["code"] == "SELF_APPROVAL"


def test_deadline_opens_only_configured_escalation_role_and_never_autoapproves(h):
    identity(h, 'programme', ['programme_lead'])
    r = route(h, [{"key": "programme", "label": "Escalatable review", "role": "programme_lead",
                   "deadline_hours": 1, "escalation_role": "approver"}])
    d = delegation(h, r)
    w = submitted(h)
    path = '/api/workspaces/' + w['id'] + '?view=compact'
    progress = h.get('approver', path)['review_progress']
    assert progress['can_decide'] and not progress['can_decide_as_self']
    assert progress['delegation_ids'] == [d['id']]
    assert h.lifecycle(w, "approve", "approver", status=403)["error"]["code"] == "REVIEW_STEP_ROLE"
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w["id"]).submitted_at = m.now() - timedelta(hours=2)
    progress = h.get('approver', path)['review_progress']
    assert progress["pending_step"]["escalated"] and not progress["complete"]
    assert progress['can_decide_as_self'] and progress['delegation_ids'] == [d['id']]
    w = h.lifecycle(w, "approve", "approver")["workspace"]
    assert h.lifecycle(w, "publish")["publication_id"]


def test_missing_escalation_never_grants_approver_programme_authority(h):
    route(h, [{"key": "programme", "label": "No escalation", "role": "programme_lead", "deadline_hours": 1}])
    w = submitted(h)
    assert 'review_refresh_in_ms' not in h.get('approver', '/api/home')
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w["id"]).submitted_at = m.now() - timedelta(days=5)
    assert not h.detail(w)["review_progress"]["pending_step"]["escalated"]
    h.lifecycle(w, "approve", "approver", status=403)


def home_reviews(h, role):
    home = h.get(role, '/api/home')
    assert '_review_expires_at' not in home
    reviews = []
    for item in home['attention']:
        if item['key'] == 'reviews':
            assert item['rota_id'] == item['rota_ids'][0]
            reviews.append((item['count'], item['rota_ids']))
    return reviews, home.get('review_refresh_in_ms')


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_cached_home_opens_review_at_escalation_without_a_write(h, monkeypatch):
    from apps.api.services import home
    from .test_organisation_isolation import second_organisation

    clock = datetime(2026, 10, 4, 8, tzinfo=UTC)
    freeze_clock(monkeypatch, lambda: clock)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        h.seed['identities'].update(other['identities'])
    identity(h, 'programme', ['programme_lead'])
    route(h, [{'key': 'programme', 'label': 'Programme review', 'role': 'programme_lead',
               'deadline_hours': 1, 'escalation_role': 'approver'}])
    w = submitted(h)
    path = f"/api/workspaces/{w['id']}?view=compact"
    assert home_reviews(h, 'programme') == ([(1, [w['id']])], None)
    for role in ('coordinator', 'staff', 'b_approver'):
        assert home_reviews(h, role) == ([], None)
    assert not h.get('approver', path)['review_progress']['can_decide']
    builds, build = [], home._home_uncached

    def counted(*args, **kwargs):
        builds.append(clock)
        return build(*args, **kwargs)

    monkeypatch.setattr(home, '_home_uncached', counted)
    start = clock
    before = home_reviews(h, 'approver')
    clock += timedelta(minutes=59)
    warm = home_reviews(h, 'approver')
    assert builds == [start]
    clock += timedelta(minutes=1)
    assert h.get('approver', path)['review_progress']['can_decide']
    assert home_reviews(h, 'approver') == ([(1, [w['id']])], None)
    assert builds == [start, clock]
    clock += timedelta(minutes=1)
    assert home_reviews(h, 'approver') == ([(1, [w['id']])], None)
    assert len(builds) == 2
    assert before == ([], 3_600_000)
    assert warm == ([], 60_000)
    assert home_reviews(h, 'b_approver') == ([], None)


def test_escalation_refresh_only_for_an_independent_unused_reviewer(h, monkeypatch):
    clock = datetime(2026, 10, 4, 8, tzinfo=UTC)
    freeze_clock(monkeypatch, lambda: clock)
    person = h.seed['people'][2]
    identity(h, 'first', ['approver'], person)
    identity(h, 'same_person', ['approver'], person)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['coordinator']).person_id = h.seed['people'][1]
    identity(h, 'editor', ['approver'], h.seed['people'][1])
    route(h, [{'key': 'first', 'label': 'First review', 'role': 'approver'},
              {'key': 'programme', 'label': 'Programme review', 'role': 'programme_lead',
               'deadline_hours': 1, 'escalation_role': 'approver'}])
    w = submitted(h)
    clock += timedelta(minutes=15)
    h.lifecycle(w, 'approve', 'first')
    for role in ('first', 'same_person', 'editor'):
        assert home_reviews(h, role) == ([], None)
    assert home_reviews(h, 'approver') == ([], 3_600_000)
    clock += timedelta(hours=1)
    assert home_reviews(h, 'approver') == ([(1, [w['id']])], None)
    for role in ('first', 'same_person', 'editor'):
        assert home_reviews(h, role) == ([], None)


def delegation(h, row, delegate="approver", delegator="programme", step="programme"):
    return h.command(delegator, "review_delegation.create", {"route_id": row["id"], "step_key": step,
        "delegate_id": h.seed["identities"][delegate], "starts_at": (m.now() - timedelta(minutes=1)).isoformat(),
        "expires_at": (m.now() + timedelta(days=1)).isoformat(), "reason": "Bounded independent delegation"})["delegation"]


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_home_review_card_follows_delegation_start_and_expiry(h, monkeypatch):
    clock = datetime(2026, 10, 4, 8, tzinfo=UTC)
    freeze_clock(monkeypatch, lambda: clock)
    identity(h, 'programme', ['programme_lead'])
    r = route(h, [{'key': 'programme', 'label': 'Programme review', 'role': 'programme_lead'}])
    w = submitted(h)
    start, expiry = clock + timedelta(minutes=10), clock + timedelta(minutes=20)
    delegated = h.command('programme', 'review_delegation.create', {
        'route_id': r['id'], 'step_key': 'programme', 'delegate_id': h.seed['identities']['approver'],
        'starts_at': start.isoformat(), 'expires_at': expiry.isoformat(), 'reason': 'Bounded independent delegation',
    })['delegation']
    # A delegation write changes the catalogue stamp. Confirm scheduling currency before testing time alone.
    assert h.detail(w)['review_progress']['stale_inputs'] is False

    def home_review():
        home = h.get('approver', '/api/home')
        return [item['rota_id'] for item in home['attention'] if item['key'] == 'reviews'], home.get('review_refresh_in_ms')

    client = h.client('approver')
    path = '/api/workspaces/' + w['id']
    paths = (path, path + '?view=compact', path + '?view=schedule')

    def check_access(allowed, previous=()):
        responses = [client.get(url, headers={'If-None-Match': previous[i]} if previous else {})
                     for i, url in enumerate(paths)]
        for reply in responses:
            assert reply.status_code == 200, reply.text
            progress = reply.json()['review_progress']
            assert progress['can_decide'] is allowed
            assert progress['can_decide_as_self'] is False
            assert progress['delegation_ids'] == ([delegated['id']] if allowed else [])
            assert progress['decision_delegations'] == (
                [{'id': delegated['id'], 'expires_at': expiry.isoformat()}] if allowed else [])
        return [reply.headers['etag'] for reply in responses]

    assert home_review() == ([], 600_000)
    before = check_access(False)
    clock += timedelta(seconds=1)
    assert home_review() == ([], 599_000)
    clock = start
    assert home_review() == ([w['id']], 600_000)
    active = check_access(True, before)
    clock = expiry
    assert home_review() == ([], None)
    check_access(False, active)


@pytest.mark.parametrize('deadline_hours', [None, 1, 24])
def test_home_refresh_uses_another_delegation_only_for_an_actionable_review(h, monkeypatch, deadline_hours):
    clock = datetime(2026, 10, 4, 8, tzinfo=UTC)
    freeze_clock(monkeypatch, lambda: clock)
    identity(h, 'programme', ['programme_lead'])
    identity(h, 'next_approver', ['approver'])
    identity(h, 'other_programme', ['programme_lead'])
    clinical = {'key': 'clinical', 'label': 'Clinical review', 'role': 'approver'}
    if deadline_hours is not None:
        clinical.update(deadline_hours=deadline_hours, escalation_role='programme_lead')
    review = route(h, [{'key': 'programme', 'label': 'Programme review', 'role': 'programme_lead'}, clinical])
    grant = delegation(h, review)
    rota = submitted(h)
    h.command('approver', 'workspace.approve', {'reason': 'Delegated review', 'delegation_id': grant['id']},
              rota['id'], rota['revision'])

    assert home_reviews(h, 'next_approver') == ([(1, [rota['id']])], 86_400_000)
    # A grant expiring at the deadline invalidates the earlier decision before this seat could open.
    assert home_reviews(h, 'other_programme') == ([], 3_600_000 if deadline_hours == 1 else None)
    clock += timedelta(hours=1)
    expected = ([(1, [rota['id']])], 82_800_000) if deadline_hours == 1 else ([], None)
    assert home_reviews(h, 'other_programme') == expected


def test_scoped_delegation_is_real_authority_and_remains_revocable(h):
    identity(h, "programme", ["programme_lead"])
    r = route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"}])
    d = delegation(h, r)
    w = submitted(h)
    w = h.command("approver", "workspace.approve", {"reason": "Review under bounded delegation", "delegation_id": d["id"]},
                  w["id"], w["revision"])["workspace"]
    assert w["status"] == "approved"
    h.command("programme", "review_delegation.revoke", {"reason": "Delegation ended"}, d["id"], d["revision"])
    assert h.lifecycle(w, "publish", status=409)["error"]["code"] == "DELEGATION_INACTIVE"
    assert not h.get("coordinator", "/api/publications")["publications"]


def test_delegated_review_can_publish_while_both_authorities_are_active(h):
    identity(h, "programme", ["programme_lead"])
    r = route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"}])
    d = delegation(h, r); w = submitted(h)
    w = h.command("approver", "workspace.approve", {"reason": "Delegated review", "delegation_id": d["id"]},
                  w["id"], w["revision"])["workspace"]
    assert h.lifecycle(w, "publish")["publication_id"]


@pytest.mark.parametrize("change,code", [("expired", "DELEGATION_INACTIVE"), ("delegator_revoked", "APPROVER_REVOKED"),
                                         ("delegate_revoked", "APPROVER_REVOKED")])
def test_delegation_rechecked_at_publication(h, monkeypatch, change, code):
    identity(h, "programme", ["programme_lead"])
    r = route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"}])
    d = delegation(h, r); w = submitted(h)
    w = h.command("approver", "workspace.approve", {"reason": "Delegated review", "delegation_id": d["id"]},
                  w["id"], w["revision"])["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        if change == "expired":
            expired_now = m.now() + timedelta(days=1, seconds=5)
            freeze_clock(monkeypatch, lambda: expired_now)
            h.clients.pop('coordinator').close()
        else:
            username = "programme" if change == "delegator_revoked" else "approver"
            db.get(m.Identity, h.seed["identities"][username]).disabled = True
    assert h.lifecycle(w, "publish", status=409)["error"]["code"] == code


def test_delegation_cannot_target_unqualified_staff_or_another_step(h):
    identity(h, "programme", ["programme_lead"])
    r = route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"},
                  {"key": "clinical", "label": "Clinical review", "role": "approver"}])
    payload = {"route_id": r["id"], "step_key": "programme", "delegate_id": h.seed["identities"]["staff"],
               "starts_at": m.now().isoformat(), "expires_at": (m.now()+timedelta(days=1)).isoformat(), "reason": "Cannot delegate to staff"}
    assert h.command("programme", "review_delegation.create", payload, status=403)["error"]["code"] == "DELEGATE_INELIGIBLE"
    assert h.command("approver", "review_delegation.create", payload, status=403)["error"]["code"] == "DELEGATION_AUTHORITY"
    h.command("programme", "review_delegation.create", {**payload, "expires_at": (m.now()+timedelta(days=15)).isoformat()}, status=422)


def test_route_activation_overlap_and_effective_boundary_fail_closed(h):
    r = route(h, start="2026-10-06")
    w = h.shift(h.workspace())["workspace"]
    assert h.lifecycle(w, "submit", status=409)["error"]["code"] == "REVIEW_ROUTE_BOUNDARY"
    other = route(h, activate=False)
    assert h.command("approver", "review_route.activate", {"reason": "Overlapping route"}, other["id"], other["revision"], status=409)["error"]["code"] == "ROUTE_OVERLAP"
    h.command("approver", "review_route.retire", {"reason": "Explicit retirement"}, r["id"], r["revision"])
    assert h.lifecycle(w, "submit", status=409)["error"]["code"] == "REVIEW_ROUTE_REQUIRED"


def test_route_retirement_invalidates_submitted_route_instead_of_using_default(h):
    r = route(h); w = submitted(h)
    h.command("approver", "review_route.retire", {"reason": "No implicit fallback"}, r["id"], r["revision"])
    assert h.lifecycle(w, "approve", "approver", status=409)["error"]["code"] == "REVIEW_ROUTE_REQUIRED"
    w = h.lifecycle(w, "reopen")["workspace"]
    assert h.lifecycle(w, "submit", status=409)["error"]["code"] == "REVIEW_ROUTE_REQUIRED"


def test_urgent_amendment_selects_approved_route_not_a_validation_bypass(h):
    identity(h, "programme", ["programme_lead"])
    pub = h.publish(h.shift(h.workspace())["workspace"])
    route(h, [{"key": "programme", "label": "Routine programme", "role": "programme_lead"}],
          urgent=[{"key": "urgent_clinical", "label": "Urgent independent clinical", "role": "approver"}])
    from .test_older_problems_stop import switch_older_problems
    switch_older_problems(h, True)  # the change below leaves the older problem as it is (#4952)
    w = h.command("coordinator", "workspace.create", {"name": "Urgent amendment", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "base_publication_id": pub["publication_id"], "urgency": "urgent", "urgency_reason": "Unexpected staffing change"})["workspace"]
    # D11 retains issued checks for untouched sessions; this test needs an actual changed session.
    from .test_published_operational import update_duty
    shift = h.detail(w)['shifts'][0]
    w = update_duty(h, w, shift, participants=[{'person_id': pid, 'start': shift['start'], 'end': shift['end']}
                                             for pid in h.seed['people'][:2]])
    w = h.lifecycle(w, "submit")["workspace"]
    assert w["review_snapshot"]["steps"][0]["key"] == "urgent_clinical"
    w = h.lifecycle(w, "approve", "approver")["workspace"]
    h.command("coordinator", "availability.record", {"person_id": h.seed["people"][0], "start": "2026-10-04T08:00:00+02:00",
        "end": "2026-10-04T12:00:00+02:00", "kind": "actual_absence", "private_reason": "Private fixture"})
    # Urgent publication also reports mandatory validation before stale approval.
    refused = h.lifecycle(w, "publish", status=422)["error"]
    assert refused["code"] == "VALIDATION_FAILED"
    assert refused["details"]["stale_approval"]["code"] == "STALE_APPROVAL"
    w = h.lifecycle(w, "reopen")["workspace"]
    assert h.lifecycle(w, "submit", status=422)["error"]["code"] == "VALIDATION_FAILED"
    assert h.get("coordinator", "/api/publications")["publications"][0]["id"] == pub["publication_id"]


def test_urgent_without_explicit_route_is_refused(h):
    pub = h.publish(h.shift(h.workspace())["workspace"])
    payload = {"name": "Urgent", "starts_on": "2026-10-04", "ends_on": "2026-10-11", "base_publication_id": pub["publication_id"],
               "urgency": "urgent", "urgency_reason": "Urgent candidate reason"}
    assert h.command("coordinator", "workspace.create", payload, status=409)["error"]["code"] == "URGENT_ROUTE_UNCONFIGURED"
    h.command("coordinator", "workspace.create", {**payload, "base_publication_id": None}, status=422)


def test_review_evidence_is_append_only_at_database_boundary(h):
    w = h.lifecycle(submitted(h), "approve", "approver")["workspace"]
    for statement in ("UPDATE review_decisions SET reason='changed'", "DELETE FROM review_decisions"):
        with pytest.raises(IntegrityError), transaction(h.app.state.engine, write=True) as db:
            db.execute(text(statement))
    assert h.detail(w)["review_progress"]["complete"]


@pytest.mark.parametrize("payload", [
    {"steps": []}, {"steps": [{"key": "x", "label": "X", "role": "admin"}]},
    {"steps": [{"key": "x", "label": "X", "role": "approver", "escalation_role": "approver"}]},
    {"steps": [{"key": "x", "label": "X", "approvals_required": 0}]},
    {"steps": [{"key": "x", "label": "X"}], "urgent_steps": [{"key": "x", "label": "X"}]},
    {"schema_version": 2, "steps": [{"key": "x", "label": "X"}]},
])
def test_unsupported_route_semantics_never_saved(h, payload):
    h.command("admin", "review_route.create", {"name": "Invalid route", "starts_on": "2026-10-01", "definition": payload,
        "reason": "Constructed invalid configuration"}, status=422)
    assert not h.get("admin", "/api/review-routes")["routes"]


def test_a_self_approval_permission_never_passes_through_a_delegation(h):
    # The delegator built the rota; their delegate holds a permission. The delegate may not approve it on their behalf.
    identity(h, "programme", ["programme_lead", "coordinator"])
    r = route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"}])
    d = delegation(h, r)
    h.command("admin", "self_approval.grant", {"role": "approver", "actions": ["rota.approve"], "starts_on": "2026-01-01", "ends_on": "2027-01-01",
              "reason": "Short of approvers"})
    w = h.command("programme", "workspace.create", {"name": "Delegator built", "starts_on": "2026-10-04", "ends_on": "2026-10-11"})["workspace"]
    w = h.shift(w)["workspace"]
    w = h.command("programme", "workspace.submit", {"reason": "Ready"}, w["id"], w["revision"])["workspace"]
    progress = h.get('approver', '/api/workspaces/' + w['id'] + '?view=compact')['review_progress']
    assert progress['can_decide'] is False
    assert progress['can_decide_as_self'] is False
    assert progress['delegation_ids'] == []
    refused = h.command("approver", "workspace.approve", {"reason": "Delegated review", "delegation_id": d["id"]},
                        w["id"], w["revision"], status=403)
    assert refused["error"]["code"] == "SELF_APPROVAL"


def test_review_notice_uses_the_pending_route_step_and_excludes_contributors(h):
    identity(h, "programme", ["programme_lead"])
    identity(h, "next_approver", ["approver"])
    route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"},
              {"key": "clinical", "label": "Clinical review", "role": "approver"}])
    w = submitted(h)
    with transaction(h.app.state.engine, write=True) as db:
        first = db.scalar(select(m.Outbox).where(
            m.Outbox.event_key.like(f"review:{w['id']}:%"),
            m.Outbox.payload["step_key"].as_string() == "programme"))
        assert first is not None
        deliver_notifications(db, first)
        notes = list(db.scalars(select(m.Notification).where(m.Notification.outbox_id == first.id)))
    assert {note.identity_id for note in notes} == {
        h.seed["identities"]["admin"], h.seed["identities"]["programme"]}
    w = h.lifecycle(w, "approve", "programme")["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        old = db.scalar(select(m.Outbox).where(m.Outbox.id == first.id))
        second = db.scalar(select(m.Outbox).where(
            m.Outbox.event_key.like(f"review:{w['id']}:%"),
            m.Outbox.payload["step_key"].as_string() == "clinical"))
        assert old.state == "superseded" and second is not None
        deliver_notifications(db, second)
        notes = list(db.scalars(select(m.Notification).where(m.Notification.outbox_id == second.id)))
    assert {note.identity_id for note in notes} == {
        h.seed["identities"]["admin"], h.seed["identities"]["approver"],
        h.seed["identities"]["next_approver"]}
    assert h.seed["identities"]["coordinator"] not in {note.identity_id for note in notes}


def test_review_notice_is_settled_on_final_approval_and_resubmission_is_one_new_notice(h):
    w = submitted(h)
    with transaction(h.app.state.engine, write=True) as db:
        first = db.scalar(select(m.Outbox).where(m.Outbox.event_key.like(f"review:{w['id']}:%")))
        assert first is not None
    w = h.lifecycle(w, "approve", "approver")["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        assert db.get(m.Outbox, first.id).state == "superseded"
        review_rows = list(db.scalars(select(m.Outbox).where(
            m.Outbox.event_key.like(f"review:{w['id']}:%"))))
        assert len(review_rows) == 1
        assert db.scalar(select(m.Outbox.id).where(m.Outbox.event_key.like(f"review:{w['id']}:%"),
                                                 m.Outbox.state.in_(("queued", "retry")))) is None
    w = h.lifecycle(w, "reopen")["workspace"]
    w = h.lifecycle(w, "submit")["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        active = list(db.scalars(select(m.Outbox).where(m.Outbox.event_key.like(f"review:{w['id']}:%"),
                                                        m.Outbox.state.in_(("queued", "retry")))) )
        assert len(active) == 1


def test_submitter_is_excluded_even_when_self_approval_is_allowed(h):
    submitter = identity(h, "self_reviewer", ["coordinator", "approver"], h.seed["people"][2])
    h.command("admin", "self_approval.grant", {
        "role": "approver", "actions": ["rota.approve"], "starts_on": "2026-01-01",
        "ends_on": "2027-01-01", "reason": "Synthetic self approval coverage"})
    w = h.command("self_reviewer", "workspace.create", {
        "name": "Self approval rota", "starts_on": "2026-10-04", "ends_on": "2026-10-11"})["workspace"]
    w = h.shift(w, people=[h.seed["people"][2]], role="self_reviewer")["workspace"]
    w = h.command("self_reviewer", "workspace.submit", {"reason": "Ready for review"}, w["id"], w["revision"])["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        event_row = db.scalar(select(m.Outbox).where(m.Outbox.event_key.like(f"review:{w['id']}:%")))
        deliver_notifications(db, event_row)
        notes = {note.identity_id for note in db.scalars(select(m.Notification).where(m.Notification.outbox_id == event_row.id))}
    assert submitter not in notes
    assert h.seed["identities"]["approver"] in notes


def test_submitter_is_excluded_from_later_step_by_person(h):
    submitter = identity(h, "later_self_reviewer", ["coordinator", "approver"], h.seed["people"][2])
    second_sign_in = identity(h, "later_self_reviewer_other_login", ["approver"], h.seed["people"][2])
    identity(h, "programme", ["programme_lead"])
    h.command("admin", "self_approval.grant", {
        "role": "approver", "actions": ["rota.approve"], "starts_on": "2026-01-01",
        "ends_on": "2027-01-01", "reason": "Synthetic self approval coverage"})
    route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead"},
              {"key": "clinical", "label": "Clinical review", "role": "approver"}])
    w = h.command("later_self_reviewer", "workspace.create", {
        "name": "Later step self approval rota", "starts_on": "2026-10-04", "ends_on": "2026-10-11"})["workspace"]
    w = h.shift(w, people=[h.seed["people"][2]], role="later_self_reviewer")["workspace"]
    w = h.command("later_self_reviewer", "workspace.submit", {"reason": "Ready for review"},
                  w["id"], w["revision"])["workspace"]
    w = h.lifecycle(w, "approve", "programme")["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        event_row = db.scalar(select(m.Outbox).where(
            m.Outbox.event_key.like(f"review:{w['id']}:%"),
            m.Outbox.payload["step_key"].as_string() == "clinical",
            m.Outbox.state.in_(("queued", "retry", "available_in_app"))))
        assert event_row is not None
        deliver_notifications(db, event_row)
        notes = {note.identity_id for note in db.scalars(
            select(m.Notification).where(m.Notification.outbox_id == event_row.id))}
    assert submitter not in notes
    assert second_sign_in not in notes
    assert h.seed["identities"]["approver"] in notes



@pytest.mark.parametrize("role", ["approver", "coordinator"])
def test_resubmission_after_delivered_notice_opens_one_new_notice(h, role):
    w = submitted(h)
    with transaction(h.app.state.engine, write=True) as db:
        first = db.scalar(select(m.Outbox).where(m.Outbox.event_key.like(f"review:{w['id']}:%")))
        deliver_notifications(db, first)
        first.state = "available_in_app"
    w = h.lifecycle(w, "reopen", role)["workspace"]
    w = h.lifecycle(w, "submit")["workspace"]
    with transaction(h.app.state.engine) as db:
        active = list(db.scalars(select(m.Outbox).where(
            m.Outbox.event_key.like(f"review:{w['id']}:%"),
            m.Outbox.state.in_(("queued", "retry")))))
        assert len(active) == 1 and active[0].id != first.id
        assert db.get(m.Outbox, first.id).state == "superseded"


def test_restore_of_standalone_submitted_rota_opens_one_notice(h):
    w = submitted(h)
    w = h.command("coordinator", "workspace.archive", {"reason": "Archive submitted rota"},
                  w["id"], w["revision"])["workspace"]
    w = h.command("coordinator", "workspace.restore", {"reason": "Restore submitted rota"},
                  w["id"], w["revision"])["workspace"]
    with transaction(h.app.state.engine) as db:
        active = list(db.scalars(select(m.Outbox).where(
            m.Outbox.event_key.like(f"review:{w['id']}:%"),
            m.Outbox.state.in_(("queued", "retry", "available_in_app")))))
        assert len(active) == 1
        assert active[0].state == "queued" and active[0].payload["step_key"] == "independent_review"



def test_legacy_review_notice_without_decision_count_is_reused(h):
    w = submitted(h)
    with transaction(h.app.state.engine, write=True) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.event_key.like(f"review:{w['id']}:%")))
        event.payload = {key: value for key, value in event.payload.items() if key != "decision_count"}
        workspace = db.get(m.Workspace, w["id"])
        from apps.api.services.published_changes import on_reviewed
        on_reviewed(db, SimpleNamespace(department_id=h.seed["department_id"], identity_id=h.seed["identities"]["coordinator"]),
                    workspace, "Legacy notice compatibility")
        rows = list(db.scalars(select(m.Outbox).where(m.Outbox.event_key.like(f"review:{w['id']}:%"))))
        assert len(rows) == 1


@pytest.mark.parametrize("action", ["returned", "reopened", "archived", "approved"])
def test_review_notice_is_settled_by_every_review_end(h, action):
    w = submitted(h)
    with transaction(h.app.state.engine, write=True) as db:
        event_id = db.scalar(select(m.Outbox.id).where(m.Outbox.event_key.like(f"review:{w['id']}:%")))
    if action == "approved":
        h.lifecycle(w, "approve", "approver")
    elif action == "returned":
        h.lifecycle(w, "reopen", "approver")
    elif action == "reopened":
        h.lifecycle(w, "reopen", "coordinator")
    else:
        h.command("coordinator", "workspace.archive", {"reason": "Archive submitted test rota"}, w["id"], w["revision"])
    with transaction(h.app.state.engine, write=True) as db:
        settled = db.get(m.Outbox, event_id)
        assert settled.state == "superseded"
        assert db.scalar(select(m.Outbox.id).where(m.Outbox.event_key.like(f"review:{w['id']}:%"),
                                                   m.Outbox.state.in_(("queued", "retry")))) is None


def test_review_audience_stays_bounded_for_a_medium_department(h):
    with transaction(h.app.state.engine, write=True) as db:
        people = [m.Person(organisation_id=h.seed["organisation_id"], display_name=f"Synthetic notice person {n:03}")
                  for n in range(150)]
        db.add_all(people)
    for n in range(2):
        identity(h, f"notice_reviewer_{n:02}", ["approver"])

    def deliver_and_count(workspace):
        with transaction(h.app.state.engine, write=True) as db:
            event_row = db.scalar(select(m.Outbox).where(m.Outbox.event_key.like(f"review:{workspace['id']}:%")))
        statements = []

        def count_statement(*args):
            statements.append(args[2])

        event.listen(h.app.state.engine, "before_cursor_execute", count_statement)
        try:
            with transaction(h.app.state.engine, write=True) as db:
                deliver_notifications(db, event_row)
        finally:
            event.remove(h.app.state.engine, "before_cursor_execute", count_statement)
        return len(statements)

    two = submitted(h)
    two_statements = deliver_and_count(two)
    for n in range(2, 12):
        identity(h, f"notice_reviewer_{n:02}", ["approver"])
    twelve = submitted(h)
    twelve_statements = deliver_and_count(twelve)
    assert twelve_statements - two_statements <= 20, (two_statements, twelve_statements)


def test_review_notice_rechecks_route_before_page_and_approval(h):
    review = route(h, [{"key": "clinical", "label": "Clinical review", "role": "approver"}])
    w = submitted(h)
    h.command("approver", "review_route.retire", {"reason": "Route changed after notice"}, review["id"], review["revision"])
    path = "/api/workspaces/" + w["id"] + "?view=compact"
    assert h.get("approver", path)["review_progress"]["can_decide"] is False
    assert h.lifecycle(w, "approve", "approver", status=409)["error"]["code"] in {
        "STALE_REVIEW_ROUTE", "REVIEW_ROUTE_REQUIRED"}


def test_review_notice_rechecks_prior_decisions_before_page_and_approval(h):
    identity(h, "reviewer_two", ["approver"])
    route(h, [{"key": "clinical", "label": "Two reviewers", "approvals_required": 2}])
    w = h.lifecycle(submitted(h), "approve", "approver")["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w["id"]).submitted_fingerprint = "stale-review-fingerprint"
    path = "/api/workspaces/" + w["id"] + "?view=compact"
    assert h.get("reviewer_two", path)["review_progress"]["can_decide"] is False
    assert h.lifecycle(w, "approve", "reviewer_two", status=409)["error"]["code"] == "STALE_APPROVAL"
