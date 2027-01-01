"""Window pages keep the conflict context and materialize only the records they need."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from json import JSONDecodeError
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m, snapshots
from apps.api.services import wishes, workspace_detail as detail
from packages.contracts.schemas import WorkspacePartQuery
from packages.domain.recurrence import with_series_state

LO = datetime(2026, 10, 5, tzinfo=UTC)
HI = LO + timedelta(days=1)


def duty(key, start, end, *people, **fields):
    return {'id': key, 'workspace_id': 'draft', 'start': LO + timedelta(hours=start),
            'end': LO + timedelta(hours=end), 'series_snapshot': None, 'cancelled': False, **fields,
            'participants': [dict(person_id=pid, start=LO + timedelta(hours=start), end=LO + timedelta(hours=end))
                             for pid in people]}


def read_pages(monkeypatch, rows, *, peers=(), external=(), purpose='alternative', **changes):
    """In-memory selected columns and link batches. Use the real record, recurrence and overlap code."""
    workspace = SimpleNamespace(id='draft', revision=3, status='draft', base_publication_id=None,
                                replaces_publication_id=None, context_draft_id=None, archived_at=None)
    vars(workspace).update(changes)
    people = {row['id']: row['participants'] for row in [*rows, *peers]}
    calls = []

    class Read:
        def __init__(self):
            self.results = iter((rows, peers))

        def execute(self, query):
            selected = [{k: v for k, v in row.items() if k != 'participants'} for row in next(self.results)]
            return SimpleNamespace(mappings=lambda: selected)

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))

    def links(db, ids, **options):
        for sid in ids:
            for person in people[sid]:
                yield sid, None, person

    def inputs(db, workspace, records, *, window):
        assert window == (LO, HI)
        calls.append([r['id'] for r in records])
        return with_series_state({
            'organisation': {'timezone': 'UTC'}, 'shifts': [*records, *external],
            'focus_ids': calls[-1], 'availability': [], 'rotations': [],
            'people': {pid: {'display_name': pid} for pid in ('a', 'z')}})

    def labelled(db, actor, workspace, items, *args, include_wishes=True):
        return items, ['wish'] if include_wishes else []

    monkeypatch.setattr(detail, '_window', lambda *args: (select(m.Shift), LO, HI, 'UTC'))
    monkeypatch.setattr(detail, 'access_record', lambda *_: {'purpose': purpose})
    monkeypatch.setattr(detail, '_labelled', labelled)
    monkeypatch.setattr(snapshots, 'shift_link_rows', links)
    monkeypatch.setattr(snapshots, 'overlap_projection_inputs', inputs)

    def read(offset, limit):
        query = WorkspacePartQuery(part='shifts', start=LO.date(), end=HI.date(), offset=offset, limit=limit)
        return detail.part(Read(), None, workspace, query, SimpleNamespace(workspace_read_page_size=500))

    return read, calls


def test_draft_page_work_and_order(monkeypatch):
    rows = [duty(str(i), i, i + 1) for i in range(9)]
    read, calls = read_pages(monkeypatch, rows)
    hydrated = []
    encode = snapshots.json_value

    def record(value):
        hydrated.append(value['id'])
        return encode(value)

    monkeypatch.setattr(snapshots, 'json_value', record)
    full = read(0, 9)
    assert hydrated == list('012345678')
    hydrated.clear()
    assert calls.pop() == list('012345678')
    pages = [read(i, 4) for i in (0, 4, 8, 9, 20)]
    assert [item for page in pages for item in page['items']] == full['items']
    assert [page['total'] for page in pages] == [9] * 5
    assert [page['has_more'] for page in pages] == [True, True, False, False, False]
    assert [page['wishes'] for page in pages] == [['wish'], [], [], [], []]
    assert hydrated == list('012345678')
    assert calls == [list('0123'), list('4567'), ['8']]


def test_missing_assignment_read_or_invalid_series_cannot_prove_an_empty_place(monkeypatch):
    with pytest.raises(ValueError, match='assignment links'):
        snapshots.shift_records(None, [], include_participants=False, draft_page={'first'})
    rows = [duty('first', 1, 2), duty('other', 3, 4, series_snapshot='{')]
    read, _ = read_pages(monkeypatch, rows)
    with pytest.raises(JSONDecodeError):
        read(0, 1)


def test_page_preserves_first_person_order_fixed_reservations_and_both_tails(monkeypatch):
    fixed = {'definition': {'default_person_ids': ['z'], 'usual_assignees_fixed': True}}
    rows = [
        duty('early', -2, 1, 'z'), duty('empty', 2, 3), duty('extended', 4, 5, 'a'),
        duty('one', 8, 12, 'a', 'z'), duty('two', 8, 12, 'a', 'z'),
        duty('reserved', 9, 10, series_snapshot=fixed), duty('cancelled', 9, 10, 'a', cancelled=True),
        duty('touch', 12, 13, 'a'), duty('late', 23, 27, 'z')]
    # A stored participant need not be contained by its shift. A break does not free the reservation.
    rows[2]['participants'][0]['end'] = LO + timedelta(hours=9)
    rows[4]['participants'][0]['start'] = LO + timedelta(hours=9)
    rows[3]['participants'][1]['segments'] = [
        {'start': LO + timedelta(hours=start), 'end': LO + timedelta(hours=end)} for start, end in [(8, 9), (10, 12)]]
    peers = [duty('before', -3, -1, 'z'), duty('after', 26, 28, 'z')]
    external = [duty('issued', 10, 11, 'a', workspace_id='published')]
    read, calls = read_pages(monkeypatch, rows, peers=peers, external=external)
    full = read(0, len(rows))['items']
    paged = [row for i in range(len(rows)) for row in read(i, 1)['items']]
    assert paged == full
    assert 'empty' not in calls[4]
    assert paged[0]['double_booking_conflicts'][0]['other_shift_id'] == 'before'
    assert paged[-1]['double_booking_conflicts'][0]['other_shift_id'] == 'after'
    assert [(r['person_id'], r['other_shift_id']) for r in paged[3]['double_booking_conflicts']] == [
        ('z', 'two'), ('z', 'reserved'), ('a', 'extended'), ('a', 'two'), ('a', 'issued')]


def test_fully_staffed_pages_keep_earlier_people_in_conflict_order(monkeypatch):
    # Assignment links sort by person ID, but the first occurrence determines the conflict list.
    rows = [duty('earlier', 1, 2, 'z'), duty('one', 8, 10, 'a', 'z'), duty('two', 8, 10, 'a', 'z')]
    read, calls = read_pages(monkeypatch, rows)
    full = read(0, 3)['items']
    paged = [read(i, 1)['items'][0] for i in range(3)]
    assert paged == full
    assert [r['person_id'] for r in paged[1]['double_booking_conflicts']] == ['z', 'a']
    assert calls == [['earlier', 'one', 'two']] * 4


@pytest.mark.parametrize('changes', [{'status': 'published'}, {'status': 'superseded'}, {'base_publication_id': 'p'},
                                     {'purpose': 'integrated'}, {'purpose': 'sandbox'}, {'context_draft_id': 'prior'},
                                     {'replaces_publication_id': 'p'}])
def test_other_workspace_reads_still_project_every_row(monkeypatch, changes):
    read, calls = read_pages(monkeypatch, [duty('first', 1, 2), duty('second', 3, 4)], **changes)
    assert read(1, 1)['items'][0]['id'] == 'second'
    assert calls == [['first', 'second']]


def test_empty_tails_and_recorded_closures_still_enter_projection(monkeypatch):
    rows = [duty('early', -1, 1), duty('page', 3, 4, 'z'), duty('empty', 6, 7),
            duty('closed', 8, 9), duty('late', 23, 25)]
    peers = [duty('before', -3, -0.5), duty('after', 24, 28)]
    read, calls = read_pages(monkeypatch, rows, peers=peers)
    links = snapshots.shift_link_rows

    def with_closure(db, ids, **options):
        yield from links(db, ids, **options)
        yield 'closed', None, None

    closure = {'id': 'c', 'effective_start': rows[3]['start'], 'effective_end': rows[3]['end'],
               'person_id': 'z', 'capacity_slot_key': 'z'}
    monkeypatch.setattr(snapshots, 'shift_link_rows', with_closure)
    monkeypatch.setattr(snapshots, 'capacity_slot_closures', lambda db, ids: {'closed': [closure]})
    full = read(0, len(rows))['items']
    assert read(1, 1)['items'] == full[1:2]
    assert calls[-1] == ['early', 'page', 'closed', 'late', 'before', 'after']
    assert read(3, 1)['items'] == full[3:4]
    assert full[3]['capacity_slot_closures'] == [closure]


@pytest.fixture
def wish_pages(monkeypatch):
    """Run the real page labelling and allocation with in-memory duty and wish rows."""
    start = LO.date() - timedelta(days=1)
    workspace = SimpleNamespace(id='draft', department_id='d', status='draft', revision=3,
                                starts_on=start, ends_on=HI.date())
    actor = SimpleNamespace(department_id='d', organisation_id='o', support_grant_id=None, permits=lambda *roles: False)
    settings = SimpleNamespace(workspace_read_page_size=500, workspace_read_max_days=31)
    department = SimpleNamespace(organisation_id='o', leave_reason_display='none', wish_settings={},
                                 generation_defaults={'scoring': {'wish_budget_points': 2}})
    org = SimpleNamespace(timezone='UTC', week_start=0)
    # The previous day consumes all of a's budget, but only half of z's.
    standing = [m.StaffWish(id=pid, person_id=pid, first_day=start, last_day=start, created_at=LO,
                            kind='prefer_off', points=points, note='private',
                            repeat={'starts_on': str(start), 'weekdays': [6, 0]})
                for pid, points in [('a', 2), ('z', 1)]]
    evidence = [{'id': 'issued', 'person_id': 'a', 'kind': 'prefer_on', 'first_day': str(LO.date()),
                 'last_day': str(LO.date()), 'outcome_reasons': ['private']}]

    class Results(list):
        def all(self):
            return self

        def mappings(self):
            return [{'id': 'type', 'name': 'Current', 'short_code': 'C'}]

        def first(self):
            return None, False, evidence

    records = {m.Department: department, m.Organisation: org}
    db = SimpleNamespace(info={}, no_autoflush=nullcontext(), get=lambda model, key: records[model],
                         get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='postgresql')),
                         scalars=lambda statement: standing, execute=lambda statement: Results())
    work = []
    snapshot, effects = wishes.snapshot_wishes, wishes.planner_effects

    class Wish(dict):
        def items(self):
            work.append('response')
            return super().items()

    def expand(db, departments, rota):
        work.append('snapshot')
        return [Wish(row) for row in snapshot(db, departments, rota)]

    def annotate(*args, **kwargs):
        work.append('effects')
        return effects(*args, **kwargs)

    monkeypatch.setattr(wishes, 'snapshot_wishes', expand)
    monkeypatch.setattr(wishes, 'planner_effects', annotate)
    monkeypatch.setattr(detail, 'compact', lambda *args: {})
    monkeypatch.setattr(detail, '_checks', lambda *args: ([], [], set()))
    monkeypatch.setattr(detail, '_disclosed', lambda *args: [])

    def read(rows, offset=0, limit=1, *, edited=False, status='draft'):
        workspace.status = status
        work.clear()
        items = deepcopy(rows)
        for row in items:
            row.update(assignment_type_id='type', type_snapshot={'definition': {'mandatory_compensation': {'value': 1}}})
            for person in row['participants']:
                person['rank'] = 'rank'
        monkeypatch.setattr(detail, '_sessions', lambda *args, page=None: (items[page or slice(None)], len(items)))
        query = WorkspacePartQuery(part='shifts', start=LO.date(), end=HI.date(), offset=offset, limit=limit)
        if edited:
            return detail.edited(db, actor, workspace, query, settings, ['missing'])
        return detail.part(db, actor, workspace, query, settings)

    return read, work


def test_first_and_edited_pages_keep_wishes_without_participants(wish_pages):
    read, work = wish_pages
    for rows, options in [([], {}), ([duty('empty', 1, 2)], {}), ([], {'offset': 1, 'edited': True})]:
        result = read(rows, **options)
        assert [row['id'] for row in result['wishes']] == ['standing:z:2026-10-05']
        assert 'note' not in result['wishes'][0]
        assert work == ['snapshot', 'response']


def test_unstaffed_continuations_skip_wishes_but_keep_visible_labels(wish_pages):
    read, work = wish_pages
    rows = [duty('staffed', 1, 2, 'a'), duty('empty', 3, 4)]
    page = read(rows, 1)
    assert page['items'][0]['type_snapshot'] == {'name': 'Current', 'short_code': 'C', 'definition': {}}
    assert page['wishes'] == [] and work == []
    assert read(rows, 2)['items'] == [] and work == []


def test_staffed_continuations_keep_full_funding_and_participant_start_days(wish_pages):
    read, work = wish_pages
    rows = [duty('first', -4, 1), duty('empty', -3, 1), duty('night', -2, 2, 'a', 'z'),
            duty('later', 3, 4, 'a'), duty('inactive', 5, 6, 'z', cancelled=True)]
    rows[2]['participants'][1]['start'] = LO
    full = read(rows, limit=len(rows))
    for offset, limit in [(1, 2), (3, 1), (4, 1)]:
        page = read(rows, offset, limit)
        assert page['items'] == full['items'][offset:offset + limit]
        assert page['wishes'] == [] and work == ['snapshot', 'effects']
    night, later, inactive = full['items'][2:]
    assert [person['wish_effects'] for person in night['participants']] == [
        [{'wish_id': 'standing:a:2026-10-04', 'effect': 'against'}],
        [{'wish_id': 'standing:z:2026-10-05', 'effect': 'against'}]]
    assert later['participants'][0]['wish_effects'] == []
    assert inactive['participants'][0]['wish_effects'] == []


@pytest.mark.parametrize('status', ['published', 'superseded'])
def test_issued_continuation_keeps_frozen_effects(wish_pages, status):
    read, work = wish_pages
    rows = [duty('empty', 1, 2), duty('staffed', 3, 4, 'a')]
    first = read(rows, status=status)
    assert [row['id'] for row in first['wishes']] == ['issued']
    assert 'outcome_reasons' not in first['wishes'][0]
    page = read(rows, 1, status=status)
    assert page['items'][0]['participants'][0]['wish_effects'] == [{'wish_id': 'issued', 'effect': 'grants'}]
    assert page['wishes'] == [] and work == ['snapshot', 'effects']


def test_window_route_pages_match_full_projection_with_current_disclosure_and_wishes(h, monkeypatch):
    from apps.api.serialization import compact_shifts_payload
    from tests.governance_support import identity
    from tests.test_leave_disclosure import setting
    from tests.test_series_overlap_labels import expect_label
    from tests.test_series_overlap_leave_flags import NOTE, absence
    from tests.test_series_overlap_schedule import DAY
    from tests.test_staff_wishes import wish
    from tests.unit_seed import fast_shift

    identity(h, 'programme_lead', ['programme_lead'])
    wish(h, '2026-10-05')
    draft = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic paged draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'purpose': 'alternative'}, hydrate_validation=False)['workspace']
    for start, end, people in [
        ('2026-10-04T23:00:00+02:00', '2026-10-05T03:00:00+02:00', None),
        (*DAY, None), ('2026-10-05T09:00:00+02:00', '2026-10-05T11:00:00+02:00', None),
        ('2026-10-05T14:00:00+02:00', '2026-10-05T15:00:00+02:00', []),
        ('2026-10-05T16:00:00+02:00', '2026-10-05T17:00:00+02:00', []),
    ]:
        draft = fast_shift(h, draft, start, end, people=people)['workspace']
    absence(h)
    setting(h, 'details')
    path = f"/api/workspaces/{draft['id']}/parts?part=shifts&start=2026-10-05&end=2026-10-06"
    first = path + '&limit=2'
    projected = []
    project = detail.project_series_shifts

    def observe(db, workspace, rows, **options):
        projected.append([row['id'] for row in rows])
        return project(db, workspace, rows, **options)

    monkeypatch.setattr(detail, 'project_series_shifts', observe)
    for role in ('programme_lead', 'coordinator'):
        client = h.client(role)
        full = h.get(role, path)
        assert full['total'] == 5 and full['wishes']
        left, right = full['items'][1:3]
        assert any(r['other_shift_id'] == right['id'] for r in left['double_booking_conflicts'])
        assert any(r['other_shift_id'] == left['id'] for r in right['double_booking_conflicts'])
        for offset in (0, 2, 4, 5, 12):
            plain = client.get(first + f'&offset={offset}')
            assert plain.status_code == 200, plain.text
            expected = {**full, 'items': full['items'][offset:offset + 2], 'limit': 2, 'offset': offset,
                        'has_more': offset + 2 < 5, 'wishes': [] if offset else full['wishes']}
            assert plain.json() == expected
            compact = client.get(first + f'&offset={offset}&wire=compact')
            assert compact.json() == compact_shifts_payload(expected, field='items')
            assert compact.headers['etag'] != plain.headers['etag']
        page = client.get(first)
        assert projected[-1] == [row['id'] for row in full['items'][:3]]
        if role == 'programme_lead':
            expect_label(page.json()['items'], 'Unavailable')
            assert NOTE not in page.text
        else:
            expect_label(page.json()['items'], 'Annual: ' + NOTE, NOTE)
        headers = {'if-none-match': page.headers['etag']}
        assert client.get(first, headers=headers).status_code == 304
    setting(h, 'none')
    refreshed = h.client('coordinator').get(first, headers=headers)
    assert refreshed.status_code == 200 and refreshed.headers['etag'] != page.headers['etag']
    expect_label(refreshed.json()['items'], 'Unavailable')
