"""Where a tag is held by its name alone: an older rule with a flat list of tags, a rota frozen
before tags had records, an event that is meant for everybody without a tag, and the People filter."""
from copy import deepcopy

import pytest

from apps.api import models as m, snapshots
from apps.api.db import transaction
from packages.domain.conditions import flat_tags, scope_tree, tag_scope, with_tags
from packages.domain.solver_rules import compatibility_issues
from .engine_runs import LEFT_OPEN, cp_sat_generate, finished_run, greedy_generate
from .test_event_calendar import event_row
from .test_one_notice_per_fault import pages
from .test_one_reach_answer import among, limit, tree
from .test_tags_of_two_departments import DAYS, NAME, broken, other_department, rule, three_duties, two_tags

ONE_A_WEEK = {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}


@pytest.mark.parametrize('rows', [{}, {'listed_only': False, 'per_person': [{'amount': 1}]}], ids=['plain', 'with-rows'])
def test_an_older_rule_with_a_flat_list_of_tags_binds_the_check_and_both_schedulers(h, rows):
    person, somebody, tag = two_tags(h)
    policy = h.policy(ONE_A_WEEK, {'tags': [NAME.lower()]})
    if rows:
        rows['per_person'][0]['person_id'] = somebody
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            row.definition = {**row.definition, **rows}
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    data = three_duties(h, somebody)
    [scope] = [p['definition']['scope'] for p in data['policies'] if p['id'] == policy['id']]
    assert (scope['tags'], flat_tags(scope)) == ([NAME.lower()], [tag])
    assert not compatibility_issues(data)
    assert broken(data, policy) and not broken(three_duties(h, person), policy)
    empty = three_duties(h)
    empty['eligibilities'] = [row for row in empty['eligibilities'] if row['person_id'] == somebody]
    finished_run(greedy_generate, empty, 1, LEFT_OPEN)
    finished_run(cp_sat_generate, empty, 0, LEFT_OPEN)


def test_a_tag_named_like_the_id_of_another_is_not_taken_for_it():
    tags = {'one': {'name': 'two', 'members': {}}, 'two': {'name': 'Other', 'members': {}}}
    for scope in ({'tags': ['one']}, {'conditions': tree(among('tags', 'one'))}):
        [line] = scope_tree(tag_scope({'tags': tags}, scope))['conditions']
        assert (line.get('conditions') or [line])[0]['values'] == ['one']


@pytest.mark.parametrize('status', ['draft', 'published'])
@pytest.mark.parametrize('kept', ['before-tags', 'without-calendars', 'calendars-without-tags'])
@pytest.mark.parametrize('other_tag', [False, True], ids=['no-tags-now', 'another-tag-now'])
@pytest.mark.parametrize('scope', [{'tags': [NAME]}, {'conditions': tree(among('tags', NAME))}], ids=['flat', 'condition'])
def test_a_rota_that_captured_no_tags_compares_the_names(h, monkeypatch, status, kept, scope, other_tag):
    person = h.seed['people'][0]
    if other_tag:
        h.configure('tags', {'name': 'Day crew', 'labels': ['people']})
    policy, w = h.policy(ONE_A_WEEK, scope), h.workspace()
    for day in DAYS[:2]:
        w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', people=[person])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, person).tags = [NAME.upper()]
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        db.get(m.Workspace, w['id']).status = status
    verified = snapshots._verified_baseline

    def frozen(db, workspace):
        baseline, payload = verified(db, workspace)
        payload = {**payload, 'people': deepcopy(payload['people']), 'tags': {}}  # as it was then
        payload['people'][person]['tags'] = [NAME.upper()]
        if kept == 'before-tags':
            del payload['tags']
        elif kept == 'without-calendars':
            db.expunge(baseline)
            baseline.included_sources = [name for name in baseline.included_sources if name != 'calendars']
        return baseline, payload
    monkeypatch.setattr(snapshots, '_verified_baseline', frozen)
    # From before tags had records, the limit goes on by the names, whatever tags there are now. Where the tags are known
    # (captured, or today's in a draft that left them out), a name without a tag is nobody's, and the rule says so.
    known = kept == 'calendars-without-tags' or kept == 'without-calendars' and status == 'draft' and other_tag
    data = h.snapshot(w)
    assert bool(broken(data, policy)) == (not known)
    assert bool(broken(with_tags(dict(data)), policy)) == (not known)  # reading the tags again keeps it


@pytest.mark.parametrize('name', [None, NAME])
def test_an_event_for_everybody_without_a_tag_means_its_own_department(h, name):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Person(organisation_id=h.seed['organisation_id'], display_name='Synthetic stranger', active=True)
        db.add(row)
        db.flush()
        stranger = row.id
    other_department(h, stranger, *([stranger] if name else []))
    mine = h.configure('tags', {'name': NAME, 'labels': ['people']})['record']
    h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': h.seed['people'][1]}], 'reason': 'Synthetic tag'}, mine['id'], mine['revision'])
    none = event_row(h, settings={'blocks_duties': True}, audience={'where': tree({**among('tags', NAME), 'op': 'none'})})
    named = event_row(h, settings={'blocks_duties': True}, audience={'where': tree(among('person_ids', stranger))})
    blocked = {}
    for fact in h.snapshot(h.workspace())['scheduling_facts']:
        if fact.get('event_occurrence_id'):
            blocked.setdefault(fact['event_occurrence_id'], set()).update(fact['data']['line']['who']['conditions'][0]['values'])
    assert h.seed['people'][0] in blocked[none['id']]
    assert not blocked[none['id']] & {stranger, h.seed['people'][1]}
    assert blocked[named['id']] == {stranger}  # whom an event names is meant


def test_people_by_tag_are_the_members_of_the_departments_own_tag(h):
    person, somebody, tag = two_tags(h)

    def found(where):
        answer = h.client('admin').post('/api/bulk/rows', json={'selection': {'collection': 'people', 'where': {'as_of': DAYS[0], **where}},
                                                                'columns': ['display_name', 'tags'], 'offset': 0, 'limit': 50})
        assert answer.status_code == 200, answer.text
        got = answer.json()
        return got['count'], [row['id'] for row in got['rows']]
    for value in (tag, NAME, NAME.lower()):
        assert found({'conditions': tree(among('tags', value))}) == (1, [somebody]), value
        assert found({'filters': {'tags': [value]}}) == (1, [somebody]), value
    count, others = found({'conditions': tree({**among('tags', NAME), 'op': 'none'})})
    assert person in others and somebody not in others and count == len(others)


@pytest.mark.parametrize('way', ['id', 'name'])
def test_the_rule_lines_of_a_person_are_those_of_the_departments_own_tag(h, way):
    person, somebody, tag = two_tags(h)
    line = limit(2, who=tree(among('tags', tag if way == 'id' else NAME)))
    rule(h, limit(9), line)

    def found(pid):
        answer = h.client('coordinator').post('/api/bulk/rows', json={'selection': {'collection': 'policy_lines', 'parent': {
            'collection': 'people', 'selection': {'collection': 'people', 'include_ids': [pid]}}}, 'offset': 0, 'limit': 50})
        assert answer.status_code == 200, answer.text
        return line['id'] in {row['id'] for row in answer.json()['rows']}
    assert (found(somebody), found(person)) == (True, False)


def test_a_flat_list_takes_names_alone_and_a_stored_id_in_it_makes_the_rule_a_damaged_one(h):
    """Auto-schedule plans no rota with a damaged rule. The app cannot save one like this, and every page says it."""
    _, _, tag = two_tags(h)
    h.command('coordinator', 'policy.create', {'name': 'Synthetic limit', 'owner': 'Test', 'source': 'Synthetic source', 'starts_on': '2020-01-01',
                                               'definition': {'rule': ONE_A_WEEK, 'scope': {'tags': [tag]}, 'severity': 'mandatory'}}, status=422)
    policy = h.policy(ONE_A_WEEK, {'tags': [NAME]})
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy['id'])
        row.definition = {**row.definition, 'scope': {**row.definition['scope'], 'tags': [tag]}}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert set(sum(pages(h, h.workspace()).values(), [])) == {'damaged'}
