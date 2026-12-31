"""Settings for changes to a published rota (#4952): Setting 2 (`absence_can_publish_uncovered`), canonical
per-point absence-open classification & ordering (`supervision` -> `team_lead` -> `skill` -> `place`),
exact confirmation digest binding, rejection return, immutable setting snapshot, and release-note defaults."""
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .clock_support import freeze_clock
from .test_governed_leadership import line as team_lead_line
from .test_older_problems_stop import MON, OK, Rota, switch_older_problems
from .test_published_replace_hands_over import colleague
from .test_published_supervisor_for_who_stays import absent, seat, send

START, END = f'{MON}T08:00:00+02:00', f'{MON}T12:00:00+02:00'


@pytest.fixture(autouse=True)
def before_the_duties(monkeypatch):
    real = m.clock_now
    ahead = datetime(2026, 9, 18, 10, tzinfo=UTC) - real()
    freeze_clock(monkeypatch, lambda: real() + ahead)


def four_point_duty(h):
    """Published duty where one absence leaves open ALL four canonical points:
    supervision (trainee stays unpaired), team_lead, skill (required capability), and open place (minimum=3)."""
    supervisor, stays, trainee = h.seed['people']
    skill = h.configure('capabilities', {'name': 'Ultrasound', 'starts_on': '2020-01-01'})['record']['id']
    h.command('credentialer', 'grant.create', {'person_id': supervisor, 'capability_id': skill,
                                               'starts_on': '2020-01-01', 'evidence': 'Synthetic grant'})
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Supervised Procedure', 'starts_on': '2020-01-01', 'definition': {
        'purpose': 'staffed',
        'requirements': [{'minimum': 3, 'capabilities': [{'capability_id': skill, 'minimum': 1}]}],
        'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                        'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
                        'require_pairing': True},
    }})['record']['id']
    lead_rule = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads', 'catalogue_version': 1, 'reason': 'Require team lead',
        'lines': [team_lead_line(typ, (supervisor,), continuity='continuous')],
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Activate team lead rule'}, lead_rule['id'], lead_rule['revision'])
    w = h.workspace('Four-point published rota')
    w = h.shift(w, START, END, typ=typ, people=[
        {'person_id': supervisor, 'start': START, 'end': END, 'participation': 'supervisor', 'team_lead': True},
        {'person_id': stays, 'start': START, 'end': END, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
    ])['workspace']
    pub_id = h.publish(w)['publication_id']
    [duty] = h.get('coordinator', '/api/publications/' + pub_id)['snapshot']['shifts']
    return supervisor, trainee, stays, skill, pub_id, duty


def test_setting_2_defaults_strict_validation_undo_audit_and_no_input_bump(h):
    me = h.get('admin', '/api/me')
    dept, org = me['department'], me['organisation']
    assert dept['older_problems_stop'] is False
    assert dept['absence_can_publish_uncovered'] is True

    # Strict boolean validation rejects non-booleans.
    base_payload = {
        'department_name': dept['name'], 'department_revision': dept['revision'],
        'organisation_name': org['name'], 'timezone': org['timezone'], 'week_start': org['week_start'],
        'weekend_days': dept['weekend_days'], 'leave_reason_display': dept['leave_reason_display'],
        'swap_auto_prepare': dept['swap_auto_prepare'], 'swap_auto_publish': dept['swap_auto_publish'],
        'reason': 'Strict bool test',
    }
    for bad in ('no', 0, 'false', []):
        refused = h.command('admin', 'department.settings', {**base_payload, 'absence_can_publish_uncovered': bad},
                            target=dept['id'], revision=org['revision'], status=422)
        assert 'error' in refused

    with transaction(h.app.state.engine) as db:
        before_org = db.get(m.Organisation, org['id'])
        revs_before = (before_org.input_revision, before_org.availability_revision)

    saved = switch_older_problems(h, False, absence_can_publish_uncovered=False)
    assert saved['department']['absence_can_publish_uncovered'] is False
    assert saved['previous']['absence_can_publish_uncovered'] is True

    # Changing Setting 2 must not invalidate scheduling inputs.
    with transaction(h.app.state.engine) as db:
        after_org = db.get(m.Organisation, org['id'])
        assert (after_org.input_revision, after_org.availability_revision) == revs_before

    # Audit log records the department.settings change on the very first save.
    with transaction(h.app.state.engine) as db:
        audit_ev = db.scalar(select(m.AuditEvent).where(
            m.AuditEvent.action == 'department.settings', m.AuditEvent.target_id == dept['id']
        ).order_by(m.AuditEvent.created_at.desc()))
        assert audit_ev is not None

    # Undo puts Setting 2 back to True using the returned `previous` snapshot, and settings history records False -> True.
    reverted = h.command('admin', 'department.settings', {**saved['previous'], 'reason': 'Undo setting change'},
                         target=dept['id'], revision=saved['organisation']['revision'])
    assert reverted['department']['absence_can_publish_uncovered'] is True
    assert h.get('admin', '/api/me')['department']['absence_can_publish_uncovered'] is True
    hist_after = h.get('admin', '/api/settings/history?section=changes')['entries']
    assert any(
        c['field'] == 'absence_can_publish_uncovered' and c.get('was') is False and c.get('now') is True
        for entry in hist_after for c in entry['changes']
    )


def test_all_four_absence_open_points_ordered_confirmed_audited_and_never_look_covered(h):
    supervisor, trainee, _, skill, pub_id, duty = four_point_duty(h)

    changed = absent(h, pub_id, duty, supervisor)
    # Domain validation still emits mandatory error findings (never weakened).
    codes_error = {f['code'] for f in changed['validation']['findings'] if f['severity'] == 'error'}
    assert {'SUPERVISION_PAIRING', 'LEAD_GAP', 'COVERAGE_GAP'} <= codes_error
    assert changed['validation']['stopping_count'] == 0
    assert changed['change']['must_fix'] == []
    assert changed['absence_can_publish_uncovered'] is True

    # Canonical order: supervision -> team_lead -> skill -> place.
    points = changed['absence_open_points']
    assert [p['point_kind'] for p in points] == ['supervision', 'team_lead', 'skill', 'place']
    assert points[0]['person_id'] == trainee
    assert points[2]['capability_id'] == skill
    assert 'Ultrasound' in points[2]['sentence']

    # Sending succeeds and produces all 4 explicit per-point review items in canonical order.
    sent = send(h, pub_id, changed)
    ws = sent['workspace']
    items = sent['review_items']
    assert [i['kind'] for i in items] == ['absence_open_point'] * 4
    assert [i['source']['point_kind'] for i in items] == ['supervision', 'team_lead', 'skill', 'place']
    assert all(i['source']['evidence_hash'] and i['source']['finding_key'] for i in items)

    # Empty decisions, partial decisions, rejected_review_item_ids=[], duplicate, wrong kind, wrong hash all rejected.
    assert h.command('approver', 'workspace.approve', {'reason': 'Missing'}, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
    assert h.command('approver', 'workspace.approve', {'reason': 'Blank', 'rejected_review_item_ids': []}, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'Partial reject shortcut bypass', 'rejected_review_item_ids': [items[0]['id']],
    }, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'All reject shortcut', 'rejected_review_item_ids': [i['id'] for i in items],
    }, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'Only three',
        'decisions': [{'item_id': i['id'], 'kind': 'absence_open_point', 'accept': True,
                       'evidence_hash': i['source']['evidence_hash']} for i in items[:3]],
    }, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'Wrong kind',
        'decisions': [{'item_id': i['id'], 'kind': 'gap', 'accept': True} for i in items],
    }, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_ITEM_CHANGED'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'Omitted evidence hash on accept',
        'decisions': [{'item_id': i['id'], 'kind': 'absence_open_point', 'accept': True} for i in items],
    }, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_ITEM_CHANGED'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'Whitespace evidence hash',
        'decisions': [{
            'item_id': i['id'], 'kind': 'absence_open_point', 'accept': True,
            'evidence_hash': '   ' if idx == 0 else i['source']['evidence_hash'],
        } for idx, i in enumerate(items)],
    }, ws['id'], ws['revision'], status=422)['error']['code'] == 'SCHEMA_INVALID'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'Omitted evidence hash on reject',
        'decisions': [{
            'item_id': i['id'], 'kind': 'absence_open_point', 'accept': idx != 0,
            **({'reason': 'Missing hash reject'} if idx == 0 else {'evidence_hash': i['source']['evidence_hash']}),
        } for idx, i in enumerate(items)],
    }, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_ITEM_CHANGED'
    assert h.command('approver', 'workspace.approve', {
        'reason': 'Stale digest',
        'decisions': [{
            'item_id': i['id'], 'kind': 'absence_open_point', 'accept': True,
            'evidence_hash': '0' * 64 if idx == 0 else i['source']['evidence_hash'],
        } for idx, i in enumerate(items)],
    }, ws['id'], ws['revision'], status=409)['error']['code'] == 'REVIEW_ITEM_CHANGED'
    # None of the rejected attempts moved the workspace out of submitted review.
    assert h.detail(ws)['workspace']['status'] == 'submitted'

    # Confirming every point one by one succeeds and writes audit evidence with exact digests.
    decisions = [{'item_id': i['id'], 'kind': 'absence_open_point', 'accept': True,
                  'evidence_hash': i['source']['evidence_hash']} for i in items]
    approved = h.command('approver', 'workspace.approve', {'reason': 'Urgent absence confirmed', 'decisions': decisions},
                         ws['id'], ws['revision'])
    assert approved['workspace']['status'] == 'approved'
    recorded = approved['review_item_decisions']
    assert [(r['point_kind'], r['evidence_hash'], r['accept']) for r in recorded] == [
        (i['source']['point_kind'], i['source']['evidence_hash'], True) for i in items
    ]
    with transaction(h.app.state.engine) as db:
        audit = db.scalar(select(m.AuditEvent).where(
            m.AuditEvent.target_id == ws['id'], m.AuditEvent.action == 'workspace.approve'
        ).order_by(m.AuditEvent.created_at.desc()))
        assert audit is not None
        assert len(audit.detail['review_item_decisions']) == 4
        assert [r['evidence_hash'] for r in audit.detail['review_item_decisions']] == [i['source']['evidence_hash'] for i in items]

    # Publishing commits the absence while the duty STILL shows as open / understaffed (never looks covered).
    published = h.lifecycle(approved['workspace'], 'publish')
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, published['publication_id'])
        assert any(c['status'] == 'gap' and c['places_open'] > 0 for c in pub.validation['coverage'])
        assert {'SUPERVISION_PAIRING', 'LEAD_GAP', 'COVERAGE_GAP'} <= {
            f['code'] for f in pub.validation['findings'] if f['severity'] == 'error'
        }
        assert list(db.execute(select(m.Availability.person_id, m.Availability.kind))) == [(supervisor, 'actual_absence')]


def test_setting_2_off_refuses_uncovered_absence_even_when_setting_1_is_off(h):
    supervisor, _, _, _, pub_id, duty = four_point_duty(h)
    switch_older_problems(h, False, absence_can_publish_uncovered=False)
    changed = absent(h, pub_id, duty, supervisor)
    assert changed['absence_can_publish_uncovered'] is False
    assert changed['validation']['stopping_count'] >= 1
    assert changed['change']['must_fix'][0]['code'] == 'SUPERVISION_PAIRING'  # supervision stands first
    refused = send(h, pub_id, changed, status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'


def test_rejecting_one_open_point_returns_change_to_coordinator_and_audits_rejection(h):
    supervisor, _, _, _, pub_id, duty = four_point_duty(h)
    sent = send(h, pub_id, absent(h, pub_id, duty, supervisor))
    ws, items = sent['workspace'], sent['review_items']
    decisions = [
        {'item_id': i['id'], 'kind': 'absence_open_point', 'accept': idx != 0,
         **({'reason': 'Cover supervision before publishing'} if idx == 0 else {}),
         'evidence_hash': i['source']['evidence_hash']}
        for idx, i in enumerate(items)
    ]
    returned = h.command('approver', 'workspace.approve', {'reason': 'Cover supervision first', 'decisions': decisions},
                         ws['id'], ws['revision'])
    assert returned['workspace']['status'] == 'draft'
    assert returned['workspace']['return_note']['reason'] == 'Cover supervision first'
    assert [r['id'] for r in returned['rejected_review_items']] == [items[0]['id']]
    assert returned['review_item_decisions'][0]['accept'] is False
    assert returned['review_item_decisions'][0]['evidence_hash'] == items[0]['source']['evidence_hash']

    pending = h.get('coordinator', f'/api/publications/{pub_id}/pending-changes')
    assert pending['changes'][0]['returned']['reason'] == 'Cover supervision first'


def test_exact_confirmation_binding_rejects_stale_or_altered_open_points_at_publish(h):
    supervisor, _, _, _, pub_id, duty = four_point_duty(h)
    sent = send(h, pub_id, absent(h, pub_id, duty, supervisor))
    ws, items = sent['workspace'], sent['review_items']
    decisions = [{'item_id': i['id'], 'kind': 'absence_open_point', 'accept': True,
                  'evidence_hash': i['source']['evidence_hash']} for i in items]
    approved = h.command('approver', 'workspace.approve', {'reason': 'Confirmed', 'decisions': decisions},
                         ws['id'], ws['revision'])['workspace']

    # Tamper recorded evidence digest to simulate changed point evidence at publication time -> must reject!
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, approved['id'])
        tampered = [{**d, 'evidence_hash': 'f' * 64} if idx == 0 else d
                    for idx, d in enumerate(row.validation['review_item_decisions'])]
        row.validation = {**row.validation, 'review_item_decisions': tampered}
    refused = h.lifecycle(approved, 'publish', status=409)['error']
    assert refused['code'] == 'STALE_APPROVAL'


def test_rota_or_rule_change_after_approval_forces_reconfirmation(h):
    rota = Rota(h, minimum=1)
    sent = rota.send(('absence', 0, {'absence_reason': 'Sick'}))
    ws, [item] = sent['workspace'], sent['review_items']
    approved = h.command('approver', 'workspace.approve', {
        'reason': 'Confirmed open place',
        'decisions': [{'item_id': item['id'], 'kind': 'absence_open_point', 'accept': True,
                       'evidence_hash': item['source']['evidence_hash']}],
    }, ws['id'], ws['revision'])['workspace']
    # After approval, tighten the duty type minimum from 1 to 2 so the open-place evidence changes!
    cat = h.get('admin', '/api/catalogues')
    duty_type = next(t for t in cat['assignment_types'] if t['id'] == rota.duty)
    h.configure('assignment_types', {
        'name': duty_type['name'], 'starts_on': duty_type['starts_on'],
        'definition': {**duty_type['definition'], 'requirements': [{'minimum': 2}]},
    }, duty_type['id'], duty_type['revision'])
    refused = h.lifecycle(approved, 'publish', status=409)['error']
    assert refused['code'] in {'STALE_APPROVAL', 'STALE_INPUTS'}


def test_supervisor_handover_is_an_additional_change_while_unpaired_absence_follows_setting_2(h):
    """Per #5432 + #5095: leaving the absent supervisor's trainee unpaired is absence-only (follows Setting 2
    with supervision FIRST), whereas naming another supervisor in a handover is an additional change and is
    judged by ordinary mandatory blocking (both for open places and for supervisor capacity breaches)."""
    supervisor, stays, trainee = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Clinic', 'starts_on': '2020-01-01', 'definition': {
        'purpose': 'staffed', 'requirements': [{'minimum': 3}],
        'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                        'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
                        'require_pairing': True},
    }})['record']['id']
    w = h.workspace('Handover vs absence-only')
    w = h.shift(w, START, END, typ=typ, people=[
        {'person_id': supervisor, 'start': START, 'end': END, 'participation': 'supervisor'},
        {'person_id': stays, 'start': START, 'end': END, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
    ])['workspace']
    pub_id = h.publish(w)['publication_id']
    [duty] = h.get('coordinator', '/api/publications/' + pub_id)['snapshot']['shifts']

    # Absence alone (nobody named): absence-only -> both supervision (FIRST) and place are open points for approver confirmation!
    unpaired = absent(h, pub_id, duty, supervisor)
    assert [p['point_kind'] for p in unpaired['absence_open_points']] == ['supervision', 'place']
    undone = h.command('coordinator', 'publication.change.undo', {'change_id': unpaired['change']['id'], 'reason': 'Undo'},
                       target=pub_id, revision=unpaired['workspace']['revision'])

    # Absence + naming `stays` to supervise trainee: one more change (not absence-only), so the remaining open place blocks!
    handed = absent(h, pub_id, duty, supervisor, {trainee: stays}, after=undone)
    assert any(f['code'] == 'COVERAGE_GAP' for f in handed['change']['must_fix'])
    assert send(h, pub_id, handed, status=422)['error']['code'] == 'VALIDATION_FAILED'

    # Invalid handover exceeding staying supervisor's capacity (trainees_per_supervisor=1) also blocks!
    second_trainee = h.configure('people', {'display_name': 'Fictional Trainee Two'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': second_trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    h.command('credentialer', 'eligibility.create', {'person_id': second_trainee, 'service_id': h.seed['services'][0],
                                                     'starts_on': '2020-01-01'})
    w2 = h.workspace('Capacity breach handover', '2026-10-12', '2026-10-19')
    s2, e2 = '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00'
    w2 = h.shift(w2, s2, e2, typ=typ, people=[
        {'person_id': supervisor, 'start': s2, 'end': e2, 'participation': 'supervisor'},
        {'person_id': stays, 'start': s2, 'end': e2, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': s2, 'end': e2, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': second_trainee, 'start': s2, 'end': e2, 'participation': 'trainee', 'supervisor_person_id': stays},
    ])['workspace']
    pub2 = h.publish(w2)['publication_id']
    [duty2] = h.get('coordinator', '/api/publications/' + pub2)['snapshot']['shifts']
    over = absent(h, pub2, duty2, supervisor, {trainee: stays})
    assert any(f['code'] == 'SUPERVISOR_CAPACITY' for f in over['change']['must_fix'])
    assert send(h, pub2, over, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_mixed_change_with_absence_and_replacement_never_bypasses_mandatory_blocking(h):
    """Adding a replacement/add/move in the same change set makes it NOT absence-only: open place MUST stop."""
    rota = Rota(h, minimum=1)
    extra = colleague(h, 'Fictional Fourth', supervises=False)
    refused = rota.send(('absence', 0, {'absence_reason': 'Sick'}),
                        ('replace', 3, {'person_id': extra}))['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert 'COVERAGE_GAP' in {f['code'] for f in refused['details']['findings'] if f['severity'] == 'error'}


def test_immutable_setting_2_snapshot_across_send_approve_and_projection_invalidation(h):
    """Live while draft (lists/projections update on toggle); pinned in review_snapshot from send through approval."""
    rota = Rota(h, minimum=1)
    # Stage absence while Setting 2 = True -> stopping_count == 0
    staged = h.command('coordinator', 'publication.change', {
        'kind': 'absence', 'shift_id': rota.rows[0]['id'],
        'assignment_id': rota.rows[0]['participants'][0]['id'],
        'absence_reason': 'Sick', 'reason': 'Reported sick',
    }, target=rota.publication)
    assert staged['validation']['stopping_count'] == 0
    hidden_id = staged['workspace']['id']

    # Toggle Setting 2 to False while draft -> pending-changes & fix-list immediately reflect it!
    switch_older_problems(h, False, absence_can_publish_uncovered=False)
    assert h.get('coordinator', f'/api/publications/{rota.publication}/pending-changes')['workspace']['validation']['stopping_count'] == 1
    assert h.get('coordinator', f'/api/workspaces/{hidden_id}/fix-list')['summary']['must'] == 1

    # Toggle back to True and send -> pins absence_can_publish_uncovered=True in review_snapshot!
    switch_older_problems(h, False, absence_can_publish_uncovered=True)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Send urgent absence'},
                     target=rota.publication, revision=staged['workspace']['revision'])
    candidate = sent['workspace']
    with transaction(h.app.state.engine) as db:
        snap = db.get(m.Workspace, candidate['id']).review_snapshot
        assert snap['older_problems_stop'] is False
        assert snap['absence_can_publish_uncovered'] is True

    # Change Setting 2 to False AFTER sending -> does NOT invalidate the sent change!
    switch_older_problems(h, False, absence_can_publish_uncovered=False)
    cand_row = next(w for w in h.get('coordinator', '/api/workspaces')['workspaces'] if w['id'] == candidate['id'])
    assert cand_row['health']['summary']['fix_list']['summary']['must'] == 0
    [item] = sent['review_items']
    approved = h.command('approver', 'workspace.approve', {
        'reason': 'Pinned setting holds',
        'decisions': [{'item_id': item['id'], 'kind': 'absence_open_point', 'accept': True,
                       'evidence_hash': item['source']['evidence_hash']}],
    }, candidate['id'], candidate['revision'])['workspace']
    published_id = h.lifecycle(approved, 'publish')['publication_id']

    # Next absence sent AFTER the setting change obeys the new setting (False -> refused!).
    rows_after = sorted(h.get('coordinator', '/api/publications/' + published_id)['snapshot']['shifts'], key=lambda r: r['start'])
    second = h.command('coordinator', 'publication.change', {
        'kind': 'absence', 'shift_id': rows_after[1]['id'],
        'assignment_id': rows_after[1]['participants'][0]['id'],
        'absence_reason': 'Sick', 'reason': 'Second absence',
    }, target=published_id)
    assert second['validation']['stopping_count'] == 1
    refused = h.command('coordinator', 'publication.changes.submit', {'reason': 'Should refuse'},
                        target=published_id, revision=second['workspace']['revision'], status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'


def test_release_notes_and_client_settings_state_both_defaults(client_modules):
    bundle = json.loads((Path(__file__).resolve().parents[1] / 'packages/contracts/release_notes.json').read_text(encoding='utf-8'))
    release = next(r for r in bundle['releases'] if r['version'] == '0.1.9')
    release_text = ' '.join(item['text'] for item in release['items'])
    assert 'older problems stop a change defaults to No' in release_text
    assert 'absence can be published before cover defaults to Yes' in release_text

    from tests.test_client_settings_sections import run_section
    out = run_section(client_modules, 'changes', """
const text = k => rowOf(k).textContent;
out.older = text('older_problems_stop');
out.absence = text('absence_can_publish_uncovered');
out.checked = [control('older_problems_stop').checked, control('absence_can_publish_uncovered').checked];
""")
    assert 'Default: No.' in out['older']
    assert 'Default: Yes.' in out['absence']
    assert out['checked'] == [False, True]
