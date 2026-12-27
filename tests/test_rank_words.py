"""A rule's sentence names every rank of the rule, or a range of the stored order that holds exactly those ranks."""
import re

import pytest
from hypothesis import given, strategies as st

from packages.domain.rule_explainer import explain_rules

LADDER = ['Resident R1', 'Resident R2', 'Resident R3', 'Resident R4', 'Fellow', 'Consultant']


def ranks(*rows):
    """A rank catalogue from names, or (name, order) and (name, order, more fields); ids are the positions."""
    result = {}
    for index, row in enumerate(rows):
        name, order, more = (*row, {})[:3] if isinstance(row, tuple) else (row, index, {})
        result[str(index)] = {'id': str(index), 'department_id': 'dept', 'name': name, 'sort_order': order,
                              'starts_on': '2020-01-01', 'ends_on': None, **more}
    return result


def explained(categories, ids, rule=None, **scope):
    policy = {'id': 'rule', 'name': 'Rule', 'revision': 1, 'department_id': 'dept', 'kind': 'x', 'status': 'active',
              'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': {
                  'rule': rule or {'kind': 'max_consecutive_days', 'maximum': 5}, 'severity': 'mandatory',
                  'scope': {**({'category_ids': ids} if ids else {}), **scope}}}
    data = {'organisation': {'timezone': 'UTC'}, 'people': {}, 'categories': categories, 'policies': [policy],
            'workspace': {'id': 'rota', 'department_id': 'dept', 'starts_on': '2026-03-02', 'ends_on': '2026-03-30'}}
    return explain_rules(data, permitted_people=())['rules'][0]['sentences'][0]


@pytest.mark.parametrize('categories,ids,who', [
    # Neighbours in the stored order fold; the rule's own order does not matter.
    (ranks(*LADDER), '0123', 'Resident R1 to R4'),
    (ranks(*LADDER), '3120', 'Resident R1 to R4'),
    (ranks(*LADDER), '01', 'Resident R1 and Resident R2'),
    (ranks(*LADDER), '4', 'Fellow'),
    (ranks(*LADDER), '', 'Everyone'),
    (ranks(*LADDER), '012345', 'Resident R1 to Consultant'),
    (ranks(*LADDER), '345', 'Resident R4 to Consultant'),
    # A gap is never covered, and no rank is lost beside a Fellow and a Consultant.
    (ranks(*LADDER), '450', 'Resident R1, Fellow, and Consultant'),
    (ranks(*LADDER), '45', 'Fellow and Consultant'),
    (ranks(*LADDER), '01245', 'Resident R1 to R3, Fellow, and Consultant'),
    (ranks(*LADDER), '013', 'Resident R1, Resident R2, and Resident R4'),
    # The order decides, not the names: R4 stands between R1 and R2 here, and a department may list seniors first.
    (ranks(('Resident R1', 1), ('Resident R2', 3), ('Resident R3', 4), ('Resident R4', 2)), '012',
     'Resident R1, Resident R2, and Resident R3'),
    (ranks('Charge nurse', 'Ward nurse', 'Healthcare assistant', 'Student'), '012', 'Charge nurse to Healthcare assistant'),
    # Another language, and numbers that would read as another rank.
    (ranks('رئيسة المناوبة', 'ممرضة', 'متدربة'), '012', 'رئيسة المناوبة to متدربة'),
    (ranks('Assistenzarzt', 'Facharzt', 'Oberarzt', 'Chefarzt'), '123', 'Facharzt to Chefarzt'),
    (ranks('Grade 1', 'Grade 2', 'Grade 3', '3'), '012', 'Grade 1 to Grade 3'),
    # No usable order: the default for every rank, a shared place, or an old record without one.
    (ranks(*((name, 1000) for name in LADDER)), '3012', 'Resident R4, Resident R1, Resident R2, and Resident R3'),
    (ranks(('A', 1), ('B', 2), ('C', 2), ('D', 3), ('E', 4), ('F', 5)), '012345', 'A, B, C, and D to F'),
    (ranks(('A', 1), ('B', 2), ('C', 3), ('D', None)), '012', 'A, B, and C'),
    # A retired rank is a rank of the rule, and a gap when it is not in the rule.
    (ranks('A', ('B', 1, {'active': False, 'ends_on': '2021-01-01'}), 'C', 'D'), '0123', 'A to D'),
    (ranks('A', ('B', 1, {'active': False, 'ends_on': '2021-01-01'}), 'C', 'D'), '023', 'A, C, and D'),
    # Ranks that share a name, with and without codes that tell them apart, and ranks that are gone.
    (ranks('Fellow', 'Fellow', 'Consultant'), '02', 'Consultant and 1 of 2 ranks named Fellow'),
    (ranks('Fellow', 'Fellow', 'Consultant'), '01', '2 ranks named Fellow'),
    (ranks(('Fellow', 0, {'short_code': 'F1'}), ('Fellow', 1, {'short_code': 'F2'}), 'Consultant'), '02',
     'Fellow F1 and Consultant'),
    (ranks(*LADDER), '4x', 'Fellow and an unavailable rank'),
    (ranks(*LADDER), 'xy', '2 unavailable ranks'),
])
def test_the_sentence_tells_exactly_the_ranks_of_the_rule(categories, ids, who):
    sentence = explained(categories, list(ids))
    assert sentence['who'] == who
    assert sentence['text'] == f'{who}: at most 5 days in a row (2 March 2026–29 March 2026, every day).'


@pytest.mark.parametrize('ids,minimum,phrase', [
    ('', 2, 'at least 2 people per session'),
    ('', 1, 'at least 1 person per session'),
    ('5', 1, 'at least 1 person with rank Consultant per session'),
    ('5', 10, 'at least 10 people with rank Consultant per session'),
    ('45', 2, 'at least 2 people with rank Fellow or Consultant per session'),
    ('0123', 2, 'at least 2 people with rank Resident R1 to R4 per session'),
    ('x', 2, 'at least 2 people with an unavailable rank per session'),
])
def test_cover_counts_people_and_makes_no_noun_from_a_rank(ids, minimum, phrase):
    sentence = explained(ranks(*LADDER), list(ids), {'kind': 'minimum_cover', 'minimum': minimum})
    assert f': {phrase} (' in sentence['text']


def test_excluded_and_supervised_ranks_use_the_same_words():
    excluded = explained(ranks(*LADDER), [], conditions={'match': 'all', 'conditions': [
        {'field': 'category_ids', 'op': 'none', 'values': list('450')}]})
    assert 'ranks are not Resident R1, Fellow, and Consultant' in excluded['text']
    supervised = explained(ranks(*LADDER), [], {'kind': 'supervision_limit', 'mode': 'allowed_ranks',
                                                'trainee_category_ids': list('0123')})
    assert supervised['number'] == 'supervision applies to Resident R1 to R4'


NAMES = ['Resident R1', 'Resident R2', 'Resident R3', 'R3', 'Fellow', 'fellow', 'Senior fellow', 'Consultant', 'ممرضة', 'Grade 2']


@given(rows=st.lists(st.tuples(st.sampled_from(NAMES), st.one_of(st.integers(0, 9), st.sampled_from([None, 1000])),
                               st.fixed_dictionaries({'short_code': st.sampled_from(['', 'A', 'B'])})), max_size=9),
       chosen=st.sets(st.integers(0, 11)))
def test_every_rank_is_told_and_no_other(rows, chosen):
    from packages.domain.rank_words import rank_parts

    categories = ranks(*rows)
    ids = [str(index) for index in sorted(chosen)]
    named, counted = rank_parts(categories, ids)
    labels = {}
    for ident, row in categories.items():
        labels.setdefault(row['name'].casefold(), []).append(ident)
        labels.setdefault(f"{row['name']} {row['short_code']}".casefold().strip(), []).append(ident)
    labels = {label: set(found) for label, found in labels.items()}

    def only(label):
        found = labels[label.casefold()]
        assert len(found) == 1, f'{label} could be {len(found)} ranks'
        return next(iter(found))

    told = []
    for part in named:
        first, to, last = part.partition(' to ')
        if not to:
            told.append(only(part))
            continue
        # Read a short end as a reader would: a rank of that name, else the first name's family.
        if last.casefold() not in labels:
            last = f"{first.rpartition(' ')[0]} {last}"
        low, high = (categories[only(label)]['sort_order'] for label in (first, last))
        told.extend(ident for ident, row in categories.items() if low <= row['sort_order'] <= high)
    unnamed = set(ids) - set(told)
    assert len(told) == len(set(told)) and set(told) <= set(ids)
    for part in counted:
        if match := re.fullmatch(r'(?:(\d+) of )?(\d+) ranks named (.+)', part):
            share, total, label = match.groups()
            same = labels[label.casefold()]
            assert len(same) == int(total) and len(same & unnamed) == int(share or total)
            unnamed -= same
        else:
            assert part == ('an unavailable rank' if len(unnamed - categories.keys()) == 1
                            else f'{len(unnamed - categories.keys())} unavailable ranks')
            unnamed &= categories.keys()
    assert not unnamed
