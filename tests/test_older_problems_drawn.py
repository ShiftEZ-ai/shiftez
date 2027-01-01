"""Drawn rotas and drawn changes: which problems are new, by a judge of its own that counts people hour by hour (#4952).

`judge` knows the principle and the drawn facts, nothing of how the product compares. The ways a rota can change are drawn as
steps: somebody taken off (away or not), somebody new, the lead or a supervisor given to another, a duty of another type or
place, later, longer or shorter, and a change elsewhere."""
import copy
from collections import Counter
from datetime import timedelta
from math import ceil

from hypothesis import given
from hypothesis import strategies as st

from packages.domain.published_problems import compare_with_published
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import ROOM, policy, profile, snapshot, uid, with_places

SINCE = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
SKILL, JUNIOR, ROOM_2 = uid('a skill'), uid('junior'), uid('room two')
CLOCK = {'day': (8, 16), 'late': (14, 22)}
PEOPLE = 6
WAYS = ('off', 'on', 'replace', 'lead', 'no lead', 'under', 'type', 'place', 'later', 'longer', 'shorter')


@st.composite
def rotas(draw):
    """Three duties on three days. The facts are plain numbers: a seat is {'lead': bool, 'under': person or None}."""
    number, yes = lambda *values: draw(st.sampled_from(values)), lambda: draw(st.booleans())
    skilled = {n for n in range(PEOPLE) if yes()}
    case = {'kinds': [number('day', 'late') for _ in range(3)], 'skilled': skilled, 'juniors': {n for n in range(PEOPLE) if n not in skilled and yes()},
            'minimum': number(0, 2, 3), 'maximum': number(None, None, 1, 2), 'skills': number(0, 0, 1, 2), 'leads': number(0, 0, 1, 2), 'most leads': number(None, 1),
            'cap': number(None, 1, 1), 'pairing': yes(), 'rest': number(11, 17, 41), 'most': number(None, 1, 2)}
    case['leads'] = min(case['leads'], case['most leads'] or 2)
    if case['maximum'] is not None:
        case.update(minimum=min(case['minimum'], case['maximum']), skills=min(case['skills'], case['maximum']))

    def supervisor(there):  # mostly somebody who may, and often the same one for several
        able = sorted(set(there) & skilled)
        return number(None, *able[:1] * 4, *able, *there)
    seats = {}
    for duty in range(3):
        there = draw(st.sets(st.integers(0, PEOPLE - 1), max_size=4))
        for person in there:
            seats[duty, person] = {'lead': number(False, False, True), 'under': supervisor(sorted(there - {person})) if person in case['juniors'] else None}
    # From midnight to noon, or all day; also of somebody who is on that day's duty.
    case['away'] = {(person, duty): number(12, 24) for duty, person in sorted(seats) if number(False, False, True)}
    case['published'] = {'seats': seats, 'duties': {duty: {'type': 'own', 'place': 'own', 'start': duty * 24 + CLOCK[kind][0], 'end': duty * 24 + CLOCK[kind][1]}
                                                    for duty, kind in enumerate(case['kinds'])}}
    now, steps = copy.deepcopy(case['published']), []
    for _ in range(number(1, 1, 2)):
        way, duty = number(*WAYS), draw(st.integers(0, 2))
        there = sorted(person for d, person in now['seats'] if d == duty)
        others = [n for n in range(PEOPLE) if n not in there]
        times = now['duties'][duty]
        if way in ('off', 'replace') and there:
            gone = number(*there)
            seat = now['seats'].pop((duty, gone))
            for (d, person), other in now['seats'].items():
                if d == duty and other['under'] == gone and yes():
                    other['under'] = None
            if way == 'replace':
                comes = number(*others)
                now['seats'][duty, comes] = {'lead': seat['lead'], 'under': supervisor([p for p in there if p != gone]) if comes in case['juniors'] else None}
        elif way == 'on' and others:
            comes = number(*others)
            now['seats'][duty, comes] = {'lead': number(False, False, True), 'under': supervisor(there) if comes in case['juniors'] else None}
        elif way in ('lead', 'no lead') and there:
            now['seats'][duty, number(*there)]['lead'] = way == 'lead'
        elif way == 'under' and set(there) & case['juniors'] and len(there) > 1:
            person = number(*sorted(set(there) & case['juniors']))
            now['seats'][duty, person]['under'] = number(*(p for p in there if p != person))
        elif way in ('type', 'place'):
            times[way] = 'other'
        elif way == 'later':
            times.update(start=times['start'] + 1, end=times['end'] + 1)
        elif way in ('longer', 'shorter'):
            times['end'] += 1 if way == 'longer' else -1
        else:
            continue
        steps.append(way)
    return {**case, 'now': now, 'steps': steps}


def judge(case):
    """{(kind of problem, duty or person): {why it is new}}, where the change causes one or makes it worse."""
    was, now, new = case['published'], case['now'], {}
    cap = case['cap']

    def altered(duty):
        a, b = was['duties'][duty], now['duties'][duty]
        return (a['type'], a['place']) != (b['type'], b['place']) or b['start'] < a['start'] or b['end'] > a['end']

    def fresh(duty, person):
        """New to the duty, or with a lead or a supervisor they did not have there."""
        old, seat = was['seats'].get((duty, person)), now['seats'][duty, person]
        return old is None or seat['lead'] and not old['lead'] or seat['under'] not in (None, old['under'])

    def counts(rota, duty, hour, planned=False):
        """Everything the rules of a session count in this hour; in the rota as `planned` nobody is away whom the change takes off."""
        on = {person: seat for (d, person), seat in rota['seats'].items() if d == duty}

        def here(person):
            left = now['seats'].get((duty, person))
            taken = planned and (left is None or on[person]['lead'] and not left['lead'])
            return taken or hour - duty * 24 >= case['away'].get((person, duty), 0)
        present = {person for person in on if here(person)}
        able, trainees = present & case['skilled'], present & case['juniors']
        return {'on': set(on), 'present': present, 'able': able, 'trainees': trainees, 'leads': {p for p in on if on[p]['lead']},
                'unpaired': {p for p in trainees if on[p]['under'] not in able and (on[p]['under'] is not None or case['pairing'])},
                'pairs': {s: {p for p in trainees if on[p]['under'] == s} for s in able}}

    def say(code, key, *reasons):
        for why, true in reasons:
            if true:
                new.setdefault((code, key), set()).add(why)

    for duty, times in now['duties'].items():
        moved = altered(duty)
        for hour in range(times['start'], times['end']):
            here = counts(now, duty, hour)
            old = [counts(was, duty, hour), counts(was, duty, hour, planned=True)] if not moved else []
            somebody = lambda people: any(fresh(duty, person) for person in people)

            def few(code, need, number):
                if number(here) < need:
                    say(code, duty, ('moved', moved), ('fewer', old and number(here) < number(old[0])), ('fewer than planned', old and number(here) < number(old[1])))
            few('COVERAGE_GAP', case['minimum'], lambda c: len(c['present']))
            few('CAPABILITY_GAP', case['skills'], lambda c: len(c['able']))
            few('LEAD_GAP', case['leads'], lambda c: len(c['leads'] & c['present']))
            for code, most, who in (('LEAD_GAP', case['most leads'], here['leads']), ('MAXIMUM_PARTICIPANTS', case['maximum'], here['on'])):
                if most is not None and len(who) > most:
                    say(code, duty, ('moved', moved), ('more', old and len(who) > len(old[0]['leads' if code == 'LEAD_GAP' else 'on'])), ('somebody new', somebody(who)))
            trainees, able = here['trainees'], here['able']
            if len(trainees) > len(able) * (cap or max(len(trainees), 1)):
                needed = ceil(len(trainees) / (cap or max(len(trainees), 1)))
                say('SUPERVISION_GAP', duty, ('moved', moved), ('somebody new', somebody(trainees)), *(
                    (why, len(trainees) > len(then['trainees']) or len(able) < len(then['able']) or needed > ceil(len(then['trainees']) / (cap or max(len(then['trainees']), 1))))
                    for why, then in zip(('fewer', 'fewer than planned'), old)))
            for person in here['unpaired']:
                under = was['seats'].get((duty, person), {}).get('under')
                say('SUPERVISION_PAIRING', duty, ('moved', moved), ('somebody new', fresh(duty, person)), ('was paired', old and person not in old[0]['unpaired']),
                    ('was paired as planned', old and person not in old[1]['unpaired']),
                    ('their supervisor is gone', (duty, under) in was['seats'] and ((duty, under) not in now['seats'] or now['seats'][duty, person]['under'] is None)),
                    ('somebody new', (duty, under) in now['seats'] and fresh(duty, under)))
            for person, taken in here['pairs'].items():
                if cap and len(taken) > cap:
                    say('SUPERVISOR_CAPACITY', duty, ('moved', moved), ('somebody new', somebody({person, *taken})),
                        *(('more', len(taken) > len(then['pairs'].get(person, ()))) for then in old))
            for person in here['on'] - here['present']:
                say('UNAVAILABLE', person, ('moved', moved), ('somebody new', fresh(duty, person)))
    for person in range(PEOPLE):
        mine = {state: sorted(duty for duty, p in rota['seats'] if p == person) for state, rota in (('was', was), ('now', now))}
        if case['most'] is not None and len(mine['now']) > case['most']:
            say('MAX_DUTIES', person, ('more', len(mine['now']) > len(mine['was'])))
        for a, b in zip(mine['now'], mine['now'][1:]):
            rest, before = (rota['duties'][b]['start'] - rota['duties'][a]['end'] for rota in (now, was))
            if rest < case['rest']:
                other = any(was['duties'][d][key] != now['duties'][d][key] for d in (a, b) for key in ('type', 'place'))
                say('MIN_REST', person, ('moved', other), ('somebody new', not {a, b} <= set(mine['was'])), ('fewer', rest < before),
                    ('neighbours now', (a, b) not in zip(mine['was'], mine['was'][1:])))
    return new


def world(case):
    """The same facts as the product reads them."""
    types = {'cover': {kind: [case['minimum'], case['maximum']] for kind in ('day', 'late', 'night')}}
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': PEOPLE, 'rules': [], 'placed': [], 'leave': [],
                     'duties': [[duty, kind] for duty, kind in enumerate(case['kinds'])], **types})
    data['workspace'].update(ends_on='2027-07-12', base_publication_id=uid('publication'))
    data['person_rule_subjects'] = set(data['people'])
    room, rank = data['locations'][ROOM], next(iter(data['categories'].values()))
    data['locations'][ROOM_2] = {**room, 'id': ROOM_2, 'name': 'Synthetic room two'}
    data['categories'][JUNIOR] = {**rank, 'id': JUNIOR, 'name': 'Junior'}
    data['capabilities'] = {SKILL: {'id': SKILL, 'name': 'Synthetic skill', **SINCE}}
    for row in data['memberships']:
        if row['person_id'] in {uid(f'p{n}') for n in case['juniors']}:
            row['category_id'] = JUNIOR
    data['grants'] = [{'id': uid(f'grant-{n}'), 'person_id': uid(f'p{n}'), 'capability_id': SKILL, 'department_id': data['department']['id'],
                       'service_id': None, 'location_id': None, 'assignment_type_id': None, **SINCE} for n in sorted(case['skilled'])]
    data['availability'] = [{'id': uid(f'away-{person}-{duty}'), 'person_id': uid(f'p{person}'), 'kind': 'actual_absence', 'start': f'2027-06-{14 + duty}T00:00:00+00:00',
                             'end': f'2027-06-{14 + duty + until // 24}T{until % 24:02}:00:00+00:00'} for (person, duty), until in case['away'].items()]
    data['policies'] = [policy('rest', {'kind': 'min_rest', 'hours': case['rest']})] + (
        [policy('duties', {'kind': 'max_duties', 'maximum': case['most'], 'window': 'week'})] if case['most'] is not None else [])
    for row in [*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])]:
        row['definition']['requirements'][0]['capabilities'] = [{'capability_id': SKILL, 'minimum': case['skills']}] if case['skills'] else []
        row['definition']['supervision'] = {'trainee_category_ids': [JUNIOR], 'capability_id': SKILL, 'trainees_per_supervisor': case['cap'], 'require_pairing': case['pairing']}
        row['definition']['lead'] = {'minimum': case['leads'], 'maximum': case['most leads'], 'capability_ids': [], 'category_ids': [], 'conditions': None}
    return data


def shifts(data, rota):
    data, first = with_places(data, {(uid(f'd{duty}'), uid(f'p{person}')) for duty, person in rota['seats']}), aware('2027-06-14T00:00:00+00:00')
    for duty, times in rota['duties'].items():
        row = next(row for row in data['shifts'] if row['id'] == uid(f'd{duty}'))
        for part in (row, *row['participants']):
            part.update({key: (first + timedelta(hours=times[key])).isoformat() for key in ('start', 'end')})
        if times['place'] == 'other':
            row['location_id'] = ROOM_2
        if times['type'] == 'other':
            row['assignment_type_id'] = uid('night')
        for seat in row['participants']:
            person = next(n for n in range(PEOPLE) if uid(f'p{n}') == seat['person_id'])
            facts = rota['seats'][duty, person]
            seat.update(team_lead=facts['lead'], supervisor_person_id=None if facts['under'] is None else uid(f"p{facts['under']}"))
    return data


CODES = {'COVERAGE_GAP', 'CAPABILITY_GAP', 'LEAD_GAP', 'MAXIMUM_PARTICIPANTS', 'SUPERVISION_GAP', 'SUPERVISION_PAIRING', 'SUPERVISOR_CAPACITY', 'UNAVAILABLE', 'MAX_DUTIES', 'MIN_REST'}
OF_A_PERSON = {'UNAVAILABLE', 'MAX_DUTIES', 'MIN_REST'}


def product(case):
    """The same question to the product: the rows it shows as (the problems in it, whether they are older)."""
    data = world(case)
    after = shifts(data, case['now'])
    after.update(_published_sessions=shifts(data, case['published'])['shifts'], _published_session_checks=set(data['focus_ids']), _staged_absences=())
    names, rows = {**{uid(f'p{n}'): n for n in range(PEOPLE)}, **{uid(f'd{n}'): n for n in range(3)}}, []
    for shown in compare_with_published(after, evaluate(after, explain_findings=False, _skip_rounds=True))['findings']:
        found = [f for f in finding_observations({'findings': [shown]}) if f['severity'] == 'error']
        assert {f['code'] for f in found} <= CODES, {f['code'] for f in found} - CODES
        if found:
            rows.append(({(f['code'], names[f['person_id'] if f['code'] in OF_A_PERSON else f['shift_id']]) for f in found}, bool(shown.get('already_published'))))
    return rows


def test_the_product_and_the_judge_call_the_same_problems_new():
    seen, why, only, ways = Counter(), Counter(), Counter(), Counter()

    @profile(600)
    @given(rotas())
    def run(case):
        rows, expected = product(case), judge(case)
        new, older = (set().union(*(row for row, there in rows if there == side)) for side in (False, True))
        # A row can show an open place and the skill that is missing with it: it is new if one of the two is.
        wrong = {'new for the product only': [row for row, there in rows if not there and not row & expected.keys()],
                 'new for the judge only': {key: expected[key] for key in expected.keys() - new}}
        assert not any(wrong.values()), {**wrong, 'steps': case['steps']}
        seen['rotas'] += 1
        why.update(set().union(*expected.values()))
        only.update(next(iter(reasons)) for reasons in expected.values() if len(reasons) == 1)
        ways.update((way, 'new' if new else 'older' if older else 'nothing') for way in case['steps'])
        seen.update({f'{code} older' for code, _ in older} | {f'{code} new' for code, _ in new})

    run()
    print('DRAWN', dict(seen), 'WHY', dict(why), 'FOR THIS ALONE', dict(only), sorted(ways.items()), flush=True)
    # The drawing reaches every reason, every kind on both sides, and every way with a new problem and, where that can be, without.
    assert {'moved', 'somebody new', 'fewer', 'fewer than planned', 'more', 'was paired', 'their supervisor is gone', 'neighbours now'} <= set(why)
    # Without one of the three comparisons the product would call some of these older.
    assert {'moved', 'somebody new', 'fewer', 'fewer than planned'} <= set(only)
    assert {f'{code} {side}' for code in CODES for side in ('older', 'new')} <= set(seen)
    assert {(way, 'new') for way in WAYS} | {(way, 'older') for way in WAYS if way not in ('type', 'place')} <= set(ways)
