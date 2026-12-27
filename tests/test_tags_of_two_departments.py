"""Two departments of one organisation each have a people tag of the same name. A rule means the tag of its own department,
whether it holds the tag's id, its name, or the tag under Person: a person who has only the other tag is neither exempt nor
limited. The rota check, both schedulers, the candidates, the day view, the people counts and the audiences agree."""
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import audiences
from packages.contracts import schemas as s
from packages.domain.conditions import tag_ids_named, with_tags
from packages.domain.validation import evaluate
from .engine_runs import COMPLETE, LEFT_OPEN, cp_sat_generate, finished_run, greedy_generate
from .test_one_reach_answer import among, limit, tree
from .test_rule_catalogue_api import approve, propose
from .test_team_lead import lead_codes, lead_type

NAME, DAYS = 'Night crew', ('2026-10-05', '2026-10-06', '2026-10-07')
WAYS = {'id': lambda tag: among('tags', tag), 'name': lambda tag: among('tags', NAME.upper()), 'person': lambda tag: among('person_ids', tag)}


def other_department(h, person, *members):
    """A second department where `person` has a rank, with its own "Night crew" and these members."""
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic second department')
        db.add(other)
        db.flush()
        rank = m.Category(department_id=other.id, name='Synthetic second rank', starts_on=date(2020, 1, 1))
        tag = m.Tag(department_id=other.id, name=NAME, labels=['people'])
        db.add_all([rank, tag])
        db.flush()
        db.add(m.Membership(department_id=other.id, person_id=person, category_id=rank.id, starts_on=date(2020, 1, 1)))
        for member in members:
            db.add(m.TagMember(department_id=other.id, tag_id=tag.id, kind='people', member_id=member))
            row = db.get(m.Person, member)
            row.tags = [*(row.tags or []), NAME]  # the name on the person, as the app writes it
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        return other.id


def two_tags(h, *mine):
    """(the person with only the other department's tag, this department's tag, whose member is somebody else)."""
    person, somebody = h.seed['people'][:2]
    tag = h.configure('tags', {'name': NAME, 'labels': ['people']})['record']
    h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': p} for p in (somebody, *mine)], 'reason': 'Synthetic tag'}, tag['id'], tag['revision'])
    other_department(h, person, person)
    return person, somebody, tag['id']


def rule(h, *lines):
    return approve(h, propose(h, 'workload_limit', [*lines], catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])


def three_duties(h, person=None):
    w = h.workspace()
    for day in DAYS:
        w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', people=[person] if person else [])['workspace']
    return h.snapshot(w)


def broken(data, policy):
    return [f['code'] for f in evaluate(data)['findings'] if f.get('rule_id') == policy['id']]



@pytest.mark.parametrize('steps', [
    ('save', 'bulk', 'leave the tag', 'join the tag'), ('save', 'rename', 'save again', 'archive'), ('new tag', 'bulk', 'undo the new tag', 'save')], ids='-'.join)
def test_the_app_leaves_no_name_on_a_person_without_a_tag_they_hold(h, steps):
    """Rules compare the records of tags. Each way the app writes a name on a person keeps their record in step, so a name
    without one is another department's."""
    person = h.seed['people'][0]
    other_department(h, person, person)
    made = {}

    def row(kind, ident):
        return next(r for r in h.get('admin', '/api/catalogues')[kind] if r['id'] == ident)

    def save(names):
        now = row('people', person)
        h.configure('people', {**{key: now[key] for key in s.PersonInput.model_fields if key in now}, 'tags': names}, person, now['revision'])

    def members(**change):
        tag = next(t for t in h.get('admin', '/api/catalogues')['tags'] if t['name'].lower() == 'day crew')
        h.command('admin', 'tag.members', {'reason': 'Synthetic', **change}, tag['id'], tag['revision'])

    def tag_with(**change):
        tag = next(t for t in h.get('admin', '/api/catalogues')['tags'] if t['name'].lower() == 'day crew')
        h.configure('tags', {**{key: tag[key] for key in s.TagInput.model_fields if key in tag}, **change}, tag['id'], tag['revision'])
    me = [{'kind': 'people', 'id': person}]
    do = {
        'save': lambda: save([NAME, 'Day crew']), 'save again': lambda: save(row('people', person)['tags']),
        'bulk': lambda: h.command('admin', 'catalogue.bulk_update', {'catalogue': 'people', 'items': [{'id': person, 'revision': row('people', person)['revision']}],
                                                                     'add_tags': ['DAY CREW' if 'new tag' in steps else 'Late crew'], 'remove_tags': [NAME], 'reason': 'Synthetic'}),
        'leave the tag': lambda: members(remove=me), 'join the tag': lambda: members(add=me),
        'rename': lambda: tag_with(name='DAY crew'), 'archive': lambda: tag_with(active=False),
        'new tag': lambda: made.update(h.command('admin', 'catalogue.create', {'catalogue': 'tags', 'reason': 'Synthetic', 'value': {'name': 'Early crew', 'labels': ['people']},
                                                                               'members': {'add': me, 'remove': []}})['record']),
        'undo the new tag': lambda: h.command('admin', 'catalogue.undo_create', {'catalogue': 'tags', 'reason': 'Synthetic'}, made['id'], made['revision']),
    }
    for step in steps:
        do[step]()
        with transaction(h.app.state.engine) as db:
            held = {name.lower() for name in db.scalars(select(m.Tag.name).join(m.TagMember, m.TagMember.tag_id == m.Tag.id).where(
                m.TagMember.kind == 'people', m.TagMember.member_id == person))}
            names = {name.lower() for name in db.get(m.Person, person).tags}
        assert names <= held, step


@pytest.mark.parametrize('way', WAYS)
def test_the_other_departments_tag_takes_no_limit_away(h, way):
    person, somebody, tag = two_tags(h)
    policy = rule(h, limit(2), limit(5, who=tree(WAYS[way](tag))))
    assert broken(three_duties(h, person), policy)
    assert not broken(three_duties(h, somebody), policy)
    empty = three_duties(h)
    empty['eligibilities'] = [row for row in empty['eligibilities'] if row['person_id'] == person]
    # One of the three has to stay open: the full scheduler then proposes nothing, the basic one fills the other two.
    finished_run(greedy_generate, empty, 2, LEFT_OPEN)
    finished_run(cp_sat_generate, empty, 0, LEFT_OPEN)


@pytest.mark.parametrize('way', WAYS)
def test_the_other_departments_tag_brings_no_limit(h, way):
    person, somebody, tag = two_tags(h)
    policy = rule(h, limit(1, who=tree(WAYS[way](tag))))
    assert not broken(three_duties(h, person), policy)
    assert broken(three_duties(h, somebody), policy)
    empty = three_duties(h)
    empty['eligibilities'] = [row for row in empty['eligibilities'] if row['person_id'] == person]
    for generate in (greedy_generate, cp_sat_generate):
        finished_run(generate, empty, 3, COMPLETE)

    def applies(who):
        rows = h.get('coordinator', f'/api/policies/applies?person_id={who}&day={DAYS[0]}')['rules']
        return [row['policy_id'] for row in rows if row['applies'] and row['policy_id'] == policy['id']]
    assert (applies(person), applies(somebody)) == ([], [policy['id']])
    assert h.get('coordinator', f'/api/policies/reach?day={DAYS[0]}')['reach'][policy['id']] == 1


def test_a_person_with_both_tags_is_a_member_of_both(h):
    person = h.seed['people'][0]
    _, _, tag = two_tags(h, person)
    policy = rule(h, limit(1, who=tree(among('tags', NAME))))
    assert broken(three_duties(h, person), policy)


def test_a_name_that_only_the_other_department_has_as_a_tag_takes_nobody(h):
    person = h.seed['people'][0]
    policy = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'conditions': tree(among('tags', NAME))})
    assert not broken(three_duties(h, person), policy)
    other_department(h, person, person)
    assert not broken(three_duties(h, person), policy)


@pytest.mark.parametrize('audience', [{'tags': [NAME]}, {'where': tree(among('tags', NAME))}, {'where': tree(among('tags', 'TAG'))}],
                         ids=['flat', 'where-name', 'where-id'])
def test_an_audience_by_tag_is_the_tag_of_its_department(h, audience):
    person, somebody, tag = two_tags(h)
    if audience.get('where', {}).get('conditions', [{}])[0].get('values') == ['TAG']:
        audience = {'where': tree(among('tags', tag))}
    with transaction(h.app.state.engine) as db:
        department, organisation = h.seed['department_id'], h.seed['organisation_id']
        tags = audiences.tag_data(db, [department])
        holds = audiences.profiles(db, department, organisation, {person, somebody}, date.fromisoformat(DAYS[0]))
        reached = {p for p in (person, somebody) if audiences.matches({'everyone': False, **audience}, set(), p, holds[p], tags)}
    assert reached == {somebody}


@pytest.mark.parametrize('op', ['any', 'none'])
def test_a_duty_types_own_lead_condition_holds_the_name_of_a_tag_of_its_department(h, op):
    """A duty keeps its type as it was, with the tag's name in "who may lead": the check and both schedulers read it there."""
    person, somebody, _ = two_tags(h)
    typ = lead_type(h, {'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': [], 'conditions': tree({**among('tags', NAME.lower()), 'op': op})},
                    requirements=[{'minimum': 1, 'maximum': 1}])
    may, may_not = (somebody, person) if op == 'any' else (person, somebody)
    for lead, found in ((may, set()), (may_not, {'LEAD_NOT_QUALIFIED', 'LEAD_GAP'})):
        assert lead_codes(h.snapshot(h.shift(h.workspace(), typ=typ, people=[lead])['workspace']), lead) == found
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[])['workspace'])
    data['people'] = {pid: row for pid, row in data['people'].items() if pid in (person, somebody)}
    for generate in (greedy_generate, cp_sat_generate):
        [placed] = finished_run(generate, data, 1)['additions']
        assert (placed['participant']['person_id'], placed['participant']['team_lead']) == (may, True)


def test_every_of_several_tags_and_not_a_tag_read_the_ids():
    """"All of" and "is not" ask for the tag itself, also when the rule holds one by its name."""
    tags = {'a1': {'name': 'One', 'department_id': 'a', 'members': {'people': ['p']}}, 'a2': {'name': 'Two', 'department_id': 'a', 'members': {'people': ['p']}},
            'b1': {'name': 'ONE', 'department_id': 'b', 'members': {'people': ['q']}}, 'b2': {'name': 'two', 'department_id': 'b', 'members': {'people': ['q']}}}
    assert (tag_ids_named(tags, 'one', 'a'), tag_ids_named(tags, 'one', 'b'), tag_ids_named(tags, 'one')) == (['a1'], ['b1'], ['a1', 'b1'])
    from packages.domain.conditions import evaluate as met, rule_holds
    from packages.domain.time import aware
    data = {'organisation': {'timezone': 'Etc/GMT-2'}, 'tags': tags, 'people': {'p': {'id': 'p', 'tags': ['One', 'Two']}, 'q': {'id': 'q', 'tags': ['One', 'Two']}},
            'policies': [{'id': 'r', 'department_id': 'a', 'definition': {'rule': {'kind': 'max_duties'}, 'scope': {'conditions': {
                'match': 'all', 'conditions': [{'field': 'tags', 'op': op, 'values': ['One', 'a2']}]}}}} for op in ('all', 'any', 'none')]}
    before = {pid: dict(row) for pid, row in data['people'].items()}
    people = data['people']
    with_tags(data)
    assert people == before  # the caller's own rows stay as they were
    start, end = aware('2026-10-05T08:00:00+02:00'), aware('2026-10-05T12:00:00+02:00')
    assert [[met(p['definition']['scope']['conditions'], rule_holds(data, pid, None, start, end)) for pid in ('p', 'q')] for p in data['policies']] == [
        [True, False], [True, False], [False, True]]
    assert with_tags(dict(data))['policies'] == data['policies']  # reading them twice changes nothing
