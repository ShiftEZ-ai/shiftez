"""A shared date change is evaluated against one current revision across linked drafts."""
import json
import re
from contextlib import contextmanager
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import DateSetRecord
from .governance_support import identity
from .test_catalogue_preview import apply, preview, state
from .test_date_set_calendars import opening
from .test_date_sets_api import date_set, entry, value
from .test_requests_unified import leave
from .unit_seed import fast_publish, fast_shift, fast_workspace


@contextmanager
def read_only_preview(h, *, no_rotas=False):
    writes, scans = [], set()

    def observe(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
            writes.append(statement.split()[0])
        if no_rotas:
            # The selector probe reads draft input entries and captured rule branches.
            # It must never load rota rows, fingerprint drafts, or count duties.
            scans.update(re.findall(
                r'\b(?:shifts|publications|publication_change_lists|workspaces\.(?:name|content_revision|validation)'
                r'|workspace_baselines\.payload_hash)\b', statement))

    event.listen(h.app.state.engine, 'before_cursor_execute', observe)
    try:
        yield
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', observe)
    assert not writes
    assert not scans


def create_dates():
    return {'kind': 'catalogue.create', 'payload': {
        'catalogue': 'date_sets', 'reason': 'First holiday calendar',
        'value': {'name': 'Holidays', 'entries': [
            {'name': 'Day off', 'repeat': 'yearly_gregorian', 'first_day': '2026-10-04', 'last_day': '2026-10-04'}]}}}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_first_set_preview_without_dependencies_skips_duty_and_publication_reads(h):
    fast_shift(h, fast_workspace(h))
    cmd = create_dates()
    assert not h.get('admin', '/api/date-sets')['date_sets']
    original = state(h)
    with read_only_preview(h, no_rotas=True):
        result = preview(h, cmd)
    assert state(h) == original and not h.get('admin', '/api/date-sets')['date_sets']
    assert result['preview'] and not result['committed'] and not result['partial']
    assert result['before'] is None and result['impacts'] == []
    assert result['workspace_count'] == result['session_count'] == 0
    proposed = DateSetRecord.model_validate(result['proposed'])
    assert proposed.department_id == h.seed['department_id'] and proposed.revision == 1
    assert proposed.active and proposed.entries[0].name == 'Day off'
    saved = apply(h, cmd, result['source_fingerprint'])['record']
    assert saved['department_id'] == proposed.department_id and saved['name'] == proposed.name
    assert saved['entries'][0]['first_day'] == proposed.entries[0].first_day
    listed, = h.get('admin', '/api/date-sets')['date_sets']
    assert DateSetRecord.model_validate(listed) == DateSetRecord.model_validate(saved)


def test_first_set_preview_rejects_unauthorized_invalid_and_stale_commands(h):
    cmd = create_dates()
    identity(h, 'another-admin', ['admin'])
    for role in ('admin', 'coordinator', 'another-admin'):
        h.client(role)
    original = state(h)
    with read_only_preview(h, no_rotas=True):
        assert preview(h, cmd, 'coordinator', 403)['error']['code'] == 'FORBIDDEN'
        invalid = create_dates()
        invalid['payload']['value']['entries'][0]['first_day'] = '2026-02-31'
        assert 'source_fingerprint' not in preview(h, invalid, status=422)
        invalid = create_dates()
        invalid['payload']['value']['department_id'] = str(uuid4())
        assert 'source_fingerprint' not in preview(h, invalid, status=422)
        token = preview(h, cmd)['source_fingerprint']
    changed = create_dates()
    changed['payload']['reason'] = 'Different reason'
    assert apply(h, changed, token, 409)['error']['code'] == 'STALE_PREVIEW'
    response = h.client('another-admin').post('/api/commands', headers={'idempotency-key': str(uuid4())},
        json={**cmd, 'expected_fingerprint': token})
    assert response.status_code == 409 and response.json()['error']['code'] == 'STALE_PREVIEW'
    assert state(h) == original and not h.get('admin', '/api/date-sets')['date_sets']
    other = date_set(h)
    assert apply(h, cmd, token, 409)['error']['code'] == 'STALE_PREVIEW'
    assert [row['id'] for row in h.get('admin', '/api/date-sets')['date_sets']] == [other['id']]


def move(row, day='2026-10-12', **changes):
    entries = [{**row['entries'][0], 'first_day': day, 'last_day': day}]
    return {'kind': 'catalogue.update', 'target_id': row['id'], 'expected_revision': row['revision'],
            'payload': {'catalogue': 'date_sets', 'reason': 'Move the shared period',
                        'value': value(row, **({'entries': entries} | changes))}}


def linked(h, earlier):
    return h.command('coordinator', 'workspace.create', {'name': 'Later period',
        'starts_on': '2026-10-11', 'ends_on': '2026-10-18', 'context_draft_id': earlier['id']},
        hydrate_validation=False)['workspace']


def copy_dates(row):
    return {'kind': 'date_set.copy_next_year', 'target_id': row['id'], 'expected_revision': row['revision'],
            'payload': {'year': 2025, 'reason': 'Plan next year'}}


@pytest.mark.parametrize('copy', [False, True])
@pytest.mark.parametrize(('op', 'changes'), [('empty', 'resolved'), ('not_empty', 'introduced')])
def test_new_set_changes_all_set_restrictions_and_binds_linked_drafts(h, op, changes, copy):
    source = date_set(h, entries=[entry(first_day='2025-10-04', last_day='2025-10-04')]) if copy else None
    duty = fast_shift(h, fast_workspace(h))
    h.policy({'kind': 'restriction'}, {'person_id': h.seed['people'][0], 'conditions': {
        'conditions': [{'field': 'date_set_ids', 'op': op}]}})
    later = linked(h, duty['workspace'])
    cmd = copy_dates(source) if copy else create_dates()
    original = h.get('admin', '/api/date-sets')
    with read_only_preview(h):
        result = preview(h, cmd)
    assert result['before'] is None and not result['partial']
    impact = next(i for i in result['impacts'] if i['workspace_id'] == duty['workspace']['id'])
    assert impact['introduced_count'] == (2 if changes == 'introduced' else 0)
    assert impact['resolved_count'] == (2 if changes == 'resolved' else 0)
    assert {(f['code'], f['shift_id']) for f in impact[changes]} == {
        ('RESTRICTION', duty['shift_id']), ('COVERAGE_GAP', duty['shift_id'])}
    assert result['source_fingerprint'] == preview(h, cmd)['source_fingerprint']
    fast_shift(h, later, '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00', people=[h.seed['people'][1]])
    assert apply(h, cmd, result['source_fingerprint'], 409)['error']['code'] == 'STALE_PREVIEW'
    assert h.get('admin', '/api/date-sets') == original
    reviewed = preview(h, cmd)
    saved = apply(h, cmd, reviewed['source_fingerprint'])['record']
    assert saved['id'] != reviewed['proposed']['id']
    assert saved['name'] == reviewed['proposed']['name']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_copy_checks_source_and_destination_and_creates_once_without_unrelated_draft_reads(h):
    source = date_set(h, entries=[entry(first_day='2025-10-04', last_day='2025-10-05'),
                                  entry(repeat='yearly_gregorian', first_day='2025-12-01', last_day='2025-12-01')])
    h.policy({'kind': 'restriction'}, {'conditions': {'conditions': [
        {'field': 'date_set_ids', 'values': [source['id']]}]}})
    fast_shift(h, fast_workspace(h))
    cmd = copy_dates(source)
    h.client('coordinator')
    original = state(h)
    with read_only_preview(h, no_rotas=True):
        assert preview(h, cmd, 'coordinator', 403)['error']['code'] == 'FORBIDDEN'
        assert preview(h, {**cmd, 'target_id': str(uuid4())}, status=404)['error']['code'] == 'NOT_FOUND'
        result = preview(h, cmd)
    assert state(h) == original
    assert result['copy_source'] == {'id': source['id'], 'revision': source['revision'], 'year': 2025}
    assert result['before'] is None and result['inventory_only'] and result['impacts'] == []
    proposed = DateSetRecord.model_validate(result['proposed'])
    assert proposed.id != source['id'] and proposed.revision == 1 and proposed.name == 'Public holidays 2026'
    assert [(e.first_day, e.last_day) for e in proposed.entries] == [('2026-10-04', '2026-10-05')]
    token = result['source_fingerprint']
    for change in ({'name': 'Different destination'}, {'year': 2024}):
        altered = {**cmd, 'payload': {**cmd['payload'], **change}}
        assert apply(h, altered, token, 409)['error']['code'] == 'STALE_PREVIEW'
    source = h.configure('date_sets', value(source, name='Renamed'), source['id'], source['revision'])['record']
    assert apply(h, cmd, token, 409)['error']['code'] == 'STALE_PREVIEW'
    assert preview(h, cmd, status=409)['error']['code'] == 'STALE_REVISION'
    cmd = copy_dates(source)
    token = preview(h, cmd)['source_fingerprint']
    key = str(uuid4())
    copied = apply(h, cmd, token, key=key)['record']
    assert apply(h, cmd, token, key=key)['record'] == copied
    assert apply(h, cmd, token, 409)['error']['code'] == 'STALE_PREVIEW'
    assert copied['name'] == 'Renamed 2026' and copied['entries'][0]['first_day'] == '2026-10-04'
    listed = h.get('admin', '/api/date-sets')['date_sets']
    assert [DateSetRecord.model_validate(row) for row in listed] == [
        DateSetRecord.model_validate(row) for row in (source, copied)]


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_first_set_checks_predicate_retained_only_in_draft_baseline(h):
    policy = h.policy({'kind': 'restriction'}, {'person_id': h.seed['people'][0], 'conditions': {
        'conditions': [{'field': 'date_set_ids', 'op': 'not_empty'}]}})
    duty = fast_shift(h, fast_workspace(h))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy['id'])
        row.definition = {**row.definition, 'scope': {'person_id': h.seed['people'][1]}}
        row.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    h.client('admin')
    with read_only_preview(h):
        result = preview(h, create_dates())
    impact, = result['impacts']
    assert {(f['code'], f['shift_id']) for f in impact['introduced']} == {
        ('RESTRICTION', duty['shift_id']), ('COVERAGE_GAP', duty['shift_id'])}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_combined_move_checks_both_ranges_and_only_the_selected_service_without_writes(h):
    row = date_set(h)
    opening(h, row)
    condition = {'field': 'date_set_ids', 'values': [row['id']]}
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'},
             {'person_id': h.seed['people'][0], 'conditions': {'conditions': [condition]}})
    hours = h.policy({'kind': 'max_hours', 'hours': 3, 'window': 'day'},
                     {'person_id': h.seed['people'][0], 'conditions': {'conditions': [condition]}})
    old = fast_shift(h, fast_workspace(h))
    new = fast_shift(h, linked(h, old['workspace']), '2026-10-12T08:00:00+02:00', '2026-10-12T14:00:00+02:00')
    other = fast_shift(h, new['workspace'], '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00',
                       service=1, people=[h.seed['people'][1]])
    request = leave(h, day='2026-10-12')
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Cover arranged'},
              request['id'], request['revision'])
    with transaction(h.app.state.engine, write=True) as db:
        credential = db.scalar(select(m.Eligibility).where(m.Eligibility.person_id == h.seed['people'][0],
            m.Eligibility.service_id == h.seed['services'][0]))
        credential.ends_on = date(2026, 10, 11)
    drafts = [old['workspace'], other['workspace']]
    before = [h.detail(w) for w in drafts]
    original = state(h)
    with read_only_preview(h):
        result = preview(h, move(row))
    assert not result['committed'] and not result['partial']
    assert 'Family matter' not in json.dumps(result)
    assert state(h) == original and [h.detail(w) for w in drafts] == before
    by_id = {item['workspace_id']: item for item in result['impacts']}
    early, late = [by_id[w['id']] for w in drafts]
    assert {'MAX_DUTIES', 'CALENDAR_CLOSED'} <= {f['code'] for f in early['resolved']}
    assert {'MAX_DUTIES', 'CALENDAR_CLOSED'} <= {f['code'] for f in late['introduced']}
    assert [f['detail']['actual'] for f in early['resolved'] if f.get('rule_id') == hours['id']] == [4]
    assert [f['detail']['actual'] for f in late['introduced'] if f.get('rule_id') == hours['id']] == [6]
    assert [f['shift_id'] for f in late['introduced'] if f['code'] == 'CALENDAR_CLOSED'] == [new['shift_id']]
    assert {f['code'] for f in late['proposed_validation']['findings'] if f['shift_id'] == new['shift_id']} >= {
        'NOT_ELIGIBLE', 'UNAVAILABLE'}
    assert {item['shift_id'] for item in late['proposed_validation']['coverage']} == {new['shift_id'], other['shift_id']}
    assert apply(h, move(row), result['source_fingerprint'])['record'] == result['proposed']
    assert [h.detail(w)['workspace']['baseline'] for w in drafts] == [d['workspace']['baseline'] for d in before]


def test_overlap_counts_once_and_cancellation_rechecks_the_linked_total_from_one_revision(h):
    row = date_set(h, entries=[entry(last_day='2026-10-04')])
    rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
                     'starts_on': '2026-10-04', 'ends_on': '2026-10-18'},
                    {'person_id': h.seed['people'][0], 'conditions': {'conditions': [
                        {'field': 'date_set_ids', 'values': [row['id']]}]}})
    earlier = fast_shift(h, fast_workspace(h))['workspace']
    # The two drafts have different captured dates. The comparison must use
    # the shared revision on both sides, never splice their captured versions.
    row = h.configure('date_sets', value(row, entries=[entry(last_day='2026-10-12')]),
                      row['id'], row['revision'])['record']
    later = fast_shift(h, linked(h, earlier), '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00')['workspace']
    overlapping = move(row, entries=[*row['entries'], entry(first_day='2026-10-12', last_day='2026-10-12')])

    def totals(command):
        result = preview(h, command)
        impact = next(i for i in result['impacts'] if i['workspace_id'] == later['id'])
        def actual(report):
            assert report['complete']
            return [r['actual'] for r in report['rows'] if r['policy_id'] == rule['id']]
        return actual(impact['before_quota_report']), actual(impact['proposed_validation']['quota_report'])

    assert totals(overlapping) == ([2], [2])
    assert totals(move(row)) == ([2], [1])
    # With no matching dates the scoped quota no longer applies.
    assert totals(move(row, entries=[])) == ([2], [])
    assert totals(move(row, entries=row['entries'], name='A new display name')) == ([2], [2])


def test_actor_target_and_linked_context_are_bound_and_inaccessible_drafts_fail_closed(h):
    row = date_set(h)
    identity(h, 'another-admin', ['admin'])
    earlier = fast_workspace(h, 'Past context', '2026-09-20', '2026-09-27')
    later = linked(h, earlier)
    private = h.command('coordinator', 'workspace.create', {'name': 'Confidential draft',
        'starts_on': earlier['starts_on'], 'ends_on': earlier['ends_on'],
        'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Another department')
        db.add(other)
        db.flush()
        foreign = m.DateSet(department_id=other.id, name='Confidential dates', entries=[])
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
    cmd = move(row)
    for target in (row['id'], foreign_id):
        denied = preview(h, {**cmd, 'target_id': target}, 'coordinator', 403)
        assert denied['error']['code'] == 'FORBIDDEN' and 'Confidential' not in str(denied)
    for edit in (cmd, copy_dates(row)):
        for target in (foreign_id, str(uuid4())):
            hidden = preview(h, {**edit, 'target_id': target}, status=404)
            assert hidden['error']['code'] == 'NOT_FOUND' and 'Confidential' not in str(hidden)
    result = preview(h, cmd)
    assert result['workspace_count'] == 1 and result['impacts'][0]['workspace_id'] == later['id']
    assert private['id'] not in str(result) and 'Confidential' not in str(result)
    token = result['source_fingerprint']
    denied = h.client('another-admin').post('/api/commands', headers={'idempotency-key': str(uuid4())},
        json={**cmd, 'expected_fingerprint': token})
    assert denied.status_code == 409 and denied.json()['error']['code'] == 'STALE_PREVIEW'
    fast_shift(h, earlier, '2026-09-21T08:00:00+02:00', '2026-09-21T12:00:00+02:00')
    assert apply(h, cmd, token, 409)['error']['code'] == 'STALE_PREVIEW'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, later['id']).context_draft_id = private['id']
    failed = preview(h, cmd, status=409)
    assert failed['error']['code'] == 'PREVIEW_INPUTS_INCOMPLETE'
    assert private['id'] not in str(failed) and 'Confidential' not in str(failed)


def test_superseded_date_set_and_new_absence_invalidate_the_review_without_rewriting_history(h):
    row = date_set(h)
    issued = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])
    fast_workspace(h, 'Upcoming draft', '2026-10-11', '2026-10-18')

    def publication():
        with transaction(h.app.state.engine) as db:
            return db.get(m.Publication, issued['publication_id']).snapshot

    original = publication()
    cmd = move(row)
    token = preview(h, cmd)['source_fingerprint']
    request = leave(h, day='2026-10-12')
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Cover arranged'},
              request['id'], request['revision'])
    assert apply(h, cmd, token, 409)['error']['code'] == 'STALE_PREVIEW'
    token = preview(h, cmd)['source_fingerprint']
    assert apply(h, move(row, '2026-10-13'), token, 409)['error']['code'] == 'STALE_PREVIEW'
    h.configure('date_sets', value(row, name='Renamed period'), row['id'], row['revision'])
    assert apply(h, cmd, token, 409)['error']['code'] == 'STALE_PREVIEW'
    assert preview(h, cmd, status=409)['error']['code'] == 'STALE_REVISION'
    assert publication() == original
    assert original['date_sets'][row['id']] == row


def test_renaming_an_entry_still_referenced_by_name_is_refused(h):
    row = date_set(h)
    h.policy({'kind': 'restriction'}, {'conditions': {'conditions': [
        {'field': 'date_set_ids', 'values': [row['id']], 'entry_names': ['Public holiday']}]}})
    cmd = move(row, entries=[{**row['entries'][0], 'name': 'New name'}])
    before = state(h)
    assert preview(h, cmd, status=409)['error']['code'] == 'DATE_SET_IN_USE'
    assert state(h) == before


def test_adjustment_and_import_use_the_same_authority_and_stable_entry_ids(h):
    row = date_set(h, entries=[entry(repeat='yearly_gregorian')])
    opening(h, row)
    duty = fast_shift(h, fast_workspace(h), '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')
    for kind, payload in [
        ('date_set.adjust', {'entry_id': row['entries'][0]['id'], 'year': 2026, 'override': {
            'year': 2026, 'first_day': '2026-10-06', 'last_day': '2026-10-06'}}),
        ('date_set.import', {'format': 'csv', 'content': 'name,first_day,last_day\nExtra,2026-10-04,2026-10-04\n'}),
        ('date_set.entry.create', {'entry': {'name': 'Another', 'first_day': '2026-10-07', 'last_day': '2026-10-07'}}),
    ]:
        cmd = {'kind': kind, 'target_id': row['id'], 'expected_revision': row['revision'],
               'payload': {**payload, 'reason': 'Update shared dates'}}
        original = state(h)
        with read_only_preview(h):
            result = preview(h, cmd)
        assert result['before'] == row and state(h) == original
        if kind == 'date_set.adjust':
            assert [(f['code'], f['shift_id']) for f in result['impacts'][0]['introduced']] == [
                ('CALENDAR_CLOSED', duty['shift_id'])]
        row = apply(h, cmd, result['source_fingerprint'])['record']
        assert row == result['proposed']


def test_failed_import_and_file_changed_after_preview_do_not_append_entries(h):
    row = date_set(h)
    cmd = {'kind': 'date_set.import', 'target_id': row['id'], 'expected_revision': row['revision'],
           'payload': {'reason': 'Review imported dates', 'format': 'csv',
                       'content': 'name,first_day,last_day\nExtra,2026-10-04,2026-10-04\n'}}
    h.client('coordinator')
    original = state(h)
    with read_only_preview(h):
        assert preview(h, cmd, 'coordinator', 403)['error']['code'] == 'FORBIDDEN'
        invalid = {**cmd, 'payload': {**cmd['payload'], 'content': 'wrong header\n'}}
        assert preview(h, invalid, status=422)['error']['code'] == 'DATE_SET_IMPORT'
        token = preview(h, cmd)['source_fingerprint']
    changed = {**cmd, 'payload': {**cmd['payload'], 'content': cmd['payload']['content'].replace('Extra', 'Later')}}
    assert apply(h, changed, token, 409)['error']['code'] == 'STALE_PREVIEW'
    assert state(h) == original
    assert h.get('admin', '/api/date-sets')['date_sets'][0]['entries'] == row['entries']


def test_baseline_superseded_without_a_workspace_edit_invalidates_the_review(h):
    from apps.api.workspace_baselines import capture_draft_baseline

    row = date_set(h)
    duty = fast_shift(h, fast_workspace(h))
    draft = duty['workspace']
    distant = fast_workspace(h, 'Another period', '2027-06-01', '2027-06-08')
    cmd = move(row)
    result = preview(h, cmd)
    assert [impact['workspace_id'] for impact in result['impacts']] == [draft['id']]
    assert distant['id'] not in str(result)
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft['id'])
        capture_draft_baseline(db, workspace, h.seed['identities']['coordinator'])
        assert workspace.revision == draft['revision']
    assert apply(h, cmd, result['source_fingerprint'], 409)['error']['code'] == 'STALE_PREVIEW'


def test_incomplete_scope_never_returns_an_apply_token(h, monkeypatch):
    from apps.api.services import catalogue_preview

    row = date_set(h)
    fast_workspace(h)
    monkeypatch.setattr(catalogue_preview, 'limits', lambda db: (0, 0))
    failed = preview(h, move(row), status=409)
    assert failed['error']['code'] == 'PREVIEW_INPUTS_INCOMPLETE' and 'source_fingerprint' not in failed


@pytest.mark.parametrize(('repeat', 'year'), [('yearly_gregorian', 2026), ('yearly_hijri', 1447)])
def test_preview_move_cancel_restore_native_year(h, repeat, year):
    item = entry(repeat=repeat, first_day=f'{year}-10-01', last_day=f'{year}-10-04')
    row = date_set(h, entries=[item])
    path = f"/api/date-sets/resolved?start=2025-01-01&end=2027-12-31&set_id={row['id']}"
    original = h.get('staff', path)
    assert [o['year'] for o in original] == [year - 1, year, year + 1]
    neighbors = [o for o in original if o['year'] != year]
    move = {'year': year, 'first_day': '2027-01-02', 'last_day': '2027-01-05'}
    for override in (move, {'year': year, 'cancelled': True}, None):
        cmd = {'kind': 'date_set.adjust', 'target_id': row['id'], 'expected_revision': row['revision'],
               'payload': {'entry_id': item['id'], 'year': year, 'override': override, 'reason': 'Holiday review'}}
        with read_only_preview(h):
            result = preview(h, cmd)
        assert result['before'] == row and not result['partial']
        assert result['proposed']['entries'][0]['overrides'] == ([override] if override else [])
        token = result['source_fingerprint']
        changed = {**cmd, 'payload': {**cmd['payload'], 'override': None if override else move}}
        assert apply(h, changed, token, 409)['error']['code'] == 'STALE_PREVIEW'
        row = apply(h, cmd, token)['record']
        assert row == result['proposed'] and row['revision'] == cmd['expected_revision'] + 1
        current = h.get('staff', path)
        assert [o for o in current if o['year'] != year] == neighbors
        if override == move:
            assert current[1]['year'] == year and current[1]['first_day'] == move['first_day']
        else:
            assert current == (neighbors if override else original)
