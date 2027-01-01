"""An edit is announced by the sessions it changed, to those who may read its rota; an open page reads those alone, and
then holds what a fresh read of its days holds."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api import live
from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services import workspace_access
from apps.api.services.planning import check_name
from apps.worker.main import process_one
from packages.contracts import schemas as s
from . import governance_support
from .test_be18_command_latency import worker_up
from .test_browser import live_server  # noqa: F401
from .test_event_stream_continues import on_streams, told
from .test_event_stream_keep_cursor import _job
from .test_home import identity
from .test_live_change_audience import EVERY_DATABASE, Reader, set_access
from .test_live_scopes import _workspace_edit_result, history  # noqa: F401
from .test_series_overlap_api import candidate, reviewed
from .test_session_edit_preview_currency import SHIFT_FIELDS

WEEK = 'start=2026-10-04&end=2026-10-11'
OUTLINE = ('workspace', 'health', 'summary', 'current_input_revision', 'current_availability_revision', 'current_fingerprint',
           'review_items', 'can_redo')


def seats(session, people=None):
    known = [{key: seat[key] for key in s.ParticipantInput.model_fields if key in seat} for seat in session['participants']]
    return known if people is None else [{'person_id': person, 'start': session['start'], 'end': session['end']} for person in people]


def update(rota, session, **changed):
    return 'shift.update', {'workspace_id': rota, 'shift_id': session['id'], **{key: session[key] for key in SHIFT_FIELDS},
                            'participants': seats(session), **changed}, None


@EVERY_DATABASE
@pytest.mark.parametrize('visibility', ['shared', 'private'])
def test_the_live_message_follows_the_rights_of_the_rotas_page(live_server, h, visibility):
    """Every role: who is told more than that the rota changed is exactly who may open it."""
    roles = [role for role in s.DEPARTMENT_MEMBER_ROLES if role != s.INSTALLATION_ADMIN_ROLE]
    for role in (*roles, s.BILLING_ROLE):
        identity(h, 'only_' + role, [role])
    rota = h.shift(h.workspace('Synthetic plan'))['workspace']
    [session] = h.detail(rota)['shifts']
    if visibility == 'private':
        with transaction(h.app.state.engine, write=True) as db:
            set_access(h, db, rota['id'], 'private')
    for path in ('/api/events', f"/api/workspaces/{rota['id']}/parts?part=edit&{WEEK}&shift_id={session['id']}"):
        assert h.client('only_' + s.BILLING_ROLE).get(path).status_code == 403
    readers = {role: Reader(live_server, 'only_' + role) for role in roles}
    owner = Reader(live_server, 'coordinator')
    owner.saves(*update(rota['id'], session, participants=seats(session, h.seed['people'][:2])), rota['revision'])
    told, opens = {}, {}
    for role, reader in readers.items():
        change = reader.next(rota['id'])
        told[role] = change.keys() > {'scope', 'id'}
        opens[role] = reader.client.get(f"/api/workspaces/{rota['id']}/parts?part=shifts&{WEEK}").status_code == 200
        assert opens[role] == (reader.client.get(f"/api/workspaces/{rota['id']}?view=compact").status_code == 200), role
        assert told[role] or change == {'scope': 'workspace', 'id': rota['id']}, role
        asked = reader.client.get(f"/api/workspaces/{rota['id']}/parts?part=edit&{WEEK}&shift_id={session['id']}")
        assert (asked.status_code == 200) == opens[role], role
    assert told == opens
    assert any(opens.values()) == (visibility == 'shared') and not opens['staff']


@EVERY_DATABASE
def test_a_message_older_than_a_change_of_access_says_no_more(h):
    """Rights are asked for when a message is read, not when it was written, and again by the read it leads to."""
    identity(h, 'second', ['coordinator'])
    rota = h.shift(h.workspace('Synthetic plan'))['workspace']
    small = f"/api/workspaces/{rota['id']}/parts?part=edit&{WEEK}&shift_id={h.detail(rota)['shifts'][0]['id']}"
    change = {'scope': 'workspace', 'id': rota['id'], 'edit': {'base_revision': 1, 'revision': 2, 'base_check': 'old', 'check': 'new', 'shift_ids': [str(uuid4())]}}
    other = {'scope': 'inbox', 'id': None}

    def heard():
        with transaction(h.app.state.engine) as db:
            actor = authenticate(db, h.client('second').cookies.get('rota_session'), settings=h.settings)
            return workspace_access.readable_changes(db, actor, [change, other], live.ROTA_FIELDS)
    assert heard() == [change, other]
    assert len(h.get('second', small)['items']) == 1
    with transaction(h.app.state.engine, write=True) as db:
        set_access(h, db, rota['id'], 'private')
    assert heard() == [{'scope': 'workspace', 'id': rota['id']}, other]
    assert h.client('second').get(small).status_code == h.client('second').get(f"/api/workspaces/{rota['id']}?view=compact").status_code == 404


@EVERY_DATABASE
def test_a_stream_that_goes_on_from_before_a_change_of_access_names_no_sessions(h, monkeypatch):
    """The page's position is from before, and the edit it is told of too: what it may read counts now."""
    identity(h, 'second', ['coordinator'])
    rota, job = h.workspace('Synthetic plan'), _job(h, h.workspace('Another plan'))  # a planner's stream goes on where it follows a check
    edit = {'base_revision': 1, 'revision': 2, 'base_check': 'old', 'check': 'new', 'shift_ids': [str(uuid4())]}
    bare = {'scope': 'workspace', 'id': rota['id']}

    async def scenario(streams):
        since = (await streams.first(who='second'))[0]['cursor']
        live.changed(h.seed['department_id'], **bare, shared=True, edit=edit)
        await told()
        assert (await streams.first(since, [job], 'second'))[0]['changes'] == [{**bare, 'edit': edit}]
        assert (await streams.first(since, [job], 'coordinator'))[0]['changes'] is None  # somebody else's position
        with transaction(h.app.state.engine, write=True) as db:
            set_access(h, db, rota['id'], 'private')
        assert (await streams.first(since, [job], 'second'))[0]['changes'] == [bare]
    on_streams(h, monkeypatch, scenario)


@EVERY_DATABASE
def test_a_planner_of_another_department_reads_and_hears_nothing_of_an_edit(h):
    governance_support.identity(h, 'elsewhere', ['coordinator'], department=governance_support.second_department(h))
    rota = h.shift(h.workspace('Synthetic plan'))['workspace']
    session = h.detail(rota)['shifts'][0]['id']
    path = f"/api/workspaces/{rota['id']}"
    for asked in (f'{path}/parts?part=edit&{WEEK}&shift_id={session}', f'{path}?view=compact'):
        assert h.client('elsewhere').get(asked).status_code == 404, asked
    change = {'scope': 'workspace', 'id': rota['id'], 'edit': {'base_revision': 1, 'revision': 2, 'base_check': 'old', 'check': 'new', 'shift_ids': [session]}}
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, h.client('elsewhere').cookies.get('rota_session'), settings=h.settings)
        assert workspace_access.readable_changes(db, actor, [change], live.ROTA_FIELDS) == [{'scope': 'workspace', 'id': rota['id']}]


@EVERY_DATABASE
def test_a_session_of_another_rota_reads_like_one_that_does_not_exist(h):
    """Of the same department, one that the reader may open and one that they may not. (Other departments and
    organisations: test_foreign_ids_read_sweep.py.)"""
    identity(h, 'second', ['coordinator'])
    rota, shared, private = (h.shift(h.workspace(name))['workspace'] for name in ('Synthetic plan', 'Another plan', 'Private plan'))
    theirs = [h.detail(row)['shifts'][0]['id'] for row in (shared, private)]
    with transaction(h.app.state.engine, write=True) as db:
        set_access(h, db, private['id'], 'private')

    def asked(workspace, session):
        reply = h.client('second').get(f"/api/workspaces/{workspace}/parts?part=edit&{WEEK}&shift_id={session}")
        body = reply.json()
        return reply.status_code, body['error']['code'] if 'error' in body else json.loads(json.dumps(body).replace(session, 'the id'))
    status, unknown = asked(rota['id'], str(uuid4()))
    assert status == 200 and unknown['items'] == [] and unknown['shift_ids'] == ['the id']
    for session in theirs:
        assert asked(rota['id'], session) == (200, unknown)
    assert asked(private['id'], theirs[1]) == asked(str(uuid4()), theirs[1]) == (404, 'NOT_FOUND')


def named(count, base=4, revision=5):
    rota, result = _workspace_edit_result(base=base, revision=revision)
    result['delta']['shifts'] = [{'id': str(uuid4()), 'participants': [{'person_id': 'synthetic'}]} for _ in range(count - 1)]
    return rota, result, live.command_changes('shift.update', {'workspace_id': rota}, result)[0]


def test_an_edit_names_its_sessions_up_to_the_limit():
    rota, result, change = named(s.LIVE_EDIT_SESSIONS)
    ids = {row['id'] for row in result['delta']['shifts']} | {*result['delta']['findings']['shift_ids']}
    assert change == {'scope': 'workspace', 'id': rota, 'edit': {'base_revision': 4, 'revision': 5, 'base_check': 'old', 'check': 'new', 'shift_ids': sorted(ids)}}
    assert named(s.LIVE_EDIT_SESSIONS + 1)[2].keys() == {'scope', 'id'}


@pytest.mark.parametrize('unknown', [{'findings': None}, {'coverage': None}, {'stale': True}, {'removed_assignment_ids': ['gone']}, {'revision': 6},
                                     {'base_check': None}, {'check': None}])
def test_an_edit_whose_effects_are_not_all_known_names_no_sessions(unknown):
    """The page then reads its days as a whole."""
    rota, result, _ = named(2)
    result['delta'].update(unknown)
    assert live.command_changes('shift.update', {'workspace_id': rota}, result)[0].keys() == {'scope', 'id'}


def test_an_amendment_names_no_sessions():
    rota, result, _ = named(2)
    result['workspace']['base_publication_id'] = str(uuid4())
    assert live.command_changes('shift.update', {'workspace_id': rota}, result)[0].keys() == {'scope', 'id'}


def test_the_longest_message_that_names_sessions_fits_a_notice():
    rota, _, change = named(s.LIVE_EDIT_SESSIONS)
    calls = []
    db = SimpleNamespace(info={}, bind=SimpleNamespace(dialect=SimpleNamespace(name='postgresql')),
                         execute=lambda sql, params: calls.append(params['payload']),
                         get=lambda _model, ident: SimpleNamespace(id=ident, department_id='department', access_version_id=None, access_version=None))
    live.signal(db, 'department', **change, command='k' * 128, writer_id=str(uuid4()))
    assert len(json.loads(calls[0])['edit']['shift_ids']) == s.LIVE_EDIT_SESSIONS and len(calls[0]) < 7890


def test_edits_in_a_row_are_named_as_one(history):  # noqa: F811
    first, second, third = (str(uuid4()) for _ in range(3))

    def edit(base, *ids, **checks):
        return {'scope': 'workspace', 'id': 'rota', 'shared': True, 'edit': {'base_revision': base, 'revision': base + 1, 'base_check': f'check {base}',
                                                                             'check': f'check {base + 1}', 'shift_ids': sorted(ids), **checks}}

    def heard(*changes):
        seen = history.version('department')
        for change in changes:
            history._bump('department', change)
        [change] = live.changes_for_reader(history.changes_since('department', seen), 'reader')
        return change.get('edit')
    writers = [{'command': f'synthetic-key-0000{n}', 'writer_id': f'writer-{n}'} for n in (1, 2)]
    assert heard({**edit(4, first, second), **writers[0]}, {**edit(5, second, third), **writers[1]}) == {
        'base_revision': 4, 'revision': 6, 'base_check': 'check 4', 'check': 'check 6', 'shift_ids': sorted([first, second, third])}
    after_a_check = edit(5, second, base_check='a check that ended between them')
    assert heard(edit(4, first), after_a_check) == after_a_check['edit']  # it changed more than the two name
    assert heard(edit(4, first), edit(6, second)) == edit(6, second)['edit']  # one was missed: it does not say so of itself
    assert heard(edit(4, first), {'scope': 'workspace', 'id': 'rota'}) is None
    many = [str(uuid4()) for _ in range(s.LIVE_EDIT_SESSIONS)]
    assert heard(edit(4, *many), edit(5, first)) is None


def related(finding):
    """As the page tells them apart (edit_delta.ts relatedSessions), for findings without shortened ones inside."""
    assert not (finding.get('detail') or {}).get('derived_findings')
    return {*((finding.get('detail') or {}).get('affected_shift_ids') or ()), *([finding['shift_id']] if finding.get('shift_id') else ())}


class Week:
    """A colleague's open week: read once, then only what each edit names."""
    def __init__(self, h, rota):
        self.h, self.path = h, f"/api/workspaces/{rota['id']}"
        self.held = self.fresh()

    def fresh(self):
        shifts, checks = (self.h.get('second', f'{self.path}/parts?part={part}&{WEEK}') for part in ('shifts', 'validation'))
        assert not shifts['has_more'] and not checks['has_more'] and not checks['coverage_has_more']
        outline = self.h.get('second', self.path + '?view=compact')
        assert shifts['revision'] == checks['revision'] == outline['workspace']['revision']
        return {'sessions': {row['id']: row for row in shifts['items']}, 'findings': checks['items'], 'coverage': checks['coverage'],
                'wishes': shifts['wishes'], **{key: outline[key] for key in OUTLINE}}

    def hears(self, edit):
        ids = {*edit['shift_ids']}
        ids |= {ident for ident, row in self.held['sessions'].items()
                if any(conflict['other_shift_id'] in ids for conflict in row.get('double_booking_conflicts', ()))}
        assert self.held['workspace']['revision'] == edit['base_revision']
        page = self.h.get('second', f'{self.path}/parts?part=edit&{WEEK}' + ''.join(f'&shift_id={ident}' for ident in sorted(ids)))
        # What the page asks for before it puts the answer in (edit_delta.ts): both rest on the checks the edit names.
        assert [check_name(part['workspace']['validation']) for part in (self.held, page['detail'])] == [edit['base_check'], edit['check']]
        spoken = {*page['shift_ids']}
        assert spoken >= ids and page['revision'] == edit['revision']
        self.held = {
            'sessions': {**{ident: row for ident, row in self.held['sessions'].items() if ident not in spoken}, **{row['id']: row for row in page['items']}},
            'findings': [row for row in self.held['findings'] if related(row) and not related(row) & spoken] + page['findings'],
            'coverage': [row for row in self.held['coverage'] if row['shift_id'] not in spoken] + page['coverage'],
            'wishes': page['wishes'], **{key: page['detail'][key] for key in OUTLINE}}
        return page

    def shows_a_fresh_read(self, what):
        order = lambda rows: sorted(json.dumps(row, sort_keys=True) for row in rows)
        fresh = self.fresh()
        for key in fresh:
            held, now = self.held[key], fresh[key]
            assert (order(held) == order(now)) if key in {'findings', 'coverage'} else held == now, (what, key)


def editing(h, monkeypatch, rota):
    """The week a colleague has open, and what makes an edit there: the page follows, and must then show a fresh read."""
    announced, make = [], live._change

    def keep(*args, **fields):
        announced.append(make(*args, **fields))
        return announced[-1]
    monkeypatch.setattr(live, '_change', keep)
    week = Week(h, rota)

    def edits(what, kind, payload, target=None):
        announced.clear()
        reply = h.command('coordinator', kind, payload, target, week.held['workspace']['revision'], hydrate_validation=False)
        told = [change['edit'] for change in announced if change and change['scope'] == 'workspace' and change.get('edit')]
        assert told and told == told[:1] * len(told), what  # SQLite builds the same change again after the commit
        assert told[0]['revision'] == reply['workspace']['revision']
        page = week.hears(told[0])
        week.shows_a_fresh_read(what)
        return page
    return week, edits


@EVERY_DATABASE
@pytest.mark.parametrize('leave, worker', [('none', False), ('type', False), ('details', False), ('type', True)])
def test_a_week_with_only_the_named_sessions_read_again_is_a_fresh_week(h, monkeypatch, leave, worker):
    """Somebody is added, moved beside another duty, taken away, and it is undone: each time as the page would do it. While a
    worker runs, a change of people alone leaves the check to it."""
    identity(h, 'second', ['auditor'])
    first, second, _ = h.seed['people']
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, severity='advisory')
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).leave_reason_display = leave
    h.command('coordinator', 'availability.record', {'person_id': second, 'kind': 'recorded_leave', 'private_reason': 'Synthetic note',
                                                     'start': '2026-10-08T00:00:00+02:00', 'end': '2026-10-09T00:00:00+02:00'})
    rota = h.workspace('Synthetic plan')
    for day, people in ((5, [first]), (6, []), (7, [first]), (8, [])):
        rota = h.shift(rota, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00', people=people)['workspace']
    if worker:
        worker_up(h)
    week, edits = editing(h, monkeypatch, rota)
    by_day = lambda day: next(row for row in week.held['sessions'].values() if row['start'].startswith(f'2026-10-0{day}'))
    page = edits('added', *update(rota['id'], by_day(6), participants=seats(by_day(6), [first])))
    assert len(page['items']) < len(week.held['sessions']), 'every session was read again: this test would prove nothing'
    assert (page['detail']['workspace']['validation'].get('scope') == 'command_changes') == worker
    beside = {'start': '2026-10-05T14:00:00+02:00', 'end': '2026-10-05T18:00:00+02:00'}
    edits('moved', *update(rota['id'], by_day(6), **beside, participants=[{'person_id': first, **beside}]))
    edits('undone', 'workspace.undo', {'reason': 'Synthetic'}, rota['id'])
    edits('taken away', *update(rota['id'], by_day(7), participants=[]))
    edits('cancelled', 'shift.action', {'workspace_id': rota['id'], 'shift_ids': [by_day(8)['id']], 'action': 'cancel', 'reason': 'Synthetic'})


@EVERY_DATABASE
@pytest.mark.parametrize('steps', [('edit', 'edit'), ('edit', 'edit', 'edit'), ('edit', 'check', 'edit'), ('edit', 'check', 'edit', 'edit')], ids='-'.join)
def test_the_outline_after_edits_in_a_row_is_the_one_a_fresh_read_gives(h, steps):
    """While their check is pending the rota keeps the last score on display, in the small read too. An edit saved with a reason
    leaves nothing of its own in the pending check: after the next one the kept display is still that of the revision before."""
    identity(h, 'second', ['auditor'])
    first, second, third = h.seed['people']
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, severity='advisory')
    rota = h.workspace('Synthetic plan')
    for day, people in ((5, [first]), (6, []), (7, [])):
        rota = h.shift(rota, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00', people=people)['workspace']
    path, people = f"/api/workspaces/{rota['id']}", iter([[second], [third], [first]])
    worker_up(h)
    for step in steps:
        if step == 'check':
            while process_one(h.app.state.engine):
                pass
            continue
        session = next(row for row in h.detail(rota)['shifts'] if row['start'].startswith('2026-10-07'))
        h.command('coordinator', *update(rota['id'], session, participants=seats(session, next(people)), override_reason='Synthetic reason'),
                  h.detail(rota)['workspace']['revision'], hydrate_validation=False)
        small = h.get('second', f"{path}/parts?part=edit&{WEEK}&shift_id={session['id']}")['detail']
        fresh = h.get('second', path + '?view=compact')
        assert small['workspace']['validation']['scope'] == 'command_changes', 'no check is pending: this test would prove nothing'
        assert fresh['health']['summary']['fix_list']['summary']['uncapped_score'] is not None, 'no score is on display: this test would prove nothing'
        for part in OUTLINE:
            assert small[part] == fresh[part], part


@EVERY_DATABASE
def test_the_other_session_of_a_double_booking_is_read_again_too(h, monkeypatch):
    identity(h, 'second', ['auditor'])
    source = reviewed(h, candidate(h))
    rota = h.workspace('Synthetic plan')
    rota = h.command('coordinator', 'series.expand', {'workspace_id': rota['id'], 'series_id': source['id']}, revision=rota['revision'])['workspace']
    rota = h.shift(rota, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', service=1)['workspace']
    week, edits = editing(h, monkeypatch, rota)
    double = lambda: {ident for ident, row in week.held['sessions'].items() if row.get('double_booking_conflicts')}
    both = double()
    assert len(both) == 2
    repeated = next(ident for ident in both if week.held['sessions'][ident]['series_id'])
    edits('cancelled', 'shift.action', {'workspace_id': rota['id'], 'shift_ids': [repeated], 'action': 'cancel', 'reason': 'Synthetic'})
    assert not double()
    edits('undone', 'workspace.undo', {'reason': 'Synthetic'}, rota['id'])
    assert double() == both


@EVERY_DATABASE
def test_the_small_read_asks_for_sessions_and_keeps_its_bounds(h):
    rota = h.shift(h.workspace())['workspace']
    path = f"/api/workspaces/{rota['id']}/parts?part=edit"
    gone = str(uuid4())
    page = h.get('coordinator', f'{path}&{WEEK}&shift_id={gone}')
    assert (page['items'], page['shift_ids'], page['coverage']) == ([], [gone], [])  # named, and no longer there
    assert page['detail']['workspace']['revision'] == rota['revision']
    h.get('coordinator', f'{path}&{WEEK}', status=422)
    h.get('coordinator', f'{path}&start=2026-10-04&end=2027-10-04&shift_id={gone}', status=422)
    h.get('coordinator', f'{path}&{WEEK}' + f'&shift_id={gone}' * (2 * s.LIVE_EDIT_SESSIONS + 1), status=422)
