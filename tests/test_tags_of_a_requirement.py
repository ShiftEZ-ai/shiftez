"""What a session requires of its people by a tag: who may lead, who covers it, who triggers cover. The tag is meant whether
it is named or given by its id, and an older draft answers like a new one when the tag was made since."""
import pytest

from packages.contracts.rule_catalogue import PRIMITIVE_CONDITION_FIELDS
from packages.domain.conditions import with_tags
from packages.domain.validation import evaluate
from .engine_runs import cp_sat_generate, finished_run, greedy_generate
from .test_one_reach_answer import among, tree
from .test_tags_of_two_departments import NAME
from .test_team_lead import lead_codes, lead_type

ONE = {'requirements': [{'minimum': 1, 'maximum': 1}]}
LEAD = {'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': []}
OPS = pytest.mark.parametrize('op', ['any', 'all', 'none', 'is_not'])


def crew(h, person):
    return h.command('admin', 'catalogue.create', {'catalogue': 'tags', 'reason': 'Synthetic', 'value': {'name': NAME, 'labels': ['people']},
                                                   'members': {'add': [{'kind': 'people', 'id': person}], 'remove': []}})['record']['id']


def asks(op, value):
    return tree({'field': 'tags', 'op': op, 'value': {'kind': 'absolute', 'value': value}} if op == 'is_not' else {**among('tags', value), 'op': op})


@OPS
@pytest.mark.parametrize('way', ['id', 'name'])
def test_a_duty_types_own_lead_means_the_tag_by_its_id_and_by_its_name(h, op, way):
    """Only an older duty type has a lead of its own; the app no longer writes one."""
    holder, other = h.seed['people'][:2]
    tag = crew(h, holder)
    typ = lead_type(h, {**LEAD, 'conditions': asks(op, tag if way == 'id' else NAME.upper())}, **ONE)
    may, may_not = (holder, other) if op in ('any', 'all') else (other, holder)
    for person, found in ((may, set()), (may_not, {'LEAD_NOT_QUALIFIED', 'LEAD_GAP'})):
        assert lead_codes(h.snapshot(h.shift(h.workspace(), typ=typ, people=[person])['workspace']), person) == found
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[])['workspace'])
    data['people'] = {pid: row for pid, row in data['people'].items() if pid in (holder, other)}
    for generate in (greedy_generate, cp_sat_generate):
        [placed] = finished_run(generate, data, 1)['additions']
        assert (placed['participant']['person_id'], placed['participant']['team_lead']) == (may, True)


NEEDS = {
    'who may lead': None,
    'who covers it': lambda who: ({'kind': 'minimum_cover', 'minimum': 1}, {'conditions': who}),
    'who triggers cover': lambda who: ({'kind': 'minimum_cover', 'minimum': 1, 'when_conditions': who}, {}),
    'who a recommended limit is for': lambda who: ({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'conditions': who}),
}


@OPS
@pytest.mark.parametrize('need', NEEDS)
def test_an_older_draft_reads_a_tag_made_since_like_a_new_one(h, need, op):
    people, who = h.seed['people'][:2], asks(op, NAME)
    if NEEDS[need]:
        typ, policy = None, h.policy(*NEEDS[need](who), severity='advisory' if 'recommended' in need else 'mandatory')
    else:
        typ, policy = lead_type(h, {**LEAD, 'conditions': who}, **ONE), None

    def rota(person):
        w = h.workspace()
        for day in ('2026-10-05', '2026-10-06') if 'limit' in need else ('2026-10-05',):
            w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', typ=typ, people=[person])['workspace']
        return w

    def said(w, person):
        data = h.snapshot(w)
        return sorted({f['code'] for f in evaluate(data)['findings'] if f.get('rule_id') == policy['id']} if policy else lead_codes(data, person))
    older = [(rota(person), person) for person in people]
    crew(h, people[0])
    answers = [said(*draft) for draft in older]
    assert answers == [said(rota(person), person) for person in people]
    assert answers[0] != answers[1]  # the tag makes the difference


def test_every_condition_of_every_kind_of_rule_reads_a_tag_by_its_name():
    """A new condition field is covered as soon as the catalogue has it."""
    fields = [(kind, name, many) for kind, found in PRIMITIVE_CONDITION_FIELDS.items() for name, many in found.items()]
    assert {('minimum_cover', 'credit_conditions', False), ('staffing_combinations', 'groups', True)} <= {*fields}

    def value(many):
        return [tree(among('tags', NAME.upper()))] if many else tree(among('tags', NAME.upper()))

    def read(found, many):
        return (found[0] if many else found)['conditions'][0]['values']
    for kind, name, many in fields:
        settings = {kind: {name: value(many)}}
        rules = [{'kind': kind, name: value(many)}, {'kind': 'catalogue', 'id': 'x', 'settings': settings, 'lines': [{'id': 'l', 'settings': settings}]}]
        data = with_tags({'tags': {'mine': {'name': NAME, 'department_id': 'a', 'members': {}}, 'theirs': {'name': NAME, 'department_id': 'b', 'members': {}}},
                          'people': {}, 'policies': [{'id': str(n), 'department_id': 'a', 'definition': {'rule': rule, 'scope': {}}} for n, rule in enumerate(rules)]})
        own, stored = (policy['definition']['rule'] for policy in data['policies'])
        assert [read(row[name], many) for row in (own, stored['settings'][kind], stored['lines'][0]['settings'][kind])] == [['mine']] * 3, (kind, name)
