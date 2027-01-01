"""Stored counting rules without line dates or rule end dates read as a 1-year block (issue #4395)."""
from copy import deepcopy
from datetime import date, datetime, timedelta
import uuid

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from packages.domain import rule_lines
from packages.domain.validation import evaluate


RULE_START = date(2026, 10, 1)
RULE_END = RULE_START + timedelta(days=rule_lines.BLOCK_YEAR)  # 2027-10-01


def _counting_definition(version, catalogue_id, line_id, bound, value, *, metric, dated=False):
    level = 'medium' if bound == 'target' else 'mandatory'
    own_line = {
        'id': line_id,
        'numbers': {bound: {'value': value, 'level': level}},
        'settings': {'block_quota': {'metric': metric}},
    }
    if dated:
        own_line['starts_on'] = RULE_START.isoformat()
        own_line['ends_on'] = RULE_END.isoformat()
    return {
        'scope': {},
        'severity': 'mandatory' if level == 'mandatory' else 'advisory',
        'rule': {
            'kind': 'catalogue',
            'id': catalogue_id,
            'catalogue_version': version,
            'on': True,
            'settings': {},
            'lines': [own_line],
        },
    }


def _store_rule_before_read(h, definition, *, policy_id=None):
    """Insert an active catalogue rule directly into the database before anything reads it."""
    ident = policy_id or str(uuid.uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        for old in db.query(m.Policy).filter_by(department_id=h.seed['department_id'], status='active'):
            if old.kind == 'catalogue' and (old.definition or {}).get('rule', {}).get('id') == definition['rule']['id']:
                old.status, old.active = 'retired', False
        db.add(m.Policy(
            id=ident,
            department_id=h.seed['department_id'],
            name='Synthetic counting limit',
            kind='catalogue',
            status='active',
            active=True,
            owner='Synthetic owner',
            source='Synthetic stored row',
            starts_on=RULE_START,
            ends_on=None,
            created_by=h.seed['identities']['coordinator'],
            definition=deepcopy(definition),
        ))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    rule_lines._expanded.cache_clear()
    rule_lines._sources.cache_clear()
    return ident


def _store_draft_workspace_directly(h, *, starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11)):
    """Insert a draft rota with one session directly so opening/checking/submitting run before any prior read."""
    wid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        atype = db.get(m.AssignmentType, h.seed['type'])
        db.add(m.Workspace(
            id=wid,
            department_id=h.seed['department_id'],
            name='Pre-existing synthetic rota',
            starts_on=starts_on,
            ends_on=ends_on,
            status='draft',
            created_by=h.seed['identities']['coordinator'],
            last_edited_by=h.seed['identities']['coordinator'],
        ))
        db.flush()
        db.add(m.Shift(
            id=sid,
            workspace_id=wid,
            assignment_type_id=atype.id,
            type_revision=atype.revision,
            type_snapshot=record(atype),
            location_id=h.seed['locations'][0],
            start=datetime.fromisoformat(f'{starts_on.isoformat()}T08:00:00+02:00'),
            end=datetime.fromisoformat(f'{starts_on.isoformat()}T12:00:00+02:00'),
        ))
        db.flush()
        db.add(m.ShiftService(shift_id=sid, service_id=h.seed['services'][0]))
    return wid


@pytest.mark.parametrize('version,catalogue_id,metric', [
    (1, 'other_counts_per_period', 'session_units'),
    (2, 'workload_limit', 'session_units'),
])
def test_undated_counting_rule_stored_before_first_read_allows_rules_page_and_every_rota_route(
    h, version, catalogue_id, metric
):
    # Store both the existing draft rota and the undated counting rule directly in DB before ANY app read.
    existing_id = _store_draft_workspace_directly(h)
    line_id = str(uuid.uuid4())
    stored_definition = _counting_definition(version, catalogue_id, line_id, 'min', 2, metric=metric, dated=False)
    policy_id = _store_rule_before_read(h, stored_definition)

    # 1. Rules page data works in both catalogue versions without damage notices.
    for page_version in (1, 2):
        reply = h.client('coordinator').get(f'/api/rules/catalogue?version={page_version}')
        assert reply.status_code == 200, reply.text
        body = reply.json()
        assert [n for n in body['rule_notices'] if n['rule_id'] == policy_id] == []

    # 2. Creating a new rota works cleanly beside it.
    created = h.command('coordinator', 'workspace.create', {
        'name': 'New rota beside undated counting rule',
        'starts_on': '2026-10-04',
        'ends_on': '2026-10-11',
    })
    assert created['workspace']['status'] == 'draft'

    # 3. Opening an existing rota works cleanly beside it.
    opened = h.client('coordinator').get(f'/api/workspaces/{existing_id}')
    assert opened.status_code == 200, opened.text
    workspace = opened.json()['workspace']

    # 4. Checking an existing rota returns 200 and applies the mandatory counting rule.
    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check existing rota'},
                        workspace['id'], workspace['revision'])
    validation = checked['workspace']['validation']
    own_findings = [f for f in validation['findings'] if f.get('rule_id') == policy_id]
    assert own_findings and all(f['severity'] == 'error' for f in own_findings)

    # 5. Submitting the existing rota is stopped by the rule's own mandatory finding (NOT 422 SCHEMA_INVALID).
    submitted = h.command('coordinator', 'workspace.submit', {'reason': 'Submit with unmet quota'},
                          checked['workspace']['id'], checked['workspace']['revision'], status=422)
    assert submitted['error']['code'] == 'VALIDATION_FAILED'
    assert any(f.get('rule_id') == policy_id for f in submitted['error']['details']['findings'])

    # 6. Nothing stored in the database was mutated by reading.
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Policy, policy_id)
        assert row.ends_on is None
        assert row.definition == stored_definition
        assert 'starts_on' not in row.definition['rule']['lines'][0]
        assert 'ends_on' not in row.definition['rule']['lines'][0]


@pytest.mark.parametrize('version,catalogue_id,metric', [
    (1, 'other_counts_per_period', 'session_units'),
    (2, 'workload_limit', 'duties'),
])
@pytest.mark.parametrize('bound,value', [
    ('min', 2),
    ('max', 1),
    ('target', 100),
])
def test_undated_counting_rule_gives_exact_same_findings_as_dated_twin_for_one_year_only(
    h, version, catalogue_id, metric, bound, value
):
    line_id = str(uuid.uuid4())
    undated_def = _counting_definition(version, catalogue_id, line_id, bound, value, metric=metric, dated=False)
    twin_def = _counting_definition(version, catalogue_id, line_id, bound, value, metric=metric, dated=True)

    # Store the undated row directly in DB BEFORE anything reads it or creates a rota.
    undated_id = _store_rule_before_read(h, undated_def)

    # Create an inside-year rota (2026-10-04..2026-10-11) with 2 shifts for person[0] (triggers max=1; person[1] has 0 -> triggers min=2 & target=100)
    # and an after-year rota (2027-10-05..2027-10-12) strictly after RULE_END (2027-10-01).
    person = h.seed['people'][0]
    inside_w = h.workspace(start='2026-10-04', end='2026-10-11')
    inside_w = h.shift(inside_w, people=[person], start='2026-10-05T08:00:00+02:00',
                       end='2026-10-05T12:00:00+02:00', seed_restricted=True)['workspace']
    inside_w = h.shift(inside_w, people=[person], start='2026-10-06T08:00:00+02:00',
                       end='2026-10-06T12:00:00+02:00', seed_restricted=True)['workspace']
    after_w = h.workspace(start='2027-10-05', end='2027-10-12')
    after_w = h.shift(after_w, people=[person], start='2027-10-06T08:00:00+02:00',
                      end='2027-10-06T12:00:00+02:00', seed_restricted=True)['workspace']
    after_w = h.shift(after_w, people=[person], start='2027-10-07T08:00:00+02:00',
                      end='2027-10-07T12:00:00+02:00', seed_restricted=True)['workspace']

    undated_inside_snap = h.snapshot(inside_w)
    undated_inside_orig = deepcopy(undated_inside_snap)
    undated_inside_eval = evaluate(undated_inside_snap)
    assert undated_inside_snap == undated_inside_orig  # caller snapshot never mutated

    undated_after_eval = evaluate(h.snapshot(after_w))

    # Replace in DB with its dated twin (same policy ID, revision and line ID, dates written on the line).
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, undated_id)
        assert row.definition == undated_def  # DB row untouched by reading
        row.definition = deepcopy(twin_def)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    rule_lines._expanded.cache_clear()
    rule_lines._sources.cache_clear()
    inside_w = h.refresh_draft_baseline(inside_w)
    after_w = h.refresh_draft_baseline(after_w)

    twin_inside_eval = evaluate(h.snapshot(inside_w))
    twin_after_eval = evaluate(h.snapshot(after_w))

    own_undated = [f for f in undated_inside_eval['findings'] if f.get('rule_id') == undated_id]
    own_twin = [f for f in twin_inside_eval['findings'] if f.get('rule_id') == undated_id]
    assert own_undated, f'Expected findings for v{version} {catalogue_id} {bound}={value}'
    assert own_undated == own_twin

    undated_rows = [r for r in undated_inside_eval['quota_report']['rows'] if r.get('policy_id') == undated_id]
    twin_rows = [r for r in twin_inside_eval['quota_report']['rows'] if r.get('policy_id') == undated_id]
    assert undated_rows and undated_rows == twin_rows
    assert all(r['starts_on'] == RULE_START.isoformat() and r['ends_on'] == RULE_END.isoformat() for r in undated_rows)

    # Strictly one year from rule start — NEVER "always": after 2027-10-01 both produce zero findings.
    assert [f for f in undated_after_eval['findings'] if f.get('rule_id') == undated_id] == []
    assert [f for f in twin_after_eval['findings'] if f.get('rule_id') == undated_id] == []
    assert [r for r in (undated_after_eval.get('quota_report') or {}).get('rows', []) if r.get('policy_id') == undated_id] == []
    assert [r for r in (twin_after_eval.get('quota_report') or {}).get('rows', []) if r.get('policy_id') == undated_id] == []
