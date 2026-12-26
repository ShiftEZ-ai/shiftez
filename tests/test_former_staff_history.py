"""Saved history, kept replies and saved comparisons show the current label for people who have left.

What is stored stays as it was: every test reads the stored row again after it was shown."""
import copy
from datetime import date
import json
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import former_staff
from apps.api.services.audit_log import former_staff_label
from .governance_support import identity
from .test_former_staff_label import leave, person
from .test_published_changes import change

EARLIER, LATER = 'Synthetic Quillon', 'Synthetic Quillfeather'
DETAILS = {'given_name': 'Synthetic Givenword', 'family_name': 'Synthetic Familyword', 'title': 'Synthetic Jobword',
           'staff_number': 'SYNTH-7781', 'directory_section': 'Synthetic Sectionword', 'short_code': 'QXZWV',
           'rota_name': 'Synthetic Rotaword', 'rota_aliases': ['Synthetic Aliasword'], 'tags': ['Synthetic Tagword'], 'colour': 'violet'}
WORDS = (EARLIER, LATER, *(word for value in DETAILS.values() for word in (value if isinstance(value, list) else [value])))


def said(value):
    """Which of the removed words `value` still says."""
    text = json.dumps(value, default=str)
    return [word for word in WORDS if word in text]


def reader(h):
    return SimpleNamespace(organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'])


def stored(h, model, *where):
    with transaction(h.app.state.engine) as db:
        columns = model.__table__.c
        return json.dumps([list(row) for row in db.execute(select(model.__table__).where(*where).order_by(columns.id))], default=str)


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_every_version_of_a_former_persons_history_shows_the_label(request, backend):
    h = request.getfixturevalue(backend)
    gone, stays = h.seed['people'][:2]
    person(h, gone, display_name=EARLIER, **DETAILS)
    person(h, gone, display_name=LATER)
    person(h, stays, display_name='Synthetic Colleague', title='Synthetic Kept title')
    path = '/api/catalogues/people/{}/history'
    assert set(WORDS) <= set(said(h.get('admin', path.format(gone))))
    label = leave(h, gone)
    H = m.DefinitionHistory.__table__.c
    before = stored(h, m.DefinitionHistory, H.object_id == gone)
    for role in ('admin', 'coordinator', 'approver', 'auditor'):
        versions = h.get(role, path.format(gone))['versions']
        assert len(versions) >= 3 and [row['object_revision'] for row in versions] == sorted(row['object_revision'] for row in versions)
        assert {row['snapshot']['display_name'] for row in versions} == {label} == {former_staff_label(gone)}
        assert not said(versions), role
        # What is not about who they are stays: these are still the versions of one record.
        assert {row['snapshot']['id'] for row in versions} == {gone} and any(row['snapshot']['active'] for row in versions)
        assert all(row['reason'] for row in versions)
        colleague = h.get(role, path.format(stays))['versions'][-1]['snapshot']
        assert (colleague['display_name'], colleague['title']) == ('Synthetic Colleague', 'Synthetic Kept title')
    assert stored(h, m.DefinitionHistory, H.object_id == gone) == before
    assert set(WORDS) <= {word for word in WORDS if word in before}


def test_a_kept_reply_and_its_undo_hold_no_removed_details(h):
    """The reply of a change to several people is kept with its Undo and read again by its operation key."""
    gone, stays = h.seed['people'][:2]
    person(h, gone, display_name=EARLIER, **DETAILS)
    person(h, stays, display_name='Synthetic Colleague', title='Synthetic Kept title')
    rows = {row['id']: row for row in h.get('coordinator', '/api/catalogues?include=people')['people']}
    key = str(uuid.uuid4())
    h.command('coordinator', 'catalogue.bulk_update', {'catalogue': 'people', 'reason': 'Synthetic change',
        'items': [{'id': ident, 'revision': rows[ident]['revision']} for ident in (gone, stays)], 'set': {'title': 'Synthetic new title'}}, key=key)
    assert said(h.committed('coordinator', key))
    label = leave(h, gone)
    R = m.CommandReceipt.__table__.c
    before = stored(h, m.CommandReceipt, R.key == key)

    reply = h.committed('coordinator', key)
    assert not said(reply)
    assert [row['display_name'] for row in reply['records']] == [label, 'Synthetic Colleague']
    assert [row['display_name'] for row in reply['previous_values']] == [label, 'Synthetic Colleague']
    assert [row['title'] for row in reply['previous_values']] == ['', 'Synthetic Kept title']
    undo = {item['target_id']: item['payload']['value'] for item in reply['undo']['payload']['items']}
    assert undo.keys() == {gone, stays} and undo[stays]['title'] == 'Synthetic Kept title' and undo[gone]['title'] == ''
    # Undo is for the whole change, so it is refused: the colleague keeps what they have now, and nothing comes back.
    h.command('coordinator', reply['undo']['kind'], reply['undo']['payload'], status=409)
    with transaction(h.app.state.engine) as db:
        assert [(db.get(m.Person, ident).display_name, db.get(m.Person, ident).title) for ident in (gone, stays)] == [
            (label, ''), ('Synthetic Colleague', 'Synthetic new title')]
    assert stored(h, m.CommandReceipt, R.key == key) == before and EARLIER in before


def test_kept_replies_of_every_shape_lose_only_the_persons_own_details(h):
    gone, stays = h.seed['people'][:2]
    account = identity(h, 'former_account', ['staff'], person=gone)
    person(h, gone, display_name=EARLIER, **DETAILS)
    label = leave(h, gone)
    row = {'id': gone, 'display_name': EARLIER, 'active': True, **DETAILS}
    fact = {'id': 'fact', 'person_id': gone, 'data': {'title': 'Synthetic rule', 'tags': ['Night']}}
    kept = {'message': EARLIER + ' was changed', 'count': 2, 'record': {'id': 'rule', 'name': 'Synthetic rule', 'tags': ['Night']}, 'fact': fact,
            'items': [{'target_id': gone, 'before': {'tags': DETAILS['tags'], 'title': DETAILS['title']}, 'after': {'tags': []}, 'record': row,
                       'issues': [{'message': f'{EARLIER} has a duty'}]},
                      {'target_id': stays, 'before': {'tags': ['Night']}, 'after': {'tags': []}, 'record': {'id': stays, 'display_name': 'Synthetic Colleague'}}],
            'rows': [{'record': {'id': account, 'display_name': EARLIER, 'subject': 'quillon.login', 'disabled': False}}],
            'undo': {'kind': 'bulk.apply', 'payload': {'reason': 'Undo: Synthetic', 'items': [
                {'item_kind': 'catalogue.update', 'target_id': gone, 'payload': {'catalogue': 'people', 'value': {'display_name': EARLIER, **DETAILS}}},
                {'item_kind': 'catalogue.update', 'target_id': 'clinic', 'payload': {'catalogue': 'services', 'value': {'name': 'Clinic', 'tags': ['Night']}}}]}}}
    before = copy.deepcopy(kept)
    with transaction(h.app.state.engine) as db:
        shown = former_staff.of_reply(db, reader(h), kept)
        untouched = {'record': {'id': stays, 'display_name': EARLIER}}
        assert former_staff.of_reply(db, reader(h), untouched) is untouched
    assert kept == before and list(shown) == list(kept)
    assert not said(shown) and 'quillon.login' not in json.dumps(shown)
    assert shown['message'] == label + ' was changed' and shown['items'][0]['issues'] == [{'message': label + ' has a duty'}]
    assert shown['items'][0]['record'] == {'id': gone, 'display_name': label, 'active': True,
                                           **{key: [] if isinstance(value, list) else '' for key, value in DETAILS.items()}}
    assert shown['items'][1] == kept['items'][1] and shown['record'] == kept['record'] and shown['fact'] == fact
    assert shown['undo']['payload']['items'][1] == kept['undo']['payload']['items'][1]


def test_a_kept_reply_keeps_the_names_of_everybody_and_everything_else(h):
    """A colleague can have the same name or a longer one, and a place, a team or a tag can be named after somebody."""
    gone, same, longer = h.seed['people'][:3]
    person(h, gone, display_name=EARLIER)
    person(h, gone, display_name=EARLIER + ' Married')
    label = leave(h, gone)
    person(h, same, display_name=EARLIER)
    person(h, longer, display_name=EARLIER + ' Smith')
    kept = {'records': [{'id': gone, 'display_name': EARLIER, 'title': 'A'}, {'id': same, 'display_name': EARLIER, 'title': 'B', 'tags': ['Night']}],
            'items': [{'person_id': gone, 'partner': {'id': same, 'display_name': EARLIER}},
                      {'person_id': gone, 'partner': {'id': longer, 'display_name': EARLIER + ' Smith'}, 'message': f'{EARLIER} Smith relieved {EARLIER}'},
                      {'person_id': gone, 'message': f'{EARLIER} Married is in {EARLIER} Team', 'team_name': EARLIER + ' Team',
                       'location': {'id': 'place', 'name': EARLIER + ' Ward'}, 'tags': [EARLIER + ' Tag']}]}
    with transaction(h.app.state.engine) as db:
        shown = former_staff.of_reply(db, reader(h), kept)
    assert shown == {'records': [{'id': gone, 'display_name': label, 'title': ''}, kept['records'][1]],
                     'items': [kept['items'][0], {**kept['items'][1], 'message': f'{EARLIER} Smith relieved {label}'},
                               {**kept['items'][2], 'message': f'{label} is in {EARLIER} Team'}]}


def test_what_changed_since_a_run_holds_no_removed_details(h):
    from .test_bulk_delete_input_changes_audit import completed_proposal
    gone = h.seed['people'][0]
    person(h, gone, display_name=EARLIER, tags=DETAILS['tags'])
    workspace = h.shift(h.workspace(), people=[gone])['workspace']
    job = completed_proposal(h, workspace, [])
    J = m.Job.__table__.c
    leave(h, gone)
    before = stored(h, m.Job, J.id == job['id'])
    changes = h.get('coordinator', f"/api/jobs/{job['id']}/input-changes")['changes']
    row = next(row for row in changes if row['kind'] == 'people' and row['id'] == gone)
    assert not row['before'].get('tags') and row['before']['id'] == gone
    assert not said([row for row in changes if row['kind'] == 'people'])
    assert stored(h, m.Job, J.id == job['id']) == before


@pytest.mark.usefixtures('score_check_enabled')
def test_a_saved_comparison_shows_the_label(h):
    gone, stays = h.seed['people'][:2]
    person(h, gone, display_name=EARLIER)
    person(h, stays, display_name='Synthetic Colleague')
    ident = m.uid()
    report = {'id': ident, 'rotas': [{'name': 'Synthetic rota', 'findings': [
                  {'code': 'MAX_HOURS', 'person_id': gone, 'message': f'{EARLIER} has too many hours'},
                  {'code': 'MAX_HOURS', 'person_id': stays, 'message': 'Synthetic Colleague has too many hours'}]}],
              'frontend': {'fairness': [{'person_id': gone, 'name': EARLIER, 'counts': [1]},
                                        {'person_id': stays, 'name': 'Synthetic Colleague', 'counts': [2]}]}}
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.BenchmarkResult(id=ident, department_id=h.seed['department_id'], starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
                                 created_by=h.seed['identities']['coordinator'], workspace_ids=[], report=report))
    assert h.get('auditor', '/api/benchmarks/' + ident)['benchmark'] == report
    label = leave(h, gone)
    one = h.get('auditor', '/api/benchmarks/' + ident)['benchmark']
    assert h.get('auditor', '/api/benchmarks')['benchmarks'] == [one] and not said(one)
    assert [row['name'] for row in one['frontend']['fairness']] == [label, 'Synthetic Colleague']
    assert [row['message'] for row in one['rotas'][0]['findings']] == [label + ' has too many hours', 'Synthetic Colleague has too many hours']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.BenchmarkResult, ident).report == report


@pytest.mark.usefixtures('score_check_enabled')
def test_an_imported_name_matched_to_a_former_person_shows_the_label(h):
    from .test_score_check_frontend_api import upload
    from .test_score_check_matches import matches
    value = upload(h)
    item = next(item for item in matches(h, value)['items'] if item['kind'] == 'person')
    gone, written = item['matched']['id'], item['as_written']
    label = leave(h, gone)
    shown = next(row for row in matches(h, value)['items'] if row['id'] == item['id'])
    assert shown['as_written'] == shown['matched']['label'] == label
    assert written not in json.dumps(matches(h, value))
    with transaction(h.app.state.engine) as db:
        assert written in json.dumps(db.get(m.ScoreCheckImportBatch, value['id']).gaps)


def test_a_returned_rota_names_a_former_reviewer_by_the_label(h):
    gone = h.seed['people'][1]
    identity(h, 'former_reviewer', ['approver'], person=gone)
    workspace = h.lifecycle(h.shift(h.workspace('Synthetic returned rota'))['workspace'], 'submit')['workspace']
    returned = h.lifecycle(workspace, 'reopen', 'former_reviewer')['workspace']
    recorded = returned['return_note']['by_name']
    assert recorded == 'Fictional former_reviewer'
    label = leave(h, gone)
    note = h.detail(returned)['workspace']['return_note']
    assert note == {**returned['return_note'], 'by_name': label}
    listed = next(row for row in h.get('coordinator', '/api/workspaces')['workspaces'] if row['id'] == workspace['id'])
    assert listed['return_note'] == note
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, workspace['id']).return_note['by_name'] == recorded


def queries(h, path):
    """The answer of one read, and how many queries it took."""
    statements, client = [], h.client('coordinator')
    listen = lambda *values: statements.append(values[2])  # noqa: E731
    event.listen(h.app.state.engine, 'before_cursor_execute', listen)
    try:
        reply = client.get(path)
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', listen)
    assert reply.status_code == 200, reply.text
    return reply.json(), len(statements)


def returned_by(h):
    """Return notes by two reviewers who left, by a colleague and by an account of nobody, and the name each one shows now."""
    gone, stays = h.seed['people'][1:3], h.seed['people'][0]
    accounts = [identity(h, f'reviewer_{index}', ['approver'], person=pid) for index, pid in enumerate((None, gone[0], stays, gone[1]))]
    labels = [leave(h, pid) for pid in gone]
    return [({'by': account, 'by_name': f'{EARLIER} {index}', 'reason': f'{EARLIER} typed this'}, label or f'{EARLIER} {index}')
            for index, (account, label) in enumerate(zip(accounts, (None, labels[0], None, labels[1])))]


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_returned_changes_take_no_query_each(request, backend):
    h = request.getfixturevalue(backend)
    workspace = h.shift(h.workspace(), people=h.seed['people'][:1])['workspace']
    publication = h.publish(workspace)['publication_id']
    change(h, publication, h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts'][0])
    notes, counts = returned_by(h), {}
    for size in (1, 20):
        expected = [notes[index % 4] for index in range(1, size + 1)]
        with transaction(h.app.state.engine, write=True) as db:
            row = db.scalar(select(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == publication))
            row.changes = [{**row.changes[0], 'id': f'change-{index}', 'return_note': note} for index, (note, _) in enumerate(expected)]
        reply, counts[size] = queries(h, f'/api/publications/{publication}/pending-changes')
        assert [row['returned'] for row in reply['changes']] == [{**note, 'by_name': name} for note, name in expected]
    assert counts[1] == counts[20], counts


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_returned_rotas_take_no_query_each(request, backend):
    h = request.getfixturevalue(backend)
    rotas = [h.workspace(f'Synthetic rota {index}')['id'] for index in range(20)]
    notes, counts = returned_by(h), {}
    for size in (1, 20):
        expected = {rota: notes[index % 4] for index, rota in enumerate(rotas[:size], 1)}
        with transaction(h.app.state.engine, write=True) as db:
            for rota, (note, _) in expected.items():
                db.get(m.Workspace, rota).return_note = note
        reply, counts[size] = queries(h, '/api/workspaces')
        shown = {row['id']: row['return_note'] for row in reply['workspaces']}
        assert shown == {rota: {**expected[rota][0], 'by_name': expected[rota][1]} if rota in expected else None for rota in rotas}
    assert counts[1] == counts[20], counts


def test_the_people_list_leaves_out_imported_names_of_a_former_person(h):
    gone, stays = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        for ident, alias in ((gone, EARLIER), (stays, 'Synthetic Kept alias')):
            db.add(m.SourceMapping(department_id=h.seed['department_id'], source_name='Synthetic source', source_key='alias:' + alias,
                                   target_kind='people', target_id=ident))
    path = '/api/catalogues?include=people&people_scope=department'
    aliases = lambda: {row['id']: row['aliases'] for row in h.get('admin', path)['people']}  # noqa: E731
    assert aliases()[gone] == [EARLIER]
    leave(h, gone)
    shown = aliases()
    assert shown[gone] == [] and shown[stays] == ['Synthetic Kept alias']


def test_the_history_of_a_day_and_of_a_session_shows_the_label(h):
    gone = h.seed['people'][0]
    person(h, gone, display_name=EARLIER)
    workspace = h.shift(h.workspace(), people=[gone])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    h.command('coordinator', 'shift.update', {'workspace_id': workspace['id'], 'shift_id': shift['id'], 'participants': [],
        'attributes': shift['attributes'], **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end')}},
        revision=workspace['revision'])
    paths = [f"/api/workspaces/{workspace['id']}/{part}/history" for part in ('days/2026-10-04', 'shifts/' + shift['id'])]
    changes = lambda: [h.get('coordinator', path)['entries'][0]['changes'] for path in paths]  # noqa: E731
    assert changes() == [['Removed ' + EARLIER]] * 2
    label = leave(h, gone)
    assert changes() == [['Removed ' + label]] * 2
    assert not said([h.get('coordinator', path) for path in paths])
