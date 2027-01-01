from datetime import date
import json
from urllib.parse import urlencode

import pytest
from sqlalchemy import func, insert, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity


def other_department_people(db, organisation, *names):
    dept = m.Department(organisation_id=organisation, name='Other department')
    people = [m.Person(organisation_id=organisation, display_name=name) for name in names]
    db.add_all([dept, *people])
    db.flush()
    rank = m.Category(department_id=dept.id, name='Other rank', starts_on=date(2020, 1, 1))
    db.add(rank)
    db.flush()
    db.add_all([m.Membership(department_id=dept.id, category_id=rank.id, person_id=person.id,
                             starts_on=rank.starts_on) for person in people])
    return dept.id, *(person.id for person in people)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_people_picker_uses_acting_department_dates_and_explicit_org_sharing(h):
    dept, org, rank = (h.seed[key] for key in ('department_id', 'organisation_id', 'category'))
    rota = h.workspace()
    path = f"/api/people-picker?workspace_id={rota['id']}"
    invite = '/api/people-picker'
    me = h.get('admin', '/api/me')
    assert me['organisation']['share_people_between_departments'] is False
    with transaction(h.app.state.engine, write=True) as db:
        other, shared, duplicate, namesake, no_break, remote_twin, composed, decomposed = other_department_people(
            db, org, 'Fictional Discovery', 'Synthetic Same Profile', 'Synthetic  Same Profile', 'Synthetic\u00a0Same Profile',
            'Synthetic Local Namesake', 'Synthetic Caf\u00e9', 'Synthetic Cafe\u0301')
        foreign = m.Organisation(name='Other organisation')
        db.add(foreign)
        db.flush()
        _, foreign_person = other_department_people(db, foreign.id, 'Fictional Discovery Abroad')
        dated = m.Person(organisation_id=org, display_name='Fictional Dated')
        ended = m.Person(organisation_id=org, display_name='Fictional Ended')
        inactive = m.Person(organisation_id=org, display_name='Fictional Inactive', active=False,
                            inactive_from=date(2026, 10, 6))
        withdrawn = m.Person(organisation_id=org, display_name='Fictional Withdrawn')
        local_twin = m.Person(organisation_id=org, display_name='Synthetic Local Namesake')
        db.add_all([dated, ended, inactive, withdrawn, local_twin])
        db.flush()
        db.add_all([
            m.Membership(department_id=dept, category_id=rank, person_id=dated.id, starts_on=date(2026, 10, 6)),
            m.Membership(department_id=dept, category_id=rank, person_id=ended.id,
                         starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 6)),
            m.Membership(department_id=dept, category_id=rank, person_id=inactive.id, starts_on=date(2020, 1, 1)),
            m.Membership(department_id=dept, category_id=rank, person_id=withdrawn.id,
                         starts_on=date(2020, 1, 1), withdrawn=True),
            m.Membership(department_id=dept, category_id=rank, person_id=local_twin.id, starts_on=date(2020, 1, 1)),
        ])
        later, expires, leaves, removed = dated.id, ended.id, inactive.id, withdrawn.id
        local = local_twin.id
    identity(h, 'other-coordinator', ['coordinator'], department=other)

    def ids(value, *, search=False):
        fields = {'id', 'name', 'ambiguous'} if search else {'id', 'name'}
        assert all(set(row) == fields for row in value['people'])
        return {row['id'] for row in value['people']}

    seed = {*h.seed['people'], local}
    assert ids(h.get('coordinator', path + '&day=2026-10-05')) == seed | {expires, leaves}
    assert ids(h.get('coordinator', path + '&day=2026-10-06')) == seed | {later}
    assert ids(h.get('admin', invite)) == seed | {leaves}
    assert not ids(h.get('admin', invite + '?q=Discovery'))
    h.get('staff', path + '&day=2026-10-06', status=403)
    h.get('coordinator', invite, status=403)
    h.get('other-coordinator', path + '&day=2026-10-06', status=404)
    h.get('other-coordinator', path + '&day=2026-10-06&local_batch=true', status=404)
    h.get('coordinator', path + '&day=2026-10-11', status=422)

    settings = {'department_name': me['department']['name'], 'department_revision': me['department']['revision'],
                'organisation_name': me['organisation']['name'], 'timezone': me['organisation']['timezone'],
                'week_start': me['organisation']['week_start'], 'share_people_between_departments': True,
                'reason': 'Enable discovery for a synthetic organisation'}
    revision = me['organisation']['revision']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=other, role='admin',
                             starts_on=date(2020, 1, 1)))
    # Admin in every department is not enough; organisation settings need the explicit grant.
    denied = h.command('admin', 'department.settings', settings, dept, revision, status=403)
    assert denied['error']['code'] == 'ORGANISATION_ADMIN_REQUIRED'
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=dept,
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    saved = h.command('admin', 'department.settings', settings, dept, revision)
    assert saved['organisation']['share_people_between_departments'] is True
    assert saved['previous']['share_people_between_departments'] is False
    assert ids(h.get('admin', invite)) == seed | {leaves}
    assert ids(h.get('admin', invite + '?' + urlencode({'q': '\u00a0'}))) == seed | {leaves}
    assert h.get('admin', invite + '?q=Di')['people'] == [
        {'id': shared, 'name': 'Fictional Discovery', 'ambiguous': False}]
    for query in ('D', ' D\u00a0', 'e\u0301', 'D d', 'd\u00a0D d', 'e\u0301 \u00e9'):
        short = h.get('admin', invite + '?' + urlencode({'q': query}))
        assert short == {'people': [], 'sharing': True, 'has_more': False}
    assert ids(h.get('coordinator', path + '&day=2026-10-06&q=Fictional'), search=True) == {shared}
    expected = {duplicate: 'Synthetic Same Profile', namesake: 'Synthetic  Same Profile',
                no_break: 'Synthetic\u00a0Same Profile'}
    for query in ('Same Profile', 'Same\u00a0Profile'):
        shown = {}
        for offset in range(len(expected)):
            result = h.get('admin', invite + '?' + urlencode({'q': query, 'limit': 1, 'offset': offset}))
            [person] = result['people']
            assert person['ambiguous'] is True
            shown[person['id']] = person['name']
            assert result['has_more'] is (offset < len(expected) - 1)
        assert shown == expected
    for spelling in ('Caf', 'Caf\u00e9', 'Cafe\u0301'):
        results = h.get('admin', invite + '?' + urlencode({'q': spelling}))['people']
        assert {person['id']: person['ambiguous'] for person in results} == {composed: True, decomposed: True}
    assert h.get('admin', invite + '?q=Local%20Namesake')['people'] == [
        {'id': remote_twin, 'name': 'Synthetic Local Namesake', 'ambiguous': True}]
    assert not ids(h.get('coordinator', path + '&day=2026-10-06&q=%25'))
    assert not {foreign_person, removed} & ids(h.get('coordinator', path + '&day=2026-10-06'))
    restored = h.command('admin', 'department.settings', {**saved['previous'], 'reason': 'Undo sharing'},
                         dept, saved['organisation']['revision'])
    assert restored['organisation']['share_people_between_departments'] is False
    assert not ids(h.get('admin', invite + '?q=Discovery'))


def add_local_people(db, seed, names_and_starts):
    rows = [(m.uid(), name, start) for name, start in names_and_starts]
    db.execute(insert(m.Person), [
        {'id': pid, 'organisation_id': seed['organisation_id'], 'display_name': name} for pid, name, _ in rows])
    db.execute(insert(m.Membership), [
        {'person_id': pid, 'department_id': seed['department_id'], 'category_id': seed['category'],
         'starts_on': start} for pid, _, start in rows])
    return [pid for pid, _, _ in rows]


def test_large_local_pages_keep_default_explicit_and_shared_limits_and_dated_access(h):
    org = h.seed['organisation_id']
    workspace = h.workspace()
    rota = f"/api/people-picker?workspace_id={workspace['id']}"
    path = rota + '&day=2026-10-06'
    batch = path + '&local_batch=true'
    initial = h.get('coordinator', path)['people']
    with transaction(h.app.state.engine, write=True) as db:
        ids = add_local_people(db, h.seed, [
            (f'Local {i:04}', date(2020, 1, 1) if i < 201 else date(2026, 10, 6))
            for i in range(4001 - len(initial))])
        _, *remote = other_department_people(db, org, *(['Remote namesake'] * 201))
        db.get(m.Organisation, org).share_people_between_departments = True

    first = h.get('coordinator', batch)
    assert len(first['people']) == 4000 and first['has_more']
    tail = h.get('coordinator', batch + '&offset=4000')
    assert len(tail['people']) == 1 and not tail['has_more']
    all_rows = first['people'] + tail['people']
    assert {p['id'] for p in all_rows} == set(ids) | {p['id'] for p in initial}
    assert all(set(p) == {'id', 'name'} for p in all_rows)
    assert h.get('coordinator', batch + '&offset=1') == {
        'people': all_rows[1:], 'sharing': True, 'has_more': False}
    for suffix in ('', '&local_batch=true&limit=200'):
        assert h.get('coordinator', path + suffix) == {
            'people': all_rows[:200], 'sharing': True, 'has_more': True}
    assert h.get('coordinator', batch + '&limit=1')['people'] == all_rows[:1]
    h.get('coordinator', batch + '&limit=0', status=422)
    h.get('coordinator', batch + '&limit=201', status=422)
    search = h.get('coordinator', batch + '&q=Remote')
    assert search['people'] == [{'id': pid, 'name': 'Remote namesake', 'ambiguous': True}
                                for pid in sorted(remote)[:200]]
    assert search['has_more']
    earlier = h.get('coordinator', rota + '&day=2026-10-05&local_batch=true')
    assert {p['id'] for p in earlier['people']} == set(ids[:201]) | {p['id'] for p in initial}
    assert h.get('admin', '/api/people-picker?local_batch=true') == earlier
    h.get('coordinator', rota + '&day=2026-10-11&local_batch=true', status=422)
    h.get('staff', batch, status=403)
    h.get('coordinator', '/api/people-picker?local_batch=true', status=403)


def test_wide_local_batch_stops_consuming_the_cursor_at_the_first_omitted_name():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from sqlalchemy.engine.result import IteratorResult, SimpleResultMetaData
    from apps.api.services.people import LOCAL_PICKER_BATCH_ROWS, picker_people

    # A real SQLAlchemy result with a lazy source. Count consumed rows independently of driver buffering.
    numbers = iter(range(LOCAL_PICKER_BATCH_ROWS + 1))
    rows = IteratorResult(SimpleResultMetaData(['id', 'name']),
                          ((f'00000000-0000-4000-8000-{i:012}', '𠀀' * 160) for i in numbers))
    db = SimpleNamespace(execute=Mock(return_value=rows))
    actor = SimpleNamespace(organisation_id=m.uid(), department_id=m.uid())
    page = picker_people(db, actor, SimpleNamespace(share_people_between_departments=False),
                         date(2026, 10, 6), search='', offset=0, limit=200, local_batch=True)
    assert page['has_more'] and 200 < len(page['people']) < LOCAL_PICKER_BATCH_ROWS
    assert next(numbers, None) == len(page['people']) + 1
    assert rows.closed
    assert 0 < db.execute.call_args.args[0].get_execution_options()['yield_per'] < LOCAL_PICKER_BATCH_ROWS


def test_local_batch_splits_by_encoded_bytes_and_resumes_on_the_first_omitted_name(h):
    from apps.api.services.people import LOCAL_PICKER_BATCH_BYTES

    path = '/api/people-picker?local_batch=true'
    existing = h.get('admin', path)['people']
    names = [f'{i:04}' + '𠀀"' * 78 for i in range(700)]
    with transaction(h.app.state.engine, write=True) as db:
        ids = add_local_people(db, h.seed, [(name, date(2020, 1, 1)) for name in names])
    first = h.get('admin', path)
    assert first['has_more']
    second = h.get('admin', path + f"&offset={len(first['people'])}")
    assert not second['has_more']
    expected = [{'id': pid, 'name': name} for pid, name in zip(ids, names, strict=True)]
    assert first['people'] + second['people'] == expected + existing

    def size(rows):
        return len(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode())

    assert size(first['people']) <= LOCAL_PICKER_BATCH_BYTES < size(first['people'] + second['people'][:1])


def test_session_picker_names_only_the_people_already_saved_on_that_session(h):
    rota = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    shift = h.detail(rota)['shifts'][0]
    with transaction(h.app.state.engine, write=True) as db:
        _, former_supervisor = other_department_people(db, h.seed['organisation_id'], 'Synthetic Saved Supervisor')
        assignment = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift['id']))
        assignment.supervisor_person_id = former_supervisor
        expected_name = db.get(m.Person, assignment.person_id).display_name
        membership = db.scalar(select(m.Membership).where(m.Membership.person_id == former_supervisor))
        membership.ends_on = date(2026, 10, 5)
    path = f"/api/people-picker?workspace_id={rota['id']}&day=2026-10-05"
    bare = h.get('coordinator', path)
    assert 'saved_people' not in bare
    response = h.client('coordinator').get(f"{path}&shift_id={shift['id']}")
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'private, no-store'
    choices = response.json()
    assert former_supervisor not in {row['id'] for row in choices['people']}
    assert choices['saved_people'] == {h.seed['people'][0]: expected_name,
                                      former_supervisor: 'Synthetic Saved Supervisor'}
    assert h.get('coordinator', f"{path}&shift_id={shift['id']}&local_batch=true") == choices
    different = h.workspace('Another rota')
    denied = h.get('coordinator',
        f"/api/people-picker?workspace_id={different['id']}&day=2026-10-05&shift_id={shift['id']}", status=404)
    assert denied['error']['code'] == 'NOT_FOUND'


@pytest.fixture
def shared_session_people(h):
    with transaction(h.app.state.engine, write=True) as db:
        org_id = h.seed['organisation_id']
        _, person, supervisor, ambiguous, _ = other_department_people(db, org_id,
            'Synthetic Shared Member', 'Synthetic Shared Supervisor', 'Synthetic Matching Name', 'Synthetic  Matching Name')
        foreign = m.Organisation(name='Other synthetic organisation')
        db.add(foreign)
        db.flush()
        _, outsider = other_department_people(db, foreign.id, 'Synthetic Other Member')
    return person, supervisor, ambiguous, outsider


def set_sharing(h, enabled):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).share_people_between_departments = enabled


def people_on_session(h, person, supervisor, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00'):
    return [{'person_id': person, 'start': start, 'end': end},
            {'person_id': h.seed['people'][0], 'supervisor_person_id': supervisor, 'start': start, 'end': end}]


def saved_people_on_session(h, workspace, shift_id):
    row = next(row for row in h.detail(workspace)['shifts'] if row['id'] == shift_id)
    return {(p['person_id'], p.get('supervisor_person_id')) for p in row['participants']}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_session_write_checks_shared_people_and_retains_saved_references(h, shared_session_people):
    person, supervisor, ambiguous, outsider = shared_session_people
    workspace = h.workspace()
    assert h.shift(workspace, people=[person], status=404)['error']['code'] == 'NOT_FOUND'
    set_sharing(h, True)
    picker = f"/api/people-picker?workspace_id={workspace['id']}&day=2026-10-04&q=Shared"
    choices = h.get('coordinator', picker)['people']
    assert {(p['id'], p['ambiguous']) for p in choices} == {(person, False), (supervisor, False)}
    for refused in (ambiguous, outsider):
        assert h.shift(workspace, people=[refused], status=404)['error']['code'] == 'NOT_FOUND'
    assert not h.detail(workspace)['shifts']

    participants = people_on_session(h, person, supervisor)
    made = h.shift(workspace, people=participants)
    workspace, shift_id = made['workspace'], made['shift_id']
    expected = {(person, None), (h.seed['people'][0], supervisor)}
    assert saved_people_on_session(h, workspace, shift_id) == expected
    set_sharing(h, False)
    participants[0]['fixed'] = True
    row = h.detail(workspace)['shifts'][0]
    payload = {key: row[key] for key in s.ShiftInput.model_fields}
    misplaced = [participants[0], {**participants[1], 'supervisor_person_id': person}]
    refused = h.command('coordinator', 'shift.update', {**payload, 'workspace_id': workspace['id'],
        'shift_id': shift_id, 'participants': misplaced}, revision=workspace['revision'], status=404)
    assert refused['error']['code'] == 'NOT_FOUND'
    assert saved_people_on_session(h, workspace, shift_id) == expected
    saved = h.command('coordinator', 'shift.update', {**payload, 'workspace_id': workspace['id'],
        'shift_id': shift_id, 'participants': participants}, revision=workspace['revision'])
    assert saved_people_on_session(h, saved['workspace'], shift_id) == expected
    for shared in (person, supervisor):
        h.get('coordinator', f'/api/people/{shared}/card', status=404)
    stored = h.detail(saved['workspace'])['shifts'][0]['participants']
    assert next(p for p in stored if p['person_id'] == person)['fixed'] is True


def test_copy_previous_keeps_saved_shared_participant_and_supervisor(h, shared_session_people):
    person, supervisor, *_ = shared_session_people
    set_sharing(h, True)
    source = h.shift(h.workspace(), people=people_on_session(h, person, supervisor))['workspace']
    # A copy carries the supervisor link to new days, so it needs the shared match there: sharing stays on.
    copied = copy_previous(h, source)['workspace']
    [row] = h.detail(copied)['shifts']
    assert saved_people_on_session(h, copied, row['id']) == {(person, None), (h.seed['people'][0], supervisor)}


def copy_previous(h, source, status=200):
    return h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic copied rota', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18',
        'source_workspace_id': source['id'], 'source_revision': source['revision'], 'copy_people': True}, status=status)


@pytest.mark.parametrize('linked', [True, False], ids=['carried-link', 'participant-only'])
def test_copy_previous_after_sharing_is_revoked_keeps_saved_people_but_not_a_carried_shared_link(
        h, shared_session_people, linked):
    """Once sharing is revoked, a saved shared participant is still copied, but a named supervisor link the copy
    would carry to the new days needs authority there: the whole copy is refused, without saying who."""
    person, supervisor, *_ = shared_session_people
    set_sharing(h, True)
    people = people_on_session(h, person, supervisor)
    if not linked:
        people[1].pop('supervisor_person_id')
    source = h.shift(h.workspace(), people=people)['workspace']
    set_sharing(h, False)
    with transaction(h.app.state.engine) as db:
        rotas = db.scalar(select(func.count()).select_from(m.Workspace))
    if linked:
        refused = copy_previous(h, source, status=404)['error']
        assert (refused['code'], refused['message']) == ('NOT_FOUND', 'Person not found'), refused
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(func.count()).select_from(m.Workspace)) == rotas, 'No rota was created'
        return
    copied = copy_previous(h, source)['workspace']
    [row] = h.detail(copied)['shifts']
    assert saved_people_on_session(h, copied, row['id']) == {(person, None), (h.seed['people'][0], None)}


def test_regenerating_a_series_keeps_people_saved_on_the_series_and_occurrence(h, shared_session_people):
    from .test_series_overlap_api import candidate, reviewed

    person, supervisor, *_ = shared_session_people
    template = reviewed(h, candidate(h))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RecurringSeries, template['id'])
        row.definition = {**row.definition, 'default_person_ids': [person]}
    workspace = h.workspace()
    workspace = h.command('coordinator', 'series.expand', {
        'workspace_id': workspace['id'], 'series_id': template['id']}, revision=workspace['revision'])['workspace']
    [occurrence] = h.detail(workspace)['shifts']
    with transaction(h.app.state.engine, write=True) as db:
        assignment = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == occurrence['id']))
        assignment.supervisor_person_id = supervisor
    reply = h.command('coordinator', 'series.reconcile', {'workspace_id': workspace['id'],
        'series_id': template['id'], 'expected_series_revision': template['revision'], 'from_on': '2026-10-05',
        'replace_modified': True, 'participant_policy': 'preserve_offsets',
        'reason': 'Keep previously assigned people'}, revision=workspace['revision'])
    assert reply['updated_count'] == 1
    assert saved_people_on_session(h, reply['workspace'], occurrence['id']) == {(person, supervisor)}


def test_bulk_session_creation_and_edit_use_the_same_shared_people_rules(h, shared_session_people):
    from .test_bulk import REASON, preview
    from .test_bulk_draft_session_creation import creation

    person, supervisor, *_ = shared_session_people
    workspace = h.workspace()
    item = creation(h, workspace)
    value = item['payload']
    value['participants'] = people_on_session(h, person, supervisor, value['start'], value['end'])
    body = {'items': [item], 'reason': REASON}
    refused = preview(h, 'coordinator', body)
    assert refused['counts']['problem'] == 1
    assert refused['items'][0]['issues'][0]['code'] == 'NOT_FOUND'
    set_sharing(h, True)
    added = h.command('coordinator', 'bulk.apply', body)
    assert added['counts']['changed'] == 1
    [row] = h.detail(workspace)['shifts']
    expected = {(person, None), (h.seed['people'][0], supervisor)}
    assert saved_people_on_session(h, workspace, row['id']) == expected

    set_sharing(h, False)
    edit = {'item_kind': 'shift.update', 'selection': {'collection': 'sessions', 'include_ids': [row['id']]},
            'changes': [{'field': 'location_id', 'how': 'set', 'value': h.seed['locations'][1]}], 'reason': REASON}
    checked = preview(h, 'coordinator', edit)
    assert checked['counts']['ready'] == 1, checked['items']
    updated = h.command('coordinator', 'bulk.apply', edit, expected_fingerprint=checked['fingerprint'])
    assert updated['counts']['changed'] == 1
    assert h.detail(workspace)['shifts'][0]['location_id'] == h.seed['locations'][1]
    assert saved_people_on_session(h, workspace, row['id']) == expected


def test_people_picker_unique_normalized_search_terms(h):
    org = h.seed['organisation_id']
    with transaction(h.app.state.engine, write=True) as db:
        _, dotted, hyphenated, accented = other_department_people(
            db, org, 'Dr. A. B. Sample', 'Synthetic A-B', 'Synthetic Caf\u00e9')
        foreign = m.Organisation(name='Other synthetic org for search')
        db.add(foreign)
        db.flush()
        _, foreign_person = other_department_people(db, foreign.id, 'Dr. A. B. Outsider')
    set_sharing(h, True)

    for short_query in (
        'a', 'A', 'a a', 'a A', 'd D d', 'a\u00a0A', 'a\tA',
        'e\u0301 \u00e9', 'a\u0301 A\u0301', '\u0130', 'q\u0308 q\u0308',
        'a.', 'a .', 'a. a', 'a, A', 'a-a', '(a) A!', '--', '%%', '...',
    ):
        result = h.get('admin', '/api/people-picker?' + urlencode({'q': short_query}))
        assert result == {'people': [], 'sharing': True, 'has_more': False}, f'expected empty for {short_query!r}'

    found_ab = {row['id'] for row in h.get('admin', '/api/people-picker?' + urlencode({'q': 'a b'}))['people']}
    assert {dotted, hyphenated} <= found_ab
    assert foreign_person not in found_ab

    assert [row['id'] for row in h.get('admin', '/api/people-picker?' + urlencode({'q': 'Dr.'}))['people']] == [dotted]
    assert [row['id'] for row in h.get('admin', '/api/people-picker?' + urlencode({'q': 'Sample  sample'}))['people']] == [dotted]
    for spelling in ('Caf\u00e9', 'Cafe\u0301'):
        assert [row['id'] for row in h.get('admin', '/api/people-picker?' + urlencode({'q': spelling}))['people']] == [accented]

    set_sharing(h, False)
    assert h.get('admin', '/api/people-picker?' + urlencode({'q': 'Dr.'})) == {'people': [], 'sharing': False, 'has_more': False}


def test_saved_nonmember_reselection_respects_sharing_and_slot_rules(h):
    org = h.seed['organisation_id']
    trainee, local_other = h.seed['people'][0], h.seed['people'][1]
    workspace = h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        _, saved_sup, twin_sup = other_department_people(db, org, 'Synthetic Twin Supervisor', 'Synthetic Twin Supervisor')
        foreign = m.Organisation(name='Other synthetic org for reselection')
        db.add(foreign)
        db.flush()
        _, outsider = other_department_people(db, foreign.id, 'Synthetic Foreign Supervisor')
        for membership in db.scalars(select(m.Membership).where(m.Membership.person_id == trainee)):
            membership.ends_on = date(2026, 10, 5)
    made = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                   people=[{'person_id': trainee, 'participation': 'trainee', 'start': '2026-10-05T08:00:00+02:00',
                            'end': '2026-10-05T12:00:00+02:00'}])
    workspace, shift_id = made['workspace'], made['shift_id']
    with transaction(h.app.state.engine, write=True) as db:
        assignment = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift_id))
        assignment.supervisor_person_id = saved_sup

    # With sharing off, the session picker still identifies ONLY the saved org people on that shift.
    page = h.get('coordinator', f"/api/people-picker?workspace_id={workspace['id']}&day=2026-10-05&shift_id={shift_id}")
    assert page['sharing'] is False
    assert trainee not in {row['id'] for row in page['people']}
    assert saved_sup not in {row['id'] for row in page['people']}
    assert set(page['saved_people']) == {trainee, saved_sup}
    assert twin_sup not in page['saved_people'] and outsider not in page['saved_people']

    row = h.detail(workspace)['shifts'][0]
    payload = {key: row[key] for key in s.ShiftInput.model_fields}
    restored_participants = [{'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': saved_sup,
                              'start': row['start'], 'end': row['end']}]
    # Restoring the saved former member and ambiguous saved supervisor in their own slots succeeds even with sharing off.
    updated = h.command('coordinator', 'shift.update', {**payload, 'workspace_id': workspace['id'],
        'shift_id': shift_id, 'participants': restored_participants}, revision=workspace['revision'])
    workspace = updated['workspace']
    assert saved_people_on_session(h, workspace, shift_id) == {(trainee, saved_sup)}

    # Moving the saved supervisor onto a different participant or picking the namesake/outsider is still refused.
    for bad in (
        [{'person_id': local_other, 'participation': 'trainee', 'supervisor_person_id': saved_sup,
          'start': row['start'], 'end': row['end']}],
        [{'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': twin_sup,
          'start': row['start'], 'end': row['end']}],
        [{'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': outsider,
          'start': row['start'], 'end': row['end']}],
    ):
        refused = h.command('coordinator', 'shift.update', {**payload, 'workspace_id': workspace['id'],
            'shift_id': shift_id, 'participants': bad}, revision=workspace['revision'], status=404)
        assert refused['error']['code'] == 'NOT_FOUND'

    # Even with sharing enabled, the ambiguous namesake and outsider stay refused.
    set_sharing(h, True)
    for bad in (
        [{'person_id': local_other, 'participation': 'trainee', 'supervisor_person_id': saved_sup,
          'start': row['start'], 'end': row['end']}],
        [{'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': twin_sup,
          'start': row['start'], 'end': row['end']}],
        [{'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': outsider,
          'start': row['start'], 'end': row['end']}],
    ):
        refused = h.command('coordinator', 'shift.update', {**payload, 'workspace_id': workspace['id'],
            'shift_id': shift_id, 'participants': bad}, revision=workspace['revision'], status=404)
        assert refused['error']['code'] == 'NOT_FOUND'


def test_a_removed_session_is_a_stale_revision_never_the_not_found_of_a_supervisor_who_left(h):
    """Both are not found by themselves, in words that say nothing more. The session editor tells them apart by the
    rota's revision, so removing a session has to move it, and the revision the editor opened with has to be refused."""
    person, left, _ = h.seed['people']
    workspace = h.shift(h.workspace(), people=[person])['workspace']
    session = h.detail(workspace)['shifts'][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.Assignment).where(m.Assignment.shift_id == session['id'])).supervisor_person_id = left
        for membership in db.scalars(select(m.Membership).where(m.Membership.person_id == left)):
            membership.ends_on = date(2026, 10, 5)
    times = {'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'}
    payload = {**{key: session[key] for key in s.ShiftInput.model_fields}, **times, 'workspace_id': workspace['id'],
               'shift_id': session['id'], 'participants': [{'person_id': person, 'supervisor_person_id': left, **times}]}

    def refused(revision, status):
        return h.command('coordinator', 'shift.update', payload, revision=revision, status=status)['error']['code']

    assert refused(workspace['revision'], 404) == 'NOT_FOUND'
    assert h.detail(workspace)['workspace']['revision'] == workspace['revision']
    h.command('coordinator', 'workspace.undo', {'reason': 'Synthetic undo'}, workspace['id'], workspace['revision'])
    now = h.detail(workspace)
    assert not now['shifts'] and now['workspace']['revision'] > workspace['revision']
    assert refused(workspace['revision'], 409) == 'STALE_REVISION'


@pytest.mark.parametrize('ended,refused', [('supervisor', True), ('participant', False), ('assignment_type', False),
                                           ('location', False), ('service', False)])
def test_only_a_named_supervisor_makes_a_copy_to_a_later_day_not_found(h, ended, refused):
    """The Copy dialog says that a named supervisor can't be kept on the new day when the rota itself is still there.
    That holds while everything else that has ended by that day is copied, with its findings, and never not found."""
    person, supervisor, _ = h.seed['people']
    workspace = h.shift(h.workspace(), people=[person])['workspace']
    session = h.detail(workspace)['shifts'][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.Assignment).where(m.Assignment.shift_id == session['id'])).supervisor_person_id = supervisor
        rows = {'assignment_type': [db.get(m.AssignmentType, session['assignment_type_id'])],
                'location': [db.get(m.Location, session['location_id'])],
                'service': [db.get(m.Service, service) for service in session['service_ids']]}.get(ended)
        if rows is None:
            left = supervisor if ended == 'supervisor' else person
            rows = db.scalars(select(m.Membership).where(m.Membership.person_id == left)).all()
        assert rows
        for row in rows:
            row.ends_on = date(2026, 10, 5)
    reply = h.command('coordinator', 'shift.copy', {'workspace_id': workspace['id'], 'shift_ids': [session['id']],
        'offset_days': 1, 'reason': 'Synthetic copy'}, revision=workspace['revision'], status=404 if refused else 200)
    if refused:
        assert reply['error']['code'] == 'NOT_FOUND'
    else:
        assert len(h.detail(workspace)['shifts']) == 2
