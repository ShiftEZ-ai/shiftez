"""Several steps after each other: a remembered answer stays right when a revision number, or a sum of them, repeats.

One command cannot show that (test_command_freshness_*.py). Here every answer of every earlier step stays remembered, and
each step's ETags are compared with all earlier ones (Freshness.after)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from apps.api import models as m
from apps.api.db import transaction
from .api_command_cases import REASON, at
from .api_command_world import SIBLING
from .api_refusal_sweep import prepared  # noqa: F401
from .cache_freshness import EMPTIED, Freshness, clock_at, empty, filled, revisions_rise
from .command_freshness import worlds  # noqa: F401
from .test_events import event, event_type, repeat


@pytest.fixture
def story(prepared):  # noqa: F811
    """(world, freshness, step): `step(name, change)` makes one change and compares every answer after it."""
    world, _ = prepared(lambda h: SimpleChange())
    empty(world)
    freshness = Freshness(world)

    def step(what, change):
        def watched():
            with revisions_rise(world, what):
                return change()
        return freshness.after(watched, what)
    yield world, freshness, step


class SimpleChange:
    patches, environ = (), {}


def assign(h, workspace, person):
    """Give the rota's first session to one person."""
    detail = h.detail(workspace)
    shift = detail['shifts'][0]
    keep = ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')
    return h.command('coordinator', 'shift.update', {**{key: shift[key] for key in keep}, 'workspace_id': workspace['id'],
        'shift_id': shift['id'], 'participants': [{'person_id': h.seed['people'][person], 'start': shift['start'], 'end': shift['end']}]},
        revision=detail['workspace']['revision'])


def step_back(h, workspace, action='undo'):
    return h.lifecycle(h.detail(workspace)['workspace'], action)


def test_edit_undo_and_a_different_edit(story):
    world, freshness, step = story
    h = world.setup
    workspace = h.shift(h.workspace())['workspace']
    freshness.targets = freshness._targets()
    step('the first edit', lambda: assign(h, workspace, 1))
    step('its Undo', lambda: step_back(h, workspace))
    step('a different edit', lambda: assign(h, workspace, 2))
    step('its Undo', lambda: step_back(h, workspace))
    step('Redo', lambda: step_back(h, workspace, 'redo'))
    step('an edit after Redo', lambda: assign(h, workspace, 0))


def test_archive_restores_an_earlier_content_revision(story):
    """Restore puts content_revision back to the number it had when the rota was archived."""
    world, freshness, step = story
    h = world.setup
    workspace = h.shift(h.workspace())['workspace']
    freshness.targets = freshness._targets()
    now = lambda: h.detail(workspace)['workspace']  # noqa: E731
    numbers = []

    def lifecycle(action):
        result = h.lifecycle(now(), action)
        with world.owner.connect() as db:
            numbers.append(db.scalar(select(m.Workspace.__table__.c.content_revision).where(m.Workspace.__table__.c.id == workspace['id'])))
        return result

    step('submit', lambda: lifecycle('submit'))
    step('archive', lambda: lifecycle('archive'))
    step('restore', lambda: lifecycle('restore'))
    assert numbers[2] < numbers[1], 'restoring no longer lowers the content revision: this sequence proves nothing now'
    step('reopen', lambda: lifecycle('reopen'))
    step('a different edit', lambda: assign(h, workspace, 1))


def test_opposite_changes_in_two_rotas_of_one_department(story):
    """One rota gets what the other loses, in one step, so that a sum over the department's rotas can stay the same."""
    world, freshness, step = story
    h = world.setup
    first = h.shift(h.workspace())['workspace']
    second = h.shift(h.workspace('Synthetic later rota', '2026-10-11', '2026-10-18'), at(12), at(12, '12:00'), people=[h.seed['people'][1]])['workspace']
    freshness.targets = freshness._targets()

    def exchange():
        assign(h, first, 1)
        assign(h, second, 0)

    def back():
        assign(h, first, 0)
        assign(h, second, 1)

    def undo_one_and_edit_the_other():
        step_back(h, first)
        assign(h, second, 2)

    step('two opposite edits', exchange)
    step('both taken back by new edits', back)
    step('an Undo in one and an edit in the other', undo_one_and_edit_the_other)

    def discard_one_and_edit_the_other():
        h.lifecycle(h.detail(first)['workspace'], 'archive')
        assign(h, second, 0)
    step('one archived and the other edited', discard_one_and_edit_the_other)


def share_a_person(world):
    """The first person of this department also works in the sibling department."""
    h = world.setup
    sibling = h.seed['neighbours']['sibling']['department_id']
    with transaction(world.owner, write=True) as db:
        rank = db.scalar(select(m.Category.id).where(m.Category.department_id == sibling))
        db.add(m.Membership(department_id=sibling, person_id=h.seed['people'][0], category_id=rank, starts_on=date(2020, 1, 1)))
    return sibling


def test_a_change_in_one_department_is_read_from_another_that_shares_the_person(story):
    world, _, _ = story
    h = world.setup
    sibling = share_a_person(world)
    body = {'name': 'Synthetic sibling rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    h.command(SIBLING + 'coordinator', 'workspace.create', body)
    there = neighbour(world, sibling)
    person = h.seed['people'][0]
    there.after(lambda: h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave',
        'leave_type': 'Annual leave', 'start': at(6, '00:00'), 'end': at(6, '18:00'), 'private_reason': 'Synthetic leave'}), 'leave')
    there.after(lambda: rename_person(h, person), 'a new name')
    workspace = h.shift(h.workspace())['workspace']
    there.after(lambda: h.publish(workspace), 'a publication with the shared person')
    there.after(lambda: h.command('admin', 'membership.end', {'ends_on': '2026-10-05', 'reason': REASON}, *membership(world, person)),
                'the end of the membership')


def record_of(world, table, ident):
    with world.owner.connect() as db:
        row = db.execute(select(table.__table__).where(table.__table__.c.id == ident)).mappings().one()
    return row


def membership(world, person):
    table = m.Membership.__table__
    with world.owner.connect() as db:
        row = db.execute(select(table.c.id, table.c.revision).where(table.c.person_id == person,
            table.c.department_id == world.setup.seed['department_id'])).first()
    return row.id, row.revision


def rename_person(h, person, name='Synthetic renamed person'):
    row = next(row for row in h.get('admin', '/api/catalogues?include=people')['people'] if row['id'] == person)
    return h.configure('people', {'display_name': name}, person, row['revision'])


def edited(h, kind, ident, **values):
    """An edit of one catalogue record, with its other fields as they are."""
    from packages.contracts import schemas as s
    row = next(row for row in h.get('admin', f'/api/catalogues?include={kind}')[kind] if row['id'] == ident)
    known = s.CATALOGUE_SCHEMAS[kind].model_fields
    return h.configure(kind, {**{key: value for key, value in row.items() if key in known}, **values}, ident, row['revision'])


def test_people_types_and_places_change(story):
    world, freshness, step = story
    h = world.setup
    workspace = h.shift(h.workspace())['workspace']
    h.publish(workspace)
    h.shift(h.workspace('Synthetic later rota', '2026-10-11', '2026-10-18'), at(12), at(12, '12:00'))
    freshness.targets = freshness._targets()
    person = h.seed['people'][0]
    step('a person renamed', lambda: rename_person(h, person))
    step('the old name again', lambda: rename_person(h, person, 'Synthetic other name'))
    step('a duty type renamed', lambda: edited(h, 'types', h.seed['type'], name='Synthetic renamed duty'))
    step('a location renamed', lambda: edited(h, 'locations', h.seed['locations'][0], name='Synthetic renamed place'))
    step('a clinic renamed', lambda: edited(h, 'services', h.seed['services'][0], name='Synthetic renamed clinic'))
    step('a membership ended', lambda: h.command('admin', 'membership.end', {'ends_on': '2026-10-13', 'reason': REASON}, *membership(world, person)))


def test_a_rule_is_activated_and_retired(story):
    world, freshness, step = story
    h = world.setup
    h.shift(h.workspace())
    freshness.targets = freshness._targets()
    rule = {'kind': 'max_hours', 'hours': 3, 'window_days': 7}
    first = step('a rule activated', lambda: h.policy(rule))
    step('the rule retired', lambda: h.command('approver', 'policy.retire', {'reason': REASON}, first['id'], record_of(world, m.Policy, first['id'])['revision']))
    step('another rule with other hours', lambda: h.policy({**rule, 'hours': 2}))


def test_midnight_passes(story):
    """Without any write, the answers that depend on today change at the department's midnight."""
    world, freshness, _ = story
    h = world.setup
    with transaction(world.owner, write=True) as db:  # the sessions of this test cross several days
        db.execute(update(m.Session).values(expires_at=datetime(2027, 1, 1, tzinfo=timezone.utc)))
    h.publish(h.shift(h.workspace())['workspace'])
    h.shift(h.workspace('Synthetic later rota', '2026-10-11', '2026-10-18'), at(12), at(12, '12:00'))
    h.command('admin', 'membership.end', {'ends_on': '2026-10-05', 'reason': REASON}, *membership(world, h.seed['people'][1]))
    h.configure('department_content', {'name': 'Synthetic notice', 'description': 'Synthetic body', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-06', 'audience': {'everyone': True}, 'notify': False}, role='coordinator')
    # A weekly meeting that blocks duties, and an unusual one tomorrow: each leaves the planning inputs once it has ended.
    meeting = event_type(h, blocks_duties=True)
    event(h, meeting, repeat=repeat())
    event(h, meeting, start='2026-10-05T09:00:00+02:00', end='2026-10-05T10:00:00+02:00')
    freshness.targets = freshness._targets()
    # Either side of midnight in the department's zone, then the days on which the records above begin and end.
    evening = datetime(2026, 10, 3, 21, 59, 30, tzinfo=timezone.utc)
    instants = [evening, evening + timedelta(minutes=1), *(evening + timedelta(days=days, minutes=1) for days in (1, 2, 3, 8))]
    with clock_at(instants[0]):
        freshness.warm()
    for instant in instants[1:]:
        problems = freshness.compare(instant)
        assert not problems, '\n'.join([f'at {instant}:', *problems])


def test_the_reads_fill_every_cache(story):
    """The reads warm each cache they are meant to check: an empty one would make every comparison pass."""
    world, freshness, _ = story
    h = world.setup
    waiting = h.shift(h.workspace('Synthetic submitted rota', '2026-10-11', '2026-10-18'), at(12), at(12, '12:00'))['workspace']
    h.lifecycle(waiting, 'submit')
    h.shift(h.workspace('Synthetic draft', '2026-10-18', '2026-10-25'), at(19), at(19, '12:00'))
    # The saved checks are now older than what they were made from, so the reads work out and keep current ones.
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave',
        'leave_type': 'Annual leave', 'start': at(19, '00:00'), 'end': at(19, '18:00'), 'private_reason': 'Synthetic leave'})
    freshness.targets = freshness._targets()
    empty(world)
    known = freshness.warm()
    # Only a draft keeps the rules it was made with: a published rota has none to show.
    refused = {name: answer[:2] for name, answer in known.items()
               if answer[0] != 200 and not ('/rules/catalogue' in name and answer[0] == 404)}
    assert not refused, refused
    assert {name for name, reason in EMPTIED.items() if reason is None} - filled(world) == set()
    empty(world)
    assert filled(world) == set()


def test_the_score_of_a_partly_checked_rota(story):
    """An edit of a large rota checks only what it touched and stores no score: the reads work one out and keep it."""
    world, freshness, step = story
    h = world.setup
    workspace = h.shift(h.workspace())['workspace']

    def partly_checked():
        with transaction(world.owner, write=True) as db:
            row = db.get(m.Workspace, workspace['id'])
            row.validation = {**{key: value for key, value in row.validation.items() if key != 'score'}, 'scope': 'command_changes'}
    partly_checked()
    freshness.targets = freshness._targets()
    freshness.warm()
    assert 'projection:workspace_score' in filled(world)

    def edit():
        assign(h, workspace, 1)
        partly_checked()
    step('an edit with another partial check', edit)
    step('leave on the day of the session', lambda: h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][1],
        'kind': 'recorded_leave', 'leave_type': 'Annual leave', 'start': at(4, '00:00'), 'end': at(4, '18:00'),
        'private_reason': 'Synthetic leave'}))


def neighbour(world, department):
    """The answers of the sibling department, read by its own roles."""
    return Freshness(world, department=department, readers={role: SIBLING + role for role in ('coordinator', 'approver', 'admin', 'staff')})


def test_home_of_a_department_without_a_rota(story):
    """Home is kept in this process only while the department has no rota to store it with: the sibling has none."""
    world, _, _ = story
    h = world.setup
    there = neighbour(world, h.seed['neighbours']['sibling']['department_id'])
    there.warm()
    assert 'api/services/home:_HOME_CACHE' in filled(world)
    there.after(lambda: h.configure('department_content', {'name': 'Synthetic notice', 'description': 'Synthetic body',
        'starts_on': '2020-01-01', 'audience': {'everyone': True}, 'notify': False, 'importance': 'must_acknowledge'},
        role=SIBLING + 'coordinator'), 'a notice to confirm')
    there.after(lambda: h.command(SIBLING + 'coordinator', 'workspace.create',
        {'name': 'Synthetic sibling rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}), 'the first rota')
