"""The role a duty is shown with comes from rank and skill, whoever placed the person; an issued rota keeps its own (#5418)."""
import csv
import io
import re

import pytest
from sqlalchemy import event, func, select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.reports import assignments_csv
from .conftest import TEST_ZONE
from .governance_support import identity
from .test_schedule_export import download, published_source
from .test_todays_lists_stored import WEEKS

both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
WINDOW = '?start=2026-10-04&end=2026-10-18'


@pytest.fixture
def printable(monkeypatch, tmp_path):
    """The print view names its style file by the built web client; these tests need no build."""
    from apps.api import main
    (tmp_path / 'index.html').write_text('<script type="module" src="/assets/' + 'a' * 64 + '/app.js"></script>', encoding='utf-8')
    monkeypatch.setattr(main, 'WEB', tmp_path)


def filled(h, **seat):
    """Two weeks by hand, nobody's role chosen unless `seat` says so: a trainee, a supervisor and somebody who is neither."""
    supervisor = h.seed['people'][1]
    trainee, other = (h.configure('people', {'display_name': name})['record']['id'] for name in ('Synthetic trainee', 'Synthetic colleague'))
    for person in (trainee, other):
        h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
        h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']
    member = h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank['id'], 'starts_on': '2020-01-01'})['record']
    duty = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 3, 'maximum': 3}], 'maximum_duration_minutes': 960, 'supervision': {
            'trainee_category_ids': [rank['id']], 'require_pairing': True, 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': None}}})['record']
    rota = h.workspace('Synthetic two weeks', '2026-10-04', '2026-10-18')
    for start, end in WEEKS:
        rota = h.shift(rota, start, end, typ=duty['id'], people=[{'start': start, 'end': end, **row} for row in (
            {'person_id': supervisor}, {'person_id': other}, {'person_id': trainee, 'supervisor_person_id': supervisor, **seat})])['workspace']
    return rota, {supervisor: 'supervisor', other: 'staff', trainee: 'trainee'}, member


def ends(h, member):
    h.command('coordinator', 'membership.end', {'ends_on': '2026-10-04', 'reason': 'Synthetic end of training'}, member['id'], member['revision'])


def shown(shifts):
    """What each screen reads: the label, or the stored role where a rota has none."""
    return [{p['person_id']: p.get('role_on_duty') or p['participation'] for p in shift['participants']} for shift in shifts]


def schedule(h, role='coordinator'):
    return h.get(role, '/api/schedule/sessions' + WINDOW)['shifts']


@both
def test_a_duty_filled_by_hand_shows_the_role_by_rank_and_skill_and_stores_none(h):
    rota, roles, member = filled(h)
    now = h.detail(rota)
    assert shown(now['shifts']) == [roles, roles]
    assert {p['participation'] for shift in now['shifts'] for p in shift['participants']} == {'staff'}
    page = h.get('coordinator', f"/api/workspaces/{rota['id']}/parts{WINDOW}&part=shifts")
    assert shown(page['items']) == [roles, roles]
    ends(h, member)
    trainee = next(person for person, role in roles.items() if role == 'trainee')
    assert shown(h.detail(rota)['shifts']) == [{**roles, trainee: 'staff'}] * 2


def test_a_role_that_was_chosen_is_the_one_shown(h):
    rota, roles, member = filled(h, participation='trainee')
    ends(h, member)
    assert shown(h.detail(rota)['shifts']) == [roles, roles]


@both
def test_a_published_rota_keeps_the_roles_it_was_issued_with(h):
    rota, roles, member = filled(h)
    published = h.publish(rota)
    ends(h, member)
    issued = h.get('coordinator', '/api/publications/' + published['publication_id'])
    for shifts in (schedule(h), h.detail(rota)['shifts'], issued['snapshot']['shifts']):
        assert shown(shifts) == [roles, roles]
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.Assignment.participation)))
        assert set(rows) == {'staff'}  # the place itself keeps none
        [change] = db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == rota['id']).limit(1))
        assert 'role_on_duty' not in str(change.before_snapshot)
        text = assignments_csv(db.get(m.Publication, published['publication_id']).snapshot, published['publication_id'], 1)
    file = csv.DictReader(io.StringIO(text.lstrip('\ufeff')))
    assert sorted(row['participation'] for row in file) == sorted([*roles.values()] * 2)


def issued(h, state):
    """A rota issued with its roles, in force or replaced by a later one; after that the rank of the trainee ends."""
    rota, roles, member = filled(h)
    published = h.publish(rota)['publication_id']
    if state == 'superseded':
        h.publish(h.workspace('Synthetic amendment', '2026-10-04', '2026-10-18', base=published))
    ends(h, member)
    now = h.detail(rota)['workspace']
    assert now['status'] == state
    return now, roles


@both
@pytest.mark.parametrize('state', ['published', 'superseded'])
def test_the_calendar_of_an_issued_rota_names_the_roles_it_was_issued_with(h, state):
    rota, roles = issued(h, state)
    read = h.get('coordinator', f"/api/calendar{WINDOW}&workspace_id={rota['id']}")
    duties = [event for event in read['events'] if event['kind'] == 'duty' and event['source_id'] == rota['id']]
    assert sorted((event['person_id'], event.get('role_on_duty') or event['participation']) for event in duties) == sorted([*roles.items()] * 2)
    assert [(session['supervisor_count'], session['trainee_count']) for session in read['sessions'] if session['source_id'] == rota['id']] == [(1, 1)] * 2


@both
@pytest.mark.parametrize('state', ['published', 'superseded'])
def test_why_on_an_issued_rota_names_the_roles_it_was_issued_with(h, state):
    rota, roles = issued(h, state)
    sessions = h.client('coordinator').post('/api/planner/why', json={
        'workspace_id': rota['id'], 'expected_revision': rota['revision'], 'shift_ids': [shift['id'] for shift in h.detail(rota)['shifts']]})
    assert sessions.status_code == 200, sessions.text
    assert [{row['person_id']: row['participation'] for row in session['rows'] if row['group'] == 'assigned'}
            for session in sessions.json()['sessions']] == [roles, roles]


def test_an_old_duty_without_its_type_or_its_people_is_read_all_the_same(monkeypatch):
    from types import SimpleNamespace
    from apps.api.services import people
    from packages.domain.supervision_teams import with_duty_ranks
    at = {'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T16:00:00+02:00'}
    data = {'organisation': {'timezone': TEST_ZONE}, 'types': {None: {'department_id': 'd'}}, 'capabilities': {}, 'grants': [],
            'categories': {'first': {'id': 'first', 'name': 'first', 'starts_on': '2020-01-01', 'ends_on': None}},
            'memberships': [{'id': 'a', 'person_id': 'p', 'department_id': 'd', 'category_id': 'first', 'starts_on': '2020-01-01', 'ends_on': None}]}
    [duty] = with_duty_ranks(data, [{'id': 's', 'workspace_id': 'w', 'service_ids': [], **at, 'participants': [{'id': 'x', 'person_id': 'p', 'participation': 'staff', **at}],
        'type_snapshot': {'definition': {'supervision': {'trainee_category_ids': ['first'], 'capability_id': 'skill'}}}}])
    assert [(p['rank'], p['role_on_duty']) for p in duty['participants']] == [('first', 'trainee')]
    monkeypatch.setattr(people, '_issued_roles_cache', {})
    rows = [('issued', [{'id': 'without people'}, {'id': 'none', 'participants': None}, {'id': 's', 'participants': duty['participants']}])]
    assert people.issued_roles(SimpleNamespace(execute=lambda _: rows), {'issued'}) == {'issued': {'x': 'trainee'}}


def test_a_rota_issued_before_roles_were_kept_shows_the_stored_ones_and_a_change_of_one_duty_tells_nobody_else(h, monkeypatch):
    from packages.domain import supervision_teams
    rota, roles, _ = filled(h, participation='trainee')
    label = supervision_teams.with_duty_ranks
    with monkeypatch.context() as earlier:
        earlier.setattr(supervision_teams, 'with_duty_ranks', lambda *args, **options: [
            {**shift, 'participants': [{key: value for key, value in p.items() if key != 'role_on_duty'} for p in shift['participants']]}
            for shift in label(*args, **options)])
        published = h.publish(rota)
    supervisor, other, trainee = roles
    stored = {supervisor: 'staff', other: 'staff', trainee: 'trainee'}
    assert shown(schedule(h)) == [stored, stored]
    amendment = h.workspace('Synthetic amendment', '2026-10-04', '2026-10-18', base=published['publication_id'])
    first = h.detail(amendment)['shifts'][0]
    keep = ('person_id', 'start', 'end', 'participation', 'overtime', 'supervisor_person_id', 'team_lead', 'segments', 'fixed')
    amendment = h.command('coordinator', 'shift.update', {'workspace_id': amendment['id'], 'shift_id': first['id'],
        **{key: first[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
        'participants': [{**{key: p[key] for key in keep}, **({'overtime': True} if p['person_id'] == other else {})}
                         for p in first['participants']]}, revision=amendment['revision'])['workspace']
    done = h.publish(amendment)
    assert shown(schedule(h)) == [roles, roles]  # no mark is lost, and whoever had none has it from now on
    with transaction(h.app.state.engine) as db:
        [told] = db.scalars(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + done['publication_id']))
        assert set(told.payload['person_changes']) == {other}


def test_the_same_publish_sent_twice_has_one_answer_after_a_rank_ended(h):
    rota, roles, member = filled(h)
    rota = h.lifecycle(h.lifecycle(rota, 'submit')['workspace'], 'approve', 'approver')['workspace']
    once, again = {}, {}
    for answer in (once, again):
        answer.update(h.command('coordinator', 'workspace.publish', {'reason': 'Synthetic publication'}, rota['id'], rota['revision'],
                                key='synthetic-publish-0001', hydrate_validation=False))
        if answer is once:
            ends(h, member)
    assert again == once
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Publication)) == 1
        assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.event_key == 'publication:' + once['publication_id'])) == 1
    assert shown(schedule(h)) == [roles, roles]


# What release 0.1.0 wrote for each place of a published rota: its columns, the rank label, and no role label.
PLACE_0_1_0 = ('id', 'revision', 'created_at', 'shift_id', 'person_id', 'start', 'end', 'participation', 'overtime', 'fixed', 'source', 'source_run_id',
               'source_actor_id', 'source_at', 'override_reason', 'supervisor_person_id', 'team_lead', 'segments', 'rank')


@both
@pytest.mark.parametrize('stored', [None, {}, {'participation': None}, {'participation': 'observer'}, {'participation': 'observer', 'role_on_duty': 'observer'}],
                         ids=['release 0.1.0', 'none', 'empty', 'unknown', 'unknown label'])
def test_a_rota_issued_without_roles_or_with_unknown_ones_opens_everywhere_and_shows_none(h, printable, monkeypatch, stored):
    """What was issued is never rewritten: its places can lack what this version writes.

    No release stored an unknown role (the database refuses it). The working hours refuse such a rota, as they did before."""
    from packages.domain import supervision_teams
    rota, roles, _ = filled(h)
    label = supervision_teams.with_duty_ranks
    with monkeypatch.context() as earlier:
        earlier.setattr(supervision_teams, 'with_duty_ranks', lambda *args, **options: [
            {**shift, 'participants': [
                {key: p[key] for key in PLACE_0_1_0 if key in p} if stored is None else
                {**{key: value for key, value in p.items() if key not in ('role_on_duty', 'participation')}, **stored}
                for p in shift['participants']]} for shift in label(*args, **options)])
        published = h.publish(rota)['publication_id']
    with transaction(h.app.state.engine) as db:
        seats = [p for shift in db.get(m.Publication, published).snapshot['shifts'] for p in shift['participants']]
        assert len(seats) == 6 and all({key: p[key] for key in ('role_on_duty', 'participation') if key in p} == (
            {'participation': 'staff'} if stored is None else stored) for p in seats)
    read = h.client('coordinator')
    calendar = read.get('/api/calendar' + WINDOW)
    pages = [calendar, *(read.get(path) for path in ('/api/schedule/sessions' + WINDOW, f"/api/workspaces/{rota['id']}",
        f"/api/workspaces/{rota['id']}/parts{WINDOW}&part=shifts", '/api/publications/' + published,
        f'/api/reports/{published}?format=print'))]
    if (stored or {}).get('participation') != 'observer':
        pages += [read.get(f'/api/reports/{published}?format={kind}') for kind in ('json', 'assignments', 'csv', 'ics&person_id=' + next(iter(roles)))]
    source = published_source(h, published)
    pages += [download(h, 'coordinator', source, format=kind, grouping=grouping) for kind, grouping in (('csv', 'person'), ('xlsx', None))]
    assert [(page.request.url.path, page.status_code, page.text[:200]) for page in pages if page.status_code != 200] == []
    duties = [event for event in calendar.json()['events'] if event['kind'] == 'duty']
    assert duties and not [event for event in duties if event.get('role_on_duty')]
    for shifts in (pages[1].json()['shifts'], pages[4].json()['snapshot']['shifts']):
        assert {supervision_teams.shown_role(p) for shift in shifts for p in shift['participants']} == {'staff'}


@both
def test_staff_read_trainee_beside_the_rank_and_no_other_role_that_was_worked_out(h, printable):
    """Staff see each rank, so "trainee" says little more. A role by skill does, so nothing in an answer tells it."""
    rota, roles, _ = filled(h)
    supervisor, colleague, trainee = roles
    published = h.publish(rota)['publication_id']
    identity(h, 'staff_who_supervises', ['staff'], supervisor)
    read = h.client('staff_who_supervises')
    everybody = '/api/schedule/sessions' + WINDOW + '&include_colleagues=true'
    pages = {path: read.get(path) for path in ('/api/schedule/sessions' + WINDOW, everybody,
             '/api/calendar' + WINDOW, '/api/publications/' + published, f'/api/people/{colleague}/card',
             *(f'/api/reports/{published}?format={kind}' for kind in ('json', 'print', 'assignments', 'ics', 'csv')))}
    assert {path: page.status_code for path, page in pages.items() if page.status_code != 200} == {}
    file = download(h, 'staff_who_supervises', published_source(h, published), grouping='person', person_id=supervisor)
    for text in (*(page.text for page in pages.values()), file.text):
        assert set(re.findall(r'"role_on_duty": ?("[a-z]*"|null)', text)) <= {'"trainee"'}
    for shift in pages[everybody].json()['shifts']:
        rows = {p['person_id']: p for p in (*shift['participants'], *shift.get('colleagues', ()))}
        assert (rows[trainee]['participation'], rows[trainee]['role_on_duty']) == ('staff', 'trainee')
        assert 'Synthetic trainee rank' in rows[trainee]['rank']
        # Who supervises by skill and who does not look the same.
        assert {key: rows[supervisor].get(key) for key in ('participation', 'role_on_duty')} == {
            key: rows[colleague].get(key) for key in ('participation', 'role_on_duty')} == {'participation': 'staff', 'role_on_duty': None}
        assert 'role_on_duty' not in rows[supervisor] and 'role_on_duty' not in rows[colleague]
    rows = csv.DictReader(io.StringIO(pages[f'/api/reports/{published}?format=assignments'].text.lstrip('\ufeff')))
    assert {row['participation'] for row in rows} == {'staff'}
    assert shown(h.get('coordinator', '/api/schedule/sessions' + WINDOW)['shifts']) == [roles, roles]


def test_staff_read_trainee_only_where_they_read_the_rank(monkeypatch):
    """A duty that shows no rank tells no role by rank either; the stored role stays, as it always did."""
    from types import SimpleNamespace
    from apps.api.services import former_staff, swaps
    from packages.domain.reports import personal_calendar_description
    from packages.domain.supervision_teams import staff_place
    place = {'id': 'a', 'person_id': 'p', 'participation': 'staff', 'start': WEEKS[0][0], 'end': WEEKS[0][1], 'overtime': False}
    without = dict(place)
    monkeypatch.setattr(former_staff, 'of_publication', lambda *args: {'p': 'Synthetic person'})
    monkeypatch.setattr(swaps, 'object_session', lambda publication: None)

    def offer(row):
        shift = {'participants': [row], 'type_snapshot': {'name': 'Synthetic duty'}, 'location_id': 'l'}
        return swaps.summary(SimpleNamespace(id='x', sequence=1, snapshot={'shifts': [shift], 'people': {}, 'locations': {'l': {'name': 'Synthetic place'}}}), 'a')
    for label, rank, told in (('trainee', {'rank': 'R'}, 'trainee'), ('trainee', {}, 'staff'), ('supervisor', {'rank': 'R'}, 'staff'),
                              ('staff', {'rank': 'R'}, 'staff'), ('observer', {'rank': 'R'}, 'staff')):
        row = {**place, **rank, 'role_on_duty': label}
        assert staff_place(row) == (row if told == 'trainee' else {**without, **rank}), (label, rank)
        assert offer(row)['participation'] == told
        assert personal_calendar_description({}, row, 'Role: ') == f'Role: {told}.'
    # Stored as a trainee and no longer one by rank: staff read on what is stored, for whichever reason it is not so.
    assert staff_place({**place, 'participation': 'trainee', 'rank': 'R', 'role_on_duty': 'supervisor'}) == {
        **place, 'participation': 'trainee', 'rank': 'R'} == staff_place({**place, 'participation': 'trainee', 'rank': 'R', 'role_on_duty': 'staff'})


def test_the_label_cannot_be_sent_back(h):
    rota, roles, _ = filled(h)
    now = h.detail(rota)
    shift = now['shifts'][0]
    people = [{'person_id': p['person_id'], 'start': p['start'], 'end': p['end'], 'role_on_duty': 'trainee'} for p in shift['participants']]
    h.command('coordinator', 'shift.update', {'workspace_id': rota['id'], 'shift_id': shift['id'], 'participants': people,
        **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}},
        revision=now['workspace']['revision'], status=422)
    assert shown(h.detail(rota)['shifts']) == [roles, roles]


def test_the_skills_are_one_more_read_for_the_whole_rota(h):
    from apps.api.services.people import duty_ranks
    from apps.api.snapshots import workspace_shifts
    rota, roles, _ = filled(h)
    seen = []

    def count(connection, cursor, statement, *_):
        seen.append(statement)
    with transaction(h.app.state.engine) as db:
        rows, department = workspace_shifts(db, rota['id']), h.seed['department_id']
        plain = [{**row, 'type_snapshot': {**row['type_snapshot'], 'definition': {
            **row['type_snapshot']['definition'], 'supervision': None}}} for row in rows]
        event.listen(h.app.state.engine, 'before_cursor_execute', count)
        try:
            reads = []
            for shifts in (plain, rows):
                seen.clear()
                labelled = duty_ranks(db, department, shifts, TEST_ZONE)
                reads.append(len(seen))
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', count)
    assert reads[1] == reads[0] + 1 and sum('capability_grants' in statement for statement in seen) == 1
    assert shown(labelled) == [roles, roles]


def test_a_label_worked_out_once_for_several_duties_is_the_one_of_each_duty():
    """Ranks and skills change on some days, also in the night: every duty gets what it would get alone."""
    from packages.domain.supervision_teams import shown_role, with_duty_ranks
    from packages.domain.validation import role_on_duty

    def dated(ident, first, last, **row):
        return {'id': ident, 'person_id': 'p', 'department_id': 'd', 'starts_on': first, 'ends_on': last, **row}
    data = {'organisation': {'timezone': TEST_ZONE}, 'types': {'t': {'department_id': 'd'}},
            'categories': {key: {'id': key, 'name': key, 'starts_on': '2020-01-01', 'ends_on': None} for key in ('first', 'second', 'other')},
            'capabilities': {'skill': {'id': 'skill', 'starts_on': '2020-01-01', 'ends_on': '2026-10-19'}},
            'memberships': [dated('a', '2026-10-06', '2026-10-09', category_id='first'), dated('b', '2026-10-09', '2026-10-12', category_id='second'),
                            dated('c', '2026-10-12', None, category_id='other')],
            'grants': [dated('g', '2026-10-15', None, capability_id='skill', service_id='s', revoked=False)]}
    rules = [None] + [{'trainee_category_ids': ranks, 'capability_id': 'skill'} for ranks in (['first', 'second'], ['second'])]
    shifts = [{'id': f'{day}-{hour}-{n}-{service}', 'workspace_id': 'w', 'assignment_type_id': 't', 'service_ids': [service], 'start': start, 'end': end,
               'type_snapshot': {'definition': {'supervision': rule}},
               'participants': [{'id': 'x', 'person_id': 'p', 'participation': 'staff', 'start': start, 'end': end}]}
              for day in range(4, 22) for hour, start, end in (('day', f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T16:00:00+02:00'),
                  ('evening', f'2026-10-{day:02}T16:00:00+02:00', f'2026-10-{day + 1:02}T00:00:00+02:00'),
                  ('night', f'2026-10-{day:02}T20:00:00+02:00', f'2026-10-{day + 1:02}T08:00:00+02:00'))
              for n, rule in enumerate(rules) for service in ('s', 'u')]
    together = [shift['participants'][0] for shift in with_duty_ranks(data, shifts)]
    assert [shown_role(p) for p in together] == [role_on_duty(data, shift, shift['participants'][0]) for shift in shifts]
    assert [p['rank'] for p in together] == [with_duty_ranks(data, [shift])[0]['participants'][0]['rank'] for shift in shifts]
    assert {p.get('role_on_duty') for p in together} == {None, 'trainee', 'supervisor'}  # sent only where it adds something
