"""A stored rule that names a people tag its department does not have says so, on the Rules page, on a rota and on Home: a
limit may hold for nobody by that name, for example when only another department has a tag of that name."""
import pytest
from sqlalchemy import delete

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import UNKNOWN_TAG, UNKNOWN_TAG_LINE, UNKNOWN_TAG_RULE
from packages.domain.rule_tags import notices, tag_names
from .test_one_notice_per_fault import pages
from .test_one_reach_answer import among, limit, tree
from .test_tags_of_two_departments import NAME, broken, other_department, rule, three_duties

EFFECT = 'unknown_tag'
RULES = '/api/rules/catalogue?version=2'


def said(h):
    return [n for n in h.get('coordinator', RULES)['rule_notices'] if n['effect'] == EFFECT]


def test_a_mandatory_limit_for_a_tag_that_only_the_other_department_has_says_so_until_the_tag_is_there(h):
    person = h.seed['people'][0]
    other_department(h, person, person)
    line = limit(1, who=tree(among('tags', NAME)))
    policy, rota = rule(h, limit(9), line), h.workspace()
    assert not broken(three_duties(h, person), policy)
    [notice] = said(h)
    assert {key: notice[key] for key in ('rule_id', 'line_id', 'line', 'mandatory', 'message', 'correction')} == {
        'rule_id': policy['id'], 'line_id': line['id'], 'line': 1, 'mandatory': True, 'message': UNKNOWN_TAG.format(name=NAME), 'correction': UNKNOWN_TAG_LINE}
    assert all(EFFECT in effects for effects in pages(h, rota).values()), pages(h, rota)
    # Needs attention can be acknowledged; this cannot.
    issues = [x for x in h.get('coordinator', RULES)['attention'] if x['rule_id'] == policy['id'] and x['kind'] == 'nobody']
    h.command('coordinator', 'rule.acknowledge', {'fingerprints': [x['fingerprint'] for x in issues], 'note': 'Synthetic'})
    assert len(said(h)) == 1
    tag = h.configure('tags', {'name': NAME.upper(), 'labels': ['people']})['record']
    assert not said(h) and not any(EFFECT in effects for effects in pages(h, rota).values())
    h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': person}], 'reason': 'Synthetic tag'}, tag['id'], tag['revision'])
    assert broken(three_duties(h, person), policy)


def test_an_older_kind_of_rule_that_names_a_missing_tag_says_so(h):
    policy = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'conditions': tree(among('tags', NAME))})
    [notice] = said(h)
    assert (notice['rule_id'], notice['line'], notice['mandatory'], notice['correction']) == (policy['id'], None, True, UNKNOWN_TAG_RULE)


@pytest.mark.parametrize('scope', [{'tags': [NAME.lower()]}, {'conditions': tree(among('tags', NAME))}], ids=['flat', 'line'])
@pytest.mark.parametrize('status', ['proposed', 'active', 'retired'])
def test_a_tag_stays_as_long_as_a_rule_names_it_and_a_name_without_one_is_told(h, scope, status):
    """Undoing its creation is the one way a tag's record goes. A rule that names the tag by its name alone stops that too."""
    person, limit_one = h.seed['people'][0], {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}
    tag = h.command('admin', 'catalogue.create', {'catalogue': 'tags', 'reason': 'Synthetic', 'value': {'name': NAME, 'labels': ['people']},
                                                  'members': {'add': [{'kind': 'people', 'id': person}], 'remove': []}})['record']
    if status == 'proposed':
        h.command('coordinator', 'policy.create', {'name': 'Synthetic limit', 'owner': 'Test', 'source': 'Synthetic source', 'starts_on': '2020-01-01',
                                                   'definition': {'rule': limit_one, 'scope': scope, 'severity': 'mandatory'}})
    else:
        policy = h.policy(limit_one, scope)
    if status == 'retired':
        h.command('approver', 'policy.retire', {'reason': 'Synthetic'}, policy['id'], policy['revision'])
    refused = h.command('admin', 'catalogue.undo_create', {'catalogue': 'tags', 'reason': 'Synthetic undo'}, tag['id'], tag['revision'], status=409)
    assert refused['error']['code'] == 'INTEGRITY_CONFLICT'
    if status != 'active':
        return
    rota = three_duties(h, person)
    assert broken(rota, policy) and not said(h)
    with transaction(h.app.state.engine, write=True) as db:  # by hand: the app never leaves the rule like this
        db.execute(delete(m.TagMember).where(m.TagMember.tag_id == tag['id']))
        db.execute(delete(m.Tag).where(m.Tag.id == tag['id']))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert [(n['rule_id'], n['mandatory'], n['message']) for n in said(h)] == [(policy['id'], True, UNKNOWN_TAG.format(name=scope.get('tags', [NAME])[0]))]
    assert all(EFFECT in effects for effects in pages(h, rota['workspace']).values()), pages(h, rota['workspace'])


def row(*lines, **more):
    return {'id': 'r', 'name': 'Rule', 'status': 'active', 'active': True, 'starts_on': '2026-01-01', 'ends_on': None, 'definition': {
        'severity': 'mandatory', 'scope': {}, 'rule': {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'on': True, 'lines': [*lines]}}, **more}


TAGS = {'id-1': 'Night crew', 'id-2': 'Day crew'}


@pytest.mark.parametrize('who,missing', [
    (['Night crew', 'DAY CREW'], []), (['id-1'], []), (['Gone', 'id-1'], ['Gone']), (['gone', 'Also gone'], ['Also gone', 'gone'])])
@pytest.mark.parametrize('op', ['any', 'all', 'none'])
def test_each_missing_name_is_said_once_for_its_line_whatever_the_line_asks(who, missing, op):
    line = limit(2, who=tree({**among('tags', *who), 'op': op}))
    found = notices(row(limit(5), line), TAGS)
    assert [(n['line'], n['message']) for n in found] == [(1, UNKNOWN_TAG.format(name=name)) for name in missing]


def test_only_a_line_of_a_rule_in_force_says_it_and_with_its_own_dates_and_strength():
    who = tree(among('tags', 'Gone'))
    advice = limit(2, who=who, starts_on='2026-03-01', ends_on='2026-04-01')
    advice['numbers'] = {'max': {'value': 2, 'level': 'medium'}}
    [must, may] = notices(row(limit(2, who=who), advice), {})
    assert (must['mandatory'], may['mandatory'], may['starts_on'], may['ends_on']) == (True, False, '2026-03-01', '2026-04-01')
    line = limit(2, who=who)
    off = row(line)
    off['definition']['rule']['on'] = False
    assert [notices(x, {}) for x in (row(line, status='proposed'), row(line, status='retired'), row(line, active=False), off)] == [[], [], [], []]
    assert tag_names(row(line)['definition']) == ['Gone']
