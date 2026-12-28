"""A bulk edit of a rota's duties is written and checked once, and leaves what one check per duty left (#4900).

Every comparison runs one command on two databases with the same records and ids: the first keeps one save and check per
duty (`_session_edits` answers no), the second batches them."""
from collections import Counter
from contextlib import contextmanager
from datetime import date, timedelta
from itertools import count
import json
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event, func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import json_value
from apps.api.services import bulk, planning, published_changes
from packages.contracts import schemas as s
from packages.domain.rota_summary import rota_summary
from .test_bulk_tag_apply_fast_path import IDENT, comparable, twins  # noqa: F401 (fixture)

REASON = 'Synthetic batch of duty edits'
RECORDS = (m.Organisation, m.Workspace, m.Shift, m.ShiftService, m.Assignment, m.ChangeSet, m.AuditEvent, m.Outbox,
           m.DefinitionHistory, m.Job, m.Publication, m.PublicationChangeList)
INTERVAL = ('T08:00:00+01:00', 'T12:00:00+01:00')


def duty(h, workspace, day, people=(), *, typ=None, times=INTERVAL, location=0):
    start, end = (f'{date(2026, 10, 4) + timedelta(days=day)}{clock}' for clock in times)
    return {'workspace_id': workspace['id'], 'assignment_type_id': typ or h.seed['type'],
            'location_id': h.seed['locations'][location], 'service_ids': [h.seed['services'][0]],
            'start': start, 'end': end, 'attributes': {},
            'participants': [{'person_id': person, 'start': start, 'end': end} for person in people]}


def open_type(h):
    return h.configure('assignment_types', {'name': 'May stay empty', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 0}]}})['record']['id']


def supervised_type(h):
    return h.configure('assignment_types', {'name': 'Supervised clinic', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 0}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']


def issued(h, duties, *, days=28, reasons=(), change_list=False):
    """An amendment of a published rota of these duties (`duties(workspace)`), in their order."""
    ends = str(date(2026, 10, 4) + timedelta(days=days))
    w = h.workspace(end=ends)
    h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [
        {'item_kind': 'shift.create', 'target_id': w['id'], 'expected_revision': w['revision'], 'payload': payload}
        for payload in duties(w)]})
    with transaction(h.app.state.engine, write=True) as db:
        rows = db.scalars(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(
            m.Shift.workspace_id == w['id']).order_by(m.Shift.start, m.Shift.id, m.Assignment.person_id)).all()
        for index in reasons:
            rows[index].override_reason = f'Agreed by phone, synthetic {index}'
    publication = h.publish(h.detail(w)['workspace'])['publication_id']
    draft = h.workspace(name='Synthetic amendment', end=ends, base=publication)
    shifts = h.detail(draft)['shifts']
    if change_list:
        last = next(row for row in reversed(shifts) if row['participants'])
        h.command('coordinator', 'publication.change', {'kind': 'absence', 'shift_id': last['lineage_id'],
            'assignment_id': issued_assignment(h, last['lineage_id']), 'reason': 'Start a change list'}, target=publication)
    return h.detail(draft)['workspace'], shifts


def issued_assignment(h, shift_id):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(m.Assignment.id).where(m.Assignment.shift_id == shift_id))


def edit(workspace, row, *, people=None, revision=None, **changes):
    """The whole duty as the planner sends it: a target rota with the canonical payload."""
    payload = {**{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
               **changes}
    booked = [{key: p[key] for key in s.ParticipantInput.model_fields if key in p} for p in row['participants']] if people is None \
        else [p if isinstance(p, dict) else {'person_id': p} for p in people]
    payload['participants'] = [{**p, 'start': payload['start'], 'end': payload['end']} for p in booked]
    return {'item_kind': 'shift.update', 'target_id': workspace['id'],
            'expected_revision': workspace['revision'] if revision is None else revision,
            'payload': {'workspace_id': workspace['id'], 'shift_id': row['id'], **payload}}


def sent(workspace, items, **extra):
    return {'items': items, 'reason': REASON, **extra}


def selected(h, rows, **extra):
    return {'item_kind': 'shift.update', 'selection': {'collection': 'sessions', 'include_ids': [row['id'] for row in rows]},
            'changes': [{'field': 'location_id', 'how': 'set', 'value': h.seed['locations'][1]}], 'reason': REASON, **extra}


def stored(h):
    with transaction(h.app.state.engine) as db:
        return {cls.__tablename__: [json_value(dict(row)) for row in db.execute(select(cls.__table__)).mappings()]
                for cls in RECORDS}


def sessions(h, workspace):
    return sorted(h.detail(workspace)['shifts'], key=lambda row: row['id'])


@pytest.fixture
def pair(twins, monkeypatch):  # noqa: F811
    """`pair(build)`: the same scene on both databases; `build(h)` answers (workspace, payload)."""
    def prepare(build):
        scenes = []
        for h in twins:
            with monkeypatch.context() as patched:
                ids = count(1)
                patched.setattr(uuid, 'uuid4', lambda: uuid.UUID(int=next(ids)))
                for role in ('admin', 'coordinator', 'approver'):
                    h.client(role)
                workspace, payload = build(h)
            scenes.append(SimpleNamespace(h=h, workspace=workspace, payload=payload, before=stored(h)))
        idents = [set(IDENT.findall(json.dumps([scene.before, scene.h.seed], default=str))) for scene in scenes]
        for scene in scenes:
            scene.known = idents[0] & idents[1]
        assert comparable(scenes[0].payload, scenes[0].known) == comparable(scenes[1].payload, scenes[0].known)
        return scenes
    return prepare


@contextmanager
def route(monkeypatch, *, batched):
    """The checks one command ran, with the batch on or off."""
    calls, original = [], planning.revalidate

    def revalidate(db, workspace, *args, **options):
        calls.append(workspace.id)
        return original(db, workspace, *args, **options)
    with monkeypatch.context() as patched:
        patched.setattr(planning, 'revalidate', revalidate)
        if not batched:
            patched.setattr(bulk, '_session_edits', lambda value, items: False)
        yield calls


def post(h, path, body):
    response = h.client('coordinator').post(path, headers={'idempotency-key': m.uid()}, json={'kind': 'bulk.apply', **body})
    return response.status_code, response.json()


def rows_of(reply):
    """Each duty's own answer. A child reply is the state after the batch, once; before, it was one state per duty."""
    result = []
    for row in reply['items']:
        children = []
        for child in row.get('results', ()):
            own = next(shift for shift in child['shifts'] if shift['id'] == child['shift_id'])
            children.append({'shift_id': child['shift_id'], 'command': child['authorization_command'],
                             'workspace': child['workspace']['id'],
                             'shift': {key: value for key, value in own.items() if key != 'double_booking_conflicts'}})
        # A row aimed at the rota itself showed that rota's stored check before and after each duty.
        shown = {key: {field: value for field, value in (row.get(key) or {}).items() if field != 'validation'}
                 for key in ('before', 'after', 'record')}
        result.append({**{key: row.get(key) for key in ('index', 'target_id', 'result', 'issues', 'undoable',
                                                       'reversible_count', 'irreversible_count')}, **shown, 'results': children})
    return result


def answer(status, reply, known):
    if status != 200:
        return {'status': status, 'error': reply['error']}

    def ordered(rows):
        """One order on both databases: by what a row says, never by an id or instant that only one run has."""
        return sorted(rows, key=lambda row: json.dumps(comparable(row, known), sort_keys=True))
    delta = reply.get('delta')
    if delta:
        # Two scopes of one patch: listed per duty before, in rota order now.
        delta = {key: ordered(value) if isinstance(value, list) else
                 {name: ordered(part) if isinstance(part, list) else part for name, part in value.items()}
                 if isinstance(value, dict) else value for key, value in delta.items()}
    return {'status': status, 'rows': rows_of(reply), 'delta': delta,
            'warnings': ordered(reply['warnings']), 'impacts': reply['impacts'],
            **{key: reply.get(key) for key in ('counts', 'groups', 'undoable', 'undo_partial', 'reversible_count',
                                               'irreversible_count', 'undo', 'staged_count', 'workspace', 'validation', 'health',
                                               'authorization_commands', 'message', 'inputs_moved')}}


def without_receipt(rows):
    """The Fix list's receipt of "what the last check changed" names the batch now, not its last duty."""
    rows = json.loads(json.dumps(rows))
    receipts = []
    for row in rows['workspaces']:
        if row['validation']:
            state = row['validation'].get('fix_list_state') or {}
            receipts.append((row['id'], state.pop('previous_ids', None)))
            delta = row['validation'].get('fix_list_delta') or {}
            row['validation']['fix_list_delta'] = {'summary': delta.get('summary')}
    return rows, dict(receipts)


def saved(scene):
    """Every stored row, findings, history, Undo copy and audit row included, with only made ids and instants replaced."""
    rows, receipts = without_receipt(stored(scene.h))
    return {table: sorted((comparable(row, scene.known) for row in part), key=lambda row: json.dumps(row, sort_keys=True))
            for table, part in rows.items()}, receipts


def both(scenes, monkeypatch, *, checks=1, change=None):
    """Preview then apply on both; the answers and every stored row must agree. Returns the two raw apply replies."""
    seen = []
    for scene, batched in zip(scenes, (False, True)):
        payload = scene.payload
        with route(monkeypatch, batched=batched) as ran:
            preview = post(scene.h, '/api/commands/preview', {'payload': payload})
            previewed = len(ran)
            fingerprint = preview[1].get('fingerprint')
            applied = post(scene.h, '/api/commands', {'payload': payload, 'expected_fingerprint': fingerprint})
        shown = {**answer(*preview, scene.known), 'validation': None, 'health': None}
        seen.append(SimpleNamespace(preview=comparable(shown, scene.known), applied=comparable(answer(*applied, scene.known), scene.known),
                                    saved=saved(scene), raw=applied, checks=(previewed, len(ran) - previewed)))
    old, new = seen
    for index, (mine, theirs) in enumerate(zip(new.preview.get('rows', ()), old.preview.get('rows', ()))):
        assert mine == theirs, f'preview of duty {index}'
    assert new.preview == old.preview
    # Sequential child replies carry each scoped delta. A one-rota batch carries the
    # authoritative whole-rota delta at the top level, and may group peer shifts in
    # child evidence. Compare shared per-duty output while retaining raw replies.
    def comparable_duty(row):
        row = json.loads(json.dumps(row))
        for result in row.get('results', ()):
            for participant in result.get('shift', {}).get('participants', ()):
                participant['id'] = '<generated participant>'
        return row

    for index, (mine, theirs) in enumerate(zip(new.applied.get('rows', ()), old.applied.get('rows', ()) )):
        assert comparable_duty(mine) == comparable_duty(theirs), f'duty {index}'
    compared_new = {key: value for key, value in new.applied.items() if key not in {'delta', 'workspace', 'validation', 'health'}}
    compared_old = {key: value for key, value in old.applied.items() if key not in {'delta', 'workspace', 'validation', 'health'}}
    compared_new['rows'] = [comparable_duty(row) for row in compared_new.get('rows', ())]
    compared_old['rows'] = [comparable_duty(row) for row in compared_old.get('rows', ())]
    assert compared_new == compared_old
    for table in old.saved[0]:
        assert new.saved[0][table] == old.saved[0][table], table
    if checks is not None:
        assert new.checks == (checks, checks) and min(old.checks) > checks
    return old, new


def mixed(change_list):
    """Seven duties, six edited: a move of place, a swap, a removal, an addition, a new time and a new double booking."""
    def build(h):
        typ, (a, b, c) = open_type(h), h.seed['people'][:3]
        with transaction(h.app.state.engine, write=True) as db:
            for location in h.seed['locations']:
                db.get(m.Location, location).capacity = 20
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        booked = [[a], [b], [c], [a], [b], [], [c]]
        workspace, rows = issued(h, lambda w: [duty(h, w, day, people, typ=typ) for day, people in enumerate(booked)] +
                                 [duty(h, w, 20, [b], typ=typ)], reasons=(0, 1, 2), change_list=change_list)
        later = duty(h, workspace, 3, typ=typ, times=('T13:00:00+01:00', 'T17:00:00+01:00'))
        clash = duty(h, workspace, 0, typ=typ, times=('T10:00:00+01:00', 'T14:00:00+01:00'))
        return workspace, sent(workspace, [
            edit(workspace, rows[0], location_id=h.seed['locations'][1]),
            edit(workspace, rows[1], people=[c], override_reason='Agreed on the ward'),
            edit(workspace, rows[2], people=[]),
            edit(workspace, rows[3], start=later['start'], end=later['end']),
            edit(workspace, rows[4], people=[b, a]),
            edit(workspace, rows[5], people=[a], start=clash['start'], end=clash['end'])])
    return build


@pytest.mark.parametrize('change_list', [False, True], ids=['amendment', 'beside a change list'])
def test_every_duty_is_answered_checked_recorded_and_undone_as_before(pair, monkeypatch, change_list):
    scenes = pair(mixed(change_list))
    original = [sessions(scene.h, scene.workspace) for scene in scenes]
    old, new = both(scenes, monkeypatch)
    assert old.raw[0] == new.raw[0] == 200 and new.raw[1]['counts']['changed'] == 6
    assert old.checks == (6, 12)
    changes = [[row for row in stored(scene.h)['change_sets'] if row['workspace_id'] == scene.workspace['id']] for scene in scenes]
    assert [len(part) for part in changes] == [1, 1]
    events = [row for row in stored(scenes[1].h)['audit_events'] if row['action'] == 'shift.update']
    assert len(events) == 6 and Counter(row['reason'] for row in events) == {REASON: 5, 'Agreed on the ward': 1}
    # The Fix list's receipt compares with the check before the batch, no longer with the one before its last duty.
    before = next(row for row in scenes[1].before['workspaces'] if row['id'] == scenes[1].workspace['id'])
    causes = rota_summary(before['validation'], accepted_issues=before['accepted_issues'], compact=True)['fix_list']['causes']
    assert new.saved[1][scenes[1].workspace['id']] == [cause['id'] for cause in causes]
    for kind in ('undo', 'redo'):
        for scene, seen in zip(scenes, (old, new)):
            command = seen.raw[1]['undo'] if kind == 'undo' else scene.redo
            seen.raw = post(scene.h, '/api/commands', command if 'payload' in command else {'payload': command})
            assert seen.raw[0] == 200, seen.raw
            scene.redo = seen.raw[1].get('undo')
        assert saved(scenes[0])[0] == saved(scenes[1])[0], kind
        if kind == 'undo':
            assert [sessions(scene.h, scene.workspace) for scene in scenes] == original
        if not scenes[0].redo or not scenes[1].redo:
            assert scenes[0].redo == scenes[1].redo
            break


@pytest.mark.parametrize('size', [1, 3])
def test_a_selection_from_the_register_keeps_its_rows_and_one_undo(pair, monkeypatch, size):
    def build(h):
        workspace, rows = issued(h, lambda w: [duty(h, w, day, [h.seed['people'][day % 3]]) for day in range(4)], reasons=(0, 2))
        return workspace, selected(h, rows[:size])
    # One duty was already checked once by its preview.
    old, new = both(pair(build), monkeypatch, checks=1 if size > 1 else None)
    assert new.checks == (1, 1)
    assert all(row['before'].keys() == row['after'].keys() == {'location_id'} for row in new.raw[1]['items'])
    assert len(new.raw[1]['undo']['payload']['items']) == 1


def test_two_rotas_in_one_batch_are_each_checked_once_and_undone_together(pair, monkeypatch):
    def build(h):
        a, b = h.seed['people'][:2]
        with transaction(h.app.state.engine, write=True) as db:
            # An offer, even retired, reads every draft's hours: these edits must move the inputs once, as before.
            db.add(m.Policy(department_id=h.seed['department_id'], kind='allocation_overtime', name='Synthetic offer',
                            owner='Test policy owner', source='Constructed fixture', starts_on=date(2020, 1, 1),
                            status='retired', active=False, definition={}, created_by=h.seed['identities']['admin']))
        workspace, rows = issued(h, lambda w: [duty(h, w, day, [a]) for day in range(3)], days=7)
        other = h.workspace(name='Synthetic second rota', start='2026-11-01', end='2026-11-08')
        for day in (28, 29):
            made = h.shift(other, start=f'{date(2026, 10, 4) + timedelta(days=day)}T09:00:00+00:00',
                           end=f'{date(2026, 10, 4) + timedelta(days=day)}T12:00:00+00:00', people=[a])
            other = made['workspace']
        far = h.detail(other)['shifts']
        # The rotas alternate, so neither's edits are held in one run.
        return workspace, sent(workspace, [edit(workspace, rows[0], people=[b]), edit(other, far[0], people=[b]),
                                           edit(workspace, rows[1], people=[]), edit(other, far[1], people=[b, a]),
                                           edit(workspace, rows[2], people=[b])])
    scenes = pair(build)
    _, new = both(scenes, monkeypatch, checks=2)
    assert new.raw[1]['delta'] is None and len(new.raw[1]['undo']['payload']['items']) == 2
    moved = [{row['id']: row['input_revision'] for row in rows['organisations']} for rows in (scenes[1].before, stored(scenes[1].h))]
    org = scenes[1].h.seed['organisation_id']
    assert moved[1][org] == moved[0][org] + 1


def test_mandatory_limits_reached_across_the_batch_block_alike(pair, monkeypatch):
    """No duty alone passes the weekly limit: the batch does, and rest is missing between two of its duties."""
    def build(h):
        typ, person = open_type(h), h.seed['people'][0]
        h.policy({'kind': 'max_hours', 'hours': 10, 'window': 'week'})
        h.policy({'kind': 'min_rest', 'hours': 11})
        workspace, rows = issued(h, lambda w: [duty(h, w, day, typ=typ) for day in range(4)] + [
            duty(h, w, 3, typ=typ, times=('T18:00:00+01:00', 'T22:00:00+01:00'))])
        return workspace, sent(workspace, [edit(workspace, row, people=[person]) for row in rows])
    _, new = both(pair(build), monkeypatch)
    check = next(row['validation'] for row in new.saved[0]['workspaces'] if row['name'] == 'Synthetic amendment')
    broken = {f['rule_id'] for f in check['findings'] if f['severity'] == 'error' and f.get('rule_id')}
    assert len(broken) == 2 and check['error_count'] >= 2 and not check['valid'], check['findings']


def test_automatic_supervisors_are_named_from_the_rota_the_earlier_duties_left(pair, monkeypatch):
    from .test_manual_attachment_pairing import pairing_setup, participants

    def build(h):
        flexible, constrained, first, second, _ = pairing_setup(h, 'required')
        typ = supervised_type(h)
        workspace, rows = issued(h, lambda w: [duty(h, w, day, typ=typ) for day in range(2)], days=7)
        people = [{key: value for key, value in person.items() if key not in {'start', 'end', 'supervisor_person_id'}}
                  for person in participants([flexible, constrained], [first, second])]
        return workspace, sent(workspace, [edit(workspace, row, people=people) for row in rows])
    _, new = both(pair(build), monkeypatch)
    named = [p['supervisor_person_id'] for row in new.saved[0]['assignments'] if (p := row)['participation'] == 'trainee']
    assert named and all(named)


def test_a_state_only_two_duties_of_the_batch_pass_through_is_not_reported(pair, monkeypatch):
    """The two differences of one check per batch: two people change places, and between the two duties one of them was
    booked twice. That passing overlap was a warning of the preview, and the start of the Fix list's day when the batch
    held the day's first check. What is stored about the rota itself is the same."""
    def build(h):
        a, b = h.seed['people'][:2]
        workspace, rows = issued(h, lambda w: [duty(h, w, 0, [a]), duty(h, w, 0, [b], location=1)], days=7)
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Workspace, workspace['id'])
            state = row.validation['fix_list_state']
            row.validation = {**row.validation, 'fix_list_state': {**state, 'since': {**state['since'], 'day': '2020-01-01'}}}
        return workspace, sent(workspace, [edit(workspace, row, people=[b if row['participants'][0]['person_id'] == a else a])
                                           for row in rows])
    seen = []
    for scene, batched in zip(pair(build), (False, True)):
        with route(monkeypatch, batched=batched):
            status, preview = post(scene.h, '/api/commands/preview', {'payload': scene.payload})
            applied = post(scene.h, '/api/commands', {'payload': scene.payload, 'expected_fingerprint': preview['fingerprint']})
        assert status == applied[0] == 200 and preview['counts']['ready'] == 2
        rows, _ = without_receipt(stored(scene.h))
        check = next(row['validation'] for row in rows['workspaces'] if row['id'] == scene.workspace['id'])
        since = check['fix_list_state'].pop('since')
        counted = check['fix_list_delta']['summary'].pop('since')
        assert (counted['cleared'], counted['new']) == (0 if batched else 1, 0)
        assert 'TIME_OVERLAP' not in {f['code'] for f in check['findings']}
        seen.append(({w['code'] for w in preview['warnings']}, len(since['ids']), comparable(rows, scene.known)))
    (old_warnings, old_ids, old_rows), (warnings, ids, new_rows) = seen
    assert old_warnings - warnings == {'TIME_OVERLAP'} and not warnings - old_warnings
    assert old_ids > ids
    for table in old_rows:
        ordered = [sorted(rows[table], key=lambda row: json.dumps(row, sort_keys=True)) for rows in (old_rows, new_rows)]
        assert ordered[0] == ordered[1], table


def pairs(findings):
    """The two duties and the person each overlap names: one finding is about both."""
    return sorted((f['person_id'], *sorted((f['shift_id'], f['detail']['overlap']['other_shift_id'])))
                  for f in findings if f['code'] == 'TIME_OVERLAP')


@pytest.mark.parametrize('order', [(0, 1), (1, 0)], ids=['earlier duty first', 'later duty first'])
def test_an_overlap_the_batch_leaves_is_previewed_and_stored_for_the_same_duties(pair, monkeypatch, order):
    """Two edited duties end together with one person on both. Neither edit alone books anyone twice, so only the state
    the batch leaves can say it: that overlap stays, unlike one the batch only passes through (the test above)."""
    def build(h):
        a, b, c = h.seed['people'][:3]
        typ = open_type(h)
        workspace, rows = issued(h, lambda w: [
            duty(h, w, 0, [b], typ=typ), duty(h, w, 0, [c], typ=typ, times=('T10:00:00+01:00', 'T12:00:00+01:00'), location=1),
            duty(h, w, 1, [a], typ=typ)], days=7)
        assert rows[0]['end'] == rows[1]['end'] and rows[0]['start'] < rows[1]['start']
        return workspace, sent(workspace, [edit(workspace, rows[index], people=[a]) for index in order])
    scenes, shown = pair(build), []
    for scene, batched in zip(scenes, (False, True)):
        with route(monkeypatch, batched=batched):
            status, preview = post(scene.h, '/api/commands/preview', {'payload': scene.payload})
        assert status == 200, preview
        # Each of the two duties says it in its own row, and the batch's warnings name the pair.
        assert [['TIME_OVERLAP' in {issue['code'] for issue in row['issues']}] for row in preview['items']] == [[True], [True]]
        shown.append(pairs(preview['warnings']))
    old, new = both(scenes, monkeypatch)
    assert old.raw[0] == new.raw[0] == 200
    assert old.raw[1].get('delta') is None
    assert new.raw[1].get('delta', {}).get('base_revision') == scenes[1].workspace['revision']
    assert {'workspace', 'validation', 'health'} <= new.raw[1].keys()
    edited = sorted(item['payload']['shift_id'] for item in scenes[1].payload['items'])
    assert shown[0] == shown[1] == [(scenes[1].h.seed['people'][0], *edited)]
    for scene in scenes:
        check = next(row['validation'] for row in stored(scene.h)['workspaces'] if row['id'] == scene.workspace['id'])
        assert pairs(check['findings']) == shown[1]
        assert sorted(row['id'] for row in sessions(scene.h, scene.workspace) if row.get('double_booking_conflicts')) == edited


@pytest.mark.parametrize('reasons, kept', [
    (('First reason', 'Second reason', 'Third reason'), 'First reason'),
    ((None, 'Second reason', 'Third reason'), 'Edit session')], ids=['each its own', 'the first gave none'])
def test_the_one_change_set_keeps_the_first_duty_s_reason(pair, monkeypatch, reasons, kept):
    def build(h):
        a, b = h.seed['people'][:2]
        workspace, rows = issued(h, lambda w: [duty(h, w, day, [a]) for day in range(3)], days=7)
        return workspace, sent(workspace, [edit(workspace, row, people=[b], **({'override_reason': reason} if reason else {}))
                                           for row, reason in zip(rows, reasons)])
    scenes = pair(build)
    both(scenes, monkeypatch)
    for scene in scenes:
        after = stored(scene.h)
        made = [row['reason'] for row in after['change_sets'] if row['workspace_id'] == scene.workspace['id']]
        assert made == [kept]
        # Every duty's own reason stays in its audit event.
        audited = Counter(row['reason'] for row in after['audit_events'] if row['action'] == 'shift.update')
        assert audited == Counter(reason or REASON for reason in reasons)


def everything(h):
    """Every row of every table, but for what any request leaves: the count that limits their rate and the sign-in's last use."""
    with transaction(h.app.state.engine) as db:
        return {table.name: sorted(json.dumps(json_value(dict(row)), sort_keys=True, default=str) for row in db.execute(
            select(table)).mappings()) for table in m.Base.metadata.tables.values()
                if table.name not in {'rate_limits', 'sessions', 'session_activity'}}


@pytest.mark.parametrize('shared, at', [(False, (4, 4)), (True, (5, 3))], ids=['a duty beside each', 'one duty beside both'])
def test_a_batch_over_the_record_limit_only_by_other_duties_is_refused_whole(pair, monkeypatch, shared, at):
    """Two edits put one person on duties that run beside others of that person, whose overlap marks change with them. A
    batch at the limit is saved and undone; one record less refuses it, though the two edits alone would fit. One check
    per duty counted a duty again for every edit that touched it (5 where three duties are affected), so the batch never
    refuses what was accepted before; its refusal is about no one duty and says that the change is too big."""
    def build(h):
        typ, (a, b, c) = open_type(h), h.seed['people'][:3]
        late = ('T10:00:00+01:00', 'T12:00:00+01:00')
        workspace, rows = issued(h, lambda w: [
            duty(h, w, 0, [b], typ=typ), duty(h, w, 0 if shared else 1, [c], typ=typ, location=1),
            *(duty(h, w, day, [a], typ=typ, times=late) for day in ((0,) if shared else (0, 1)))], days=7)
        return workspace, sent(workspace, [edit(workspace, row, people=[a]) for row in rows if row['participants'][0]['person_id'] != a])
    for scene, batched, limit in zip(pair(build), (False, True), at):
        def allow(maximum):
            with transaction(scene.h.app.state.engine, write=True) as db:
                db.get(m.Department, scene.h.seed['department_id']).bulk_settings = {'bulk_max_items': maximum, 'bulk_direct_max': 1}
        assert len(scene.payload['items']) == 2 <= limit - 1
        with route(monkeypatch, batched=batched):
            allow(limit - 1)
            before = everything(scene.h)
            preview, refused = (post(scene.h, path, {'payload': scene.payload}) for path in ('/api/commands/preview', '/api/commands'))
            after = everything(scene.h)
            assert {name for name in after if after[name] != before[name]} == set()
            if batched:
                others = '1 other session' if shared else '2 other sessions'
                words = (f'This change is too big: with {others} it also affects, it comes to {limit} records, and a bulk change '
                         f'can affect at most {limit - 1}. Nothing was changed. Choose fewer sessions.')
                assert [(status, reply['error']) for status, reply in (preview, refused)] == [
                    (422, {'code': 'BULK_ITEM_LIMIT', 'message': words, 'details': None})] * 2
            else:
                words = f'Choose at most {limit - 1} affected records per bulk change'
                assert preview[0] == 200 and [(row['result'], row['issues'][0]['message']) for row in preview[1]['items'][1:]] == [
                    ('problem', words)]
                assert (refused[0], refused[1]['error']) == (409, {
                    'code': 'BULK_ITEM_LIMIT', 'message': words, 'details': {'failed_index': 1, 'completed': 0, 'total': 2}})
            allow(limit)
            preview, applied = (post(scene.h, path, {'payload': scene.payload}) for path in ('/api/commands/preview', '/api/commands'))
            assert preview[0] == applied[0] == 200 and preview[1]['counts']['ready'] == applied[1]['counts']['changed'] == 2, applied
            undone = post(scene.h, '/api/commands', {'payload': applied[1]['undo']['payload']})
            assert undone[0] == 200, undone


def refusals(h):
    """Duty four of five is refused, each in its own way; the others are sound."""
    a, b, c = h.seed['people'][:3]
    typ = open_type(h)
    workspace, rows = issued(h, lambda w: [duty(h, w, day, [a], typ=typ) for day in range(5)])
    return workspace, rows, [edit(workspace, row, people=[b]) for row in rows], c


def locked(h, workspace, rows, items, person):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Shift, rows[3]['id']).locked = True


def inactive(h, workspace, rows, items, person):
    items[3] = edit(workspace, rows[3], people=[person])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, person).active = False
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def stale(h, workspace, rows, items, person):
    items[3] = edit(workspace, rows[3], people=[person], revision=workspace['revision'] + 7)


def outside(h, workspace, rows, items, person):
    far = duty(h, workspace, 40)
    items[3] = edit(workspace, rows[3], start=far['start'], end=far['end'])


def unknown_duty(h, workspace, rows, items, person):
    items[3]['payload']['shift_id'] = str(uuid.UUID(int=99))


def foreign_person(h, workspace, rows, items, person):
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Organisation(name='Another synthetic organisation', timezone='Europe/London')
        db.add(other)
        db.flush()
        hidden = m.Person(organisation_id=other.id, display_name='Hidden synthetic person')
        db.add(hidden)
        db.flush()
        items[3] = edit(workspace, rows[3], people=[hidden.id])


@pytest.mark.parametrize('fault', [locked, inactive, stale, outside, unknown_duty, foreign_person], ids=lambda f: f.__name__)
def test_a_refused_duty_keeps_its_code_and_row_and_nothing_is_written(pair, monkeypatch, fault):
    def build(h):
        workspace, rows, items, person = refusals(h)
        fault(h, workspace, rows, items, person)
        return workspace, sent(workspace, items)
    scenes = pair(build)
    old, new = both(scenes, monkeypatch, checks=None)
    assert old.raw[0] == new.raw[0] >= 400
    assert new.raw[1]['error']['details']['failed_index'] == 3, new.raw[1]
    for scene in scenes:
        after = stored(scene.h)
        for table in ('workspaces', 'shifts', 'assignments', 'shift_services', 'change_sets', 'audit_events', 'organisations'):
            assert after[table] == scene.before[table], table


def test_a_new_mandatory_staffing_gap_names_the_duty_that_opens_it(pair, monkeypatch):
    """A trainee left without the supervision the duty type demands is refused for the whole batch, never relaxed."""
    def build(h):
        typ = supervised_type(h)
        workspace, rows = issued(h, lambda w: [duty(h, w, day, typ=typ) for day in range(3)], days=7)
        items = [edit(workspace, row, location_id=h.seed['locations'][1]) for row in rows]
        items[1] = edit(workspace, rows[1], people=[{'person_id': h.seed['people'][0], 'participation': 'trainee'}])
        return workspace, sent(workspace, items)
    old, new = both(pair(build), monkeypatch, checks=None)
    assert old.raw[0] == new.raw[0] == 409 and new.raw[1]['error']['details']['failed_index'] == 1, new.raw[1]


def test_choosing_to_apply_the_ready_duties_keeps_the_refused_one(pair, monkeypatch):
    def build(h):
        workspace, rows, items, person = refusals(h)
        locked(h, workspace, rows, items, person)
        return workspace, sent(workspace, items, apply_ready_only=True)
    old, new = both(pair(build), monkeypatch, checks=None)
    assert new.raw[0] == 200 and new.raw[1]['counts']['changed'] == 4 and new.raw[1]['staged_count'] == 1


@pytest.mark.parametrize('allowed', [True, False], ids=['people', 'definition'])
def test_a_scheduling_group_editor_is_still_judged_on_every_duty(pair, monkeypatch, allowed):
    """Authority over a part of the rota is checked against the whole rota for each duty, as before."""
    from .test_p2_groups import _build_integrated
    from .test_planning_groups_drafts import tree

    def build(h):
        a, b = h.seed['people'][:2]
        workspace, first, _ = _build_integrated(h, people=[a], membership=tree(a, b))
        made = h.command('admin', 'shift.create', duty(h, workspace, 1, [a]), revision=workspace['revision'])
        workspace = made['workspace']
        second = next(row for row in h.detail(workspace)['shifts'] if row['id'] != first['id'])
        return workspace, sent(workspace, [edit(workspace, first, people=[b]), edit(
            workspace, second, people=[b], **({} if allowed else {'location_id': h.seed['locations'][1]}))])
    old, new = both(pair(build), monkeypatch, checks=None)
    if allowed:
        assert new.raw[0] == 200 and new.checks == old.checks == (2, 4)
    else:
        assert new.raw[0] == 409 and new.raw[1]['error']['code'] == 'SESSION_DEFINITION_AUTHORITY'
        assert new.raw[1]['error']['details']['failed_index'] == 1


def test_a_retry_with_the_same_key_answers_from_the_receipt(h):
    workspace, rows = issued(h, lambda w: [duty(h, w, day, [h.seed['people'][0]]) for day in range(3)])
    payload, key = selected(h, rows), m.uid()
    fingerprint = post(h, '/api/commands/preview', {'payload': payload})[1]['fingerprint']
    body = {'kind': 'bulk.apply', 'payload': payload, 'expected_fingerprint': fingerprint}
    first, second = (h.client('coordinator').post('/api/commands', headers={'idempotency-key': key}, json=body) for _ in range(2))
    assert first.status_code == second.status_code == 200
    assert first.json()['receipt_id'] == second.json()['receipt_id']
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace['id'])) == 1


def test_only_edits_of_different_duties_by_an_editor_of_the_whole_rota_share_a_check(h, monkeypatch):
    item = {'item_kind': 'shift.update', 'target_id': 'rota', 'payload': {'shift_id': 'one'}}
    other = {**item, 'payload': {'shift_id': 'two'}}
    value = {'reason': REASON}
    assert bulk._session_edits(value, [item, other]) and bulk._writes_first(value, [item, other])
    assert not bulk._session_edits(value, [item, item])
    assert not bulk._session_edits(value, [item, {**other, 'item_kind': 'shift.action'}])
    assert not bulk._writes_first({**value, 'only': [0]}, [item, other])
    # An editor of one scheduling group is judged against the whole rota for each duty, as before.
    monkeypatch.setattr('apps.api.services.planning_groups.unrestricted', lambda *_: False)
    monkeypatch.setattr('apps.api.services.workspace_access.require_edit', lambda *_: {'purpose': 'integrated'})
    assert bulk.session_edit_batch(SimpleNamespace(info={}), None, None) is None


def test_action_form_duplicate_shift_id_falls_back_to_sequential_and_replaces_participants(h):
    a, b, c = h.seed['people'][:3]
    workspace, rows = issued(h, lambda w: [duty(h, w, 0, [a]), duty(h, w, 1, [a])], days=7)
    first = edit(workspace, rows[0], people=[b])
    second_payload = edit(workspace, rows[0], people=[c])['payload']
    action_form = {'target_id': workspace['id'], 'expected_revision': workspace['revision'],
                   'changes': [{'item_kind': 'shift.update', 'payload': second_payload}]}
    payload = sent(workspace, [first, action_form])
    assert not bulk._session_edits(payload, payload['items'])
    checked = post(h, '/api/commands/preview', {'payload': payload})
    assert checked[0] == 200 and checked[1]['counts']['ready'] == 2, checked
    applied = post(h, '/api/commands', {'payload': payload, 'expected_fingerprint': checked[1]['fingerprint']})
    assert applied[0] == 200, applied
    after = sessions(h, workspace)
    edited = next(row for row in after if row['id'] == rows[0]['id'])
    assert [person['person_id'] for person in edited['participants']] == [c]


def test_session_edits_rejects_empty_string_target_id():
    value = {'reason': REASON, 'item_kind': 'shift.update'}
    assert not bulk._session_edits(value, [{'target_id': '', 'payload': {'shift_id': ''}}])

def test_session_edits_rejects_a_change_that_retargets_another_duty():
    value = {'reason': REASON, 'item_kind': 'shift.update'}
    items = [
        {'target_id': 'one'},
        {'target_id': 'two', 'changes': [{'field': 'shift_id', 'how': 'set', 'value': 'one'}]},
    ]
    assert not bulk._session_edits(value, items)


@pytest.mark.parametrize('field', ['workspace_id', 'shift_id'])
def test_session_edits_rejects_an_untargeted_row_with_retargeting_changes(field):
    value = {'reason': REASON, 'item_kind': 'shift.update'}
    items = [{'target_id': None, 'changes': [{'field': field, 'how': 'set', 'value': 'named'}]}]
    assert not bulk._session_edits(value, items)


def test_reads_checks_and_statements_do_not_grow_with_the_duties(h, monkeypatch):
    """5 and 20 published duties: the work of one command, not of each duty. No wall clock."""
    typ, people = open_type(h), h.seed['people'][:3]
    workspace, rows = issued(h, lambda w: [duty(h, w, day, [people[day % 3]], typ=typ) for day in range(27)], reasons=range(20))
    counts = Counter()

    def sql(_connection, _cursor, statement, *_):
        counts['sql'] += 1
        read = statement.split('FROM')[0]
        counts['snapshot'] += 'publications.snapshot' in read
        counts['validation'] += 'publications.validation' in read
    scope = published_changes.validation_scope

    def scoped(*args, **options):
        counts['scopes'] += 1
        return scope(*args, **options)
    monkeypatch.setattr(published_changes, 'validation_scope', scoped)
    measured, fingerprint = {}, None
    for size, chosen in ((5, rows[:5]), (20, rows[5:25])):
        payload = selected(h, chosen)
        for path in ('/api/commands/preview', '/api/commands'):
            with route(monkeypatch, batched=True) as checks:
                counts.clear()
                event.listen(h.app.state.engine, 'before_cursor_execute', sql)
                try:
                    status, reply = post(h, path, {'payload': payload, 'expected_fingerprint': fingerprint if path == '/api/commands' else None})
                finally:
                    event.remove(h.app.state.engine, 'before_cursor_execute', sql)
            assert status == 200, reply
            fingerprint = reply.get('fingerprint')
            measured[size, path] = {**counts, 'checks': len(checks)}
        assert reply['counts']['changed'] == size
    for path in ('/api/commands/preview', '/api/commands'):
        few, many = measured[5, path], measured[20, path]
        assert few['checks'] == many['checks'] == 1, measured
        for name in ('snapshot', 'validation', 'scopes'):
            assert abs(many[name] - few[name]) <= 2, (name, measured)
        assert abs(many['sql'] - few['sql']) <= 15, measured
        assert many['sql'] <= 220, measured
