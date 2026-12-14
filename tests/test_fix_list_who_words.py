"""Fix list wording of who is missing: a noun takes its plural, a person's name never does (sample person and rank
names are synthetic labels, not human names)."""
import json

import pytest

from packages.contracts.rule_catalogue import CATALOGUE_BY_ID, FIX_LIST_WORDS, V2_CATALOGUE_BY_ID
from packages.domain.fix_list_facts import presentation, who_words
from packages.domain.rota_summary import fix_list

PERSON = 'Member 001 (test)'
DATA = {'people': {'p1': {'id': 'p1', 'display_name': PERSON}}, 'categories': {'c1': {'id': 'c1', 'name': 'Fellow'}}}


def one(field, value):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [value]}]}


def test_a_name_is_never_inflected_and_a_noun_is():
    assert who_words(DATA, one('person_ids', 'p1')) == (PERSON, PERSON)
    assert who_words(DATA, one('category_ids', 'c1')) == ('Fellow', 'Fellows')
    # Everyone reads "person" / "people", never "persons".
    assert who_words(DATA, None) == (FIX_LIST_WORDS['person'], FIX_LIST_WORDS['people'])
    assert who_words(DATA, {'match': 'all', 'conditions': []}) == ('person', 'people')


def missing(who, *, shift_ids=('s1',), available=0, required=2,
            template=V2_CATALOGUE_BY_ID['people_per_session']['fix_template'],
            service_name='Clinic A', duty_name='Day duty', weekday=0):
    words = who_words(DATA, who)
    context = {
        'sources': {json.dumps(['r1', 0, None]): {'who_label': words[0], 'who_many': words[1]}},
        'sessions': {sid: {'assignment_type_name': duty_name, 'service_names': [service_name], 'weekday': weekday}
                     for sid in shift_ids},
    }
    evidence = [{'code': 'COVERAGE_GAP', 'rule_id': 'r1',
                 'detail': {'line': 0, 'available': available, 'required': required}}]
    return presentation(context, {}, evidence, set(shift_ids), set(), template, level='must', family='coverage')


def test_the_fix_list_sentence_keeps_a_persons_name_whole():
    shown, sentence = missing(one('person_ids', 'p1'))
    assert shown['detail_line'] == f'1 session · each has 0 of 2 {PERSON}'
    assert sentence.endswith(f'needs 2 more {PERSON}')
    assert PERSON + 's' not in sentence + shown['detail_line']
    shown, sentence = missing(one('category_ids', 'c1'))
    assert shown['detail_line'] == '1 session · each has 0 of 2 Fellows' and sentence.endswith('needs 2 more Fellows')
    shown, sentence = missing(None)
    assert sentence.endswith('needs 2 more people') and 'persons' not in shown['detail_line']


@pytest.mark.parametrize('catalogue_id,template', [
    ('v1:people_per_session', CATALOGUE_BY_ID['people_per_session']['fix_template']),
    ('v1:kind_per_session', CATALOGUE_BY_ID['kind_per_session']['fix_template']),
    ('v2:people_per_session', V2_CATALOGUE_BY_ID['people_per_session']['fix_template']),
])
def test_missing_sentence_verb_agrees_with_session_count(catalogue_id, template):
    _, singular_many = missing(None, shift_ids=('s1',), available=0, required=2, template=template,
                               service_name='Continuity clinic', duty_name='Clinical review shift', weekday=6)
    assert singular_many == 'Sunday Continuity clinic Clinical review session needs 2 more people', catalogue_id

    _, singular_one = missing(one('category_ids', 'c1'), shift_ids=('s1',), available=1, required=2, template=template,
                              service_name='Continuity clinic', duty_name='Clinical review shift', weekday=6)
    assert singular_one == 'Sunday Continuity clinic Clinical review session needs a 2nd Fellow', catalogue_id

    _, plural_many = missing(None, shift_ids=('s1', 's2'), available=0, required=2, template=template,
                             service_name='Continuity clinic', duty_name='Clinical review shift', weekday=6)
    assert plural_many == 'Sundays Continuity clinic Clinical review sessions need 2 more people', catalogue_id

    _, plural_one = missing(one('category_ids', 'c1'), shift_ids=('s1', 's2'), available=1, required=2,
                            template=template, service_name='Continuity clinic', duty_name='Clinical review shift',
                            weekday=6)
    assert plural_one == 'Sundays Continuity clinic Clinical review sessions need a 2nd Fellow', catalogue_id


def test_fix_list_end_to_end_uses_singular_and_plural_verb():
    def build_sentence(shift_ids):
        check = {
            'evaluated_at': '2026-10-04T08:00:00+00:00',
            'findings': [
                {'code': 'COVERAGE_GAP', 'severity': 'error', 'rule_id': 'r1', 'shift_id': sid,
                 'message': 'Needs cover', 'detail': {'line': 0, 'available': 0, 'required': 2},
                 'cause': {'code': 'unfilled', 'eligible_people': 3,
                           'eligible_people_basis': 'potential_cover_known_records'}}
                for sid in shift_ids
            ],
            'fix_list_context': {
                'sources': {json.dumps(['r1', 0, None]): {
                    'kind': 'minimum_cover', 'name': 'Minimum cover', 'line_id': 'l1',
                    'who': {'match': 'all', 'conditions': []}, 'who_label': 'person', 'who_many': 'people',
                    'catalogue_id': 'people_per_session',
                }},
                'people': {},
                'focus_ids': list(shift_ids),
                'person_shift_ids': {},
                'sessions': {
                    sid: {'shift_id': sid, 'service_ids': ['svc1'], 'service_names': ['Continuity clinic'],
                          'location_name': 'Main', 'assignment_type_name': 'Clinical review shift',
                          'weekday': 6, 'locked': False}
                    for sid in shift_ids
                },
                'timezone': 'UTC',
                'weekend_days': [4, 5],
                'workspace': {'id': 'w1', 'starts_on': '2026-10-01', 'ends_on': '2026-10-31'},
            },
        }
        places = {'places_filled': 0, 'places_needed': 2 * len(shift_ids), 'places_open': 2 * len(shift_ids),
                  'sessions': [{'shift_id': sid, 'locked': False} for sid in shift_ids]}
        causes = fix_list(check, places)['causes']
        assert len(causes) == 1
        return causes[0]['sentence']

    assert build_sentence(('s1',)) == 'Sunday Continuity clinic Clinical review session needs 2 more people'
    assert build_sentence(('s1', 's2')) == 'Sundays Continuity clinic Clinical review sessions need 2 more people'
