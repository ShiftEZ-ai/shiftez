"""Whoever had a tag when a rota was published is read as having it there, whatever happens to the tag afterwards (#4819).
Nothing more is stored for it: a publication has always held the tags of the people on it, by name."""
import json

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import second_department
from .test_duty_type_reads_today import both, errors_everywhere
from .test_todays_lists import rule_for
from .test_todays_lists_history import SEASON, draft, named
from .test_todays_lists_published import DAYS, LIMITS, catalogue, publication, publish

FIELDS = ('person_ids', 'tags')  # the tag named under "Person", and "Tag is"


def tagged(h, change, person, tag):
    now = catalogue(h, 'tags', tag)
    h.command('admin', 'tag.members', {change: [{'kind': 'people', 'id': person}], 'reason': 'Synthetic'}, tag, now['revision'])


def world(h, *, had, rule=LIMITS['duties']):
    """A tag, one rule for it in each wording, and a draft with three duties of one person who has the tag or not."""
    person = h.seed['people'][0]
    tag = h.configure('tags', {'name': 'synthetic-group', 'labels': ['people']})['record']['id']
    if had:
        tagged(h, 'add', person, tag)
    rules = [rule_for(h, rule, {'conditions': named(field, tag)})['id'] for field in FIELDS]
    return person, tag, rules, draft(h, 'Synthetic rota', DAYS)


def rows(h, made, rules, person):
    """For each wording, whether the quotas page has a row for the person."""
    found = h.client('coordinator').get(f"/api/workspaces/{made['id']}/quotas?format=json").json()['rows']
    return [any(row['policy_id'] == rule and row['person_id'] == person for row in found) for rule in rules]


@both
def test_a_tag_taken_away_before_publishing_is_not_held_against_the_rota(h):
    person, tag, _, made = world(h, had=True)
    tagged(h, 'remove', person, tag)
    made = publish(h, made)
    before = publication(h, made)
    assert not any(errors_everywhere(h, made).values())
    tagged(h, 'add', person, tag)  # given back later: that is for later rotas and for the live coverage
    after = errors_everywhere(h, h.detail(made)['workspace'])
    assert {name for name, found in after.items() if found} == {True, 'coverage page'}, after
    assert publication(h, made) == before


@both
def test_a_tag_given_before_publishing_counts_in_the_rota(h):
    person, tag, rules, made = world(h, had=False, rule={**SEASON, 'comparison': 'maximum', 'amount': 3})
    tagged(h, 'add', person, tag)
    made = publish(h, made)
    assert rows(h, made, rules, person) == [True, True]
    tagged(h, 'remove', person, tag)
    assert rows(h, h.detail(made)['workspace'], rules, person) == [True, True]


def test_a_tag_renamed_before_publishing_or_deleted_later_is_the_same_tag(h):
    person, tag, rules, made = world(h, had=False, rule={**SEASON, 'comparison': 'maximum', 'amount': 3})
    tagged(h, 'add', person, tag)
    now = catalogue(h, 'tags', tag)
    h.configure('tags', {'name': 'synthetic-renamed', 'labels': ['people']}, tag, now['revision'])
    made = publish(h, made)
    assert rows(h, made, rules, person) == [True, True]
    with transaction(h.app.state.engine, write=True) as db:
        db.query(m.TagMember).filter_by(tag_id=tag).delete()
        db.query(m.Tag).filter_by(id=tag).delete()
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert rows(h, h.detail(made)['workspace'], rules, person) == [True, True]


def test_a_tag_of_the_same_name_in_another_department_is_another_tag(h):
    person, tag, rules, made = world(h, had=False, rule={**SEASON, 'comparison': 'maximum', 'amount': 3})
    other = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        theirs = m.Tag(department_id=other, name='synthetic-group', labels=['people'])
        db.add(theirs)
        db.flush()
        db.add(m.TagMember(department_id=other, tag_id=theirs.id, kind='people', member_id=person))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    made = publish(h, made)
    assert rows(h, made, rules, person)[0] is False  # "Tag is" goes by the name alone, here as in every check


def test_a_person_whose_details_were_removed_has_no_name_in_any_answer(h):
    person, tag, rules, made = world(h, had=True, rule={**SEASON, 'comparison': 'maximum', 'amount': 3})
    made = publish(h, made)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Person, person)
        name, row.active, revision = row.display_name, False, row.revision
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    h.command('admin', 'person.anonymise', {'reason': 'Remove former staff details'}, person, revision)
    for path in ('', '/fix-list', '/summary', '/quotas?format=json', '/quotas?format=csv'):
        reply = h.client('coordinator').get(f"/api/workspaces/{made['id']}{path}")
        assert reply.status_code == 200 and name not in reply.text, path
    assert rows(h, h.detail(made)['workspace'], rules, person) == [True, True]


def test_a_publication_without_its_own_record_is_read_as_before():
    from apps.api.publication_rules import bind_issued_tags
    data = {'workspace': {'department_id': 'ours'}, 'people': {'a': {'id': 'a', 'tags': ['Now']}},
            'tags': {'tag': {'id': 'tag', 'name': 'Then', 'members': {'people': ['a'], 'services': ['clinic']}}}}
    for people in (None, {}, [], {'a': None}, {'a': {'tags': 'Then'}}):
        read = json.loads(json.dumps(data))
        bind_issued_tags(read, people, None)
        assert read == data, people
