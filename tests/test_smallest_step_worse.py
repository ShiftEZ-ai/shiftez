"""One step worse stops a change of a published rota, for every rule that is always mandatory (#4952)."""
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS
from packages.domain.published_problems import compare_with_published
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations, index_person_rows
from .test_handover_overlap import activate, handover
from .test_rule_catalogue_api import approve, line, propose


def own(data):
    return sorted((sh for sh in data['shifts'] if sh['id'] in data['focus_ids']), key=lambda sh: sh['start'])


def moved(shift, *, start=0, end=0):
    """One minute is the smallest step a duty can be moved by."""
    for row in (shift, *shift['participants']):
        for key, minutes in (('start', start), ('end', end)):
            row[key] = (aware(row[key]) + timedelta(minutes=minutes)).isoformat()


def booked(shift, person, **values):
    shift['participants'].append({**shift['participants'][0], 'id': str(uuid4()), 'person_id': person, **values})


def safety_case(h, kind):
    """(a rota that breaks the rule, how the smallest step makes it worse, the finding's code)."""
    first, second, third = h.seed['people'][:3]
    whom = {'person_id': first}
    rota, code = h.workspace(), None

    def duty(rota, day, start='08:00', end='12:00', people=(first,), **values):
        return h.shift(rota, f'2026-10-{day:02}T{start}:00+02:00', f'2026-10-{day:02}T{end}:00+02:00',
                       people=list(people), **values)['workspace']

    if kind == 'restriction':
        h.policy({'kind': kind, 'weekdays': [6], 'start_time': '11:00', 'end_time': '14:00'}, whom)
        rota, code = duty(rota, 4, seed_restricted=True), 'RESTRICTION'  # the app places nobody there
        worse = lambda data: moved(own(data)[0], end=1)
    elif kind == 'min_rest':
        h.policy({'kind': kind, 'hours': 24}, whom)
        rota, code = duty(duty(rota, 4), 5), 'MIN_REST'
        worse = lambda data: moved(own(data)[1], start=-1)
    elif kind in ('forbidden_transition', 'max_consecutive_duty_days'):
        types = [h.seed['type']]
        h.policy({'kind': kind, **({'from_type_ids': types, 'to_type_ids': types} if kind == 'forbidden_transition'
                                   else {'assignment_type_ids': types, 'maximum': 1})}, whom)
        code = 'FORBIDDEN_TRANSITION' if kind == 'forbidden_transition' else 'CONSECUTIVE_DUTY_DAYS'
        rota = duty(duty(duty(rota, 4), 5), 6, people=(second,))
        worse = lambda data: own(data)[2]['participants'][0].update(person_id=first)
    elif kind == 'rest_after_duty_run':
        h.policy({'kind': kind, 'assignment_type_ids': [h.seed['type']], 'run_days': 2, 'hours': 48}, whom)
        rota, code = duty(duty(duty(rota, 4), 5), 7), 'REST_AFTER_DUTY_RUN'
        worse = lambda data: moved(own(data)[2], start=-1)
    elif kind == 'minimum_cover':
        h.policy({'kind': kind, 'minimum': 3})
        rota, code = duty(rota, 4, people=(first, second)), 'SCOPED_COVERAGE_GAP'
        worse = lambda data: own(data)[0]['participants'].pop()
    elif kind == 'maximum_participants':
        h.policy({'kind': kind, 'maximum': 1})
        rota, code = duty(rota, 4, people=(first, second)), 'SCOPED_PARTICIPANT_LIMIT'
        worse = lambda data: booked(own(data)[0], third)
    elif kind == 'team_lead_requirement':
        approve(h, propose(h, 'team_leads', [line(numbers={'min': {'value': 2, 'level': 'mandatory'},
                                                           'max': {'value': 3, 'level': 'mandatory'}})])['record'])
        start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
        rota = h.shift(rota, start, end, people=[{'person_id': pid, 'start': start, 'end': end, 'team_lead': pid == first}
                                                 for pid in (first, second)])['workspace']
        code = 'LEAD_GAP'
        worse = lambda data: [p.update(team_lead=False) for p in own(data)[0]['participants']]
    elif kind == 'supervision_limit':
        typ = h.configure('assignment_types', {'name': 'Synthetic named supervision', 'starts_on': '2020-01-01',
            'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 5, 'require_pairing': True}}})['record']
        h.policy({'kind': kind, 'mode': 'capacity', 'maximum': 0}, {'person_id': second})
        start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
        rota = h.shift(rota, start, end, typ=typ['id'], people=[
            {'person_id': first, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': second},
            {'person_id': second, 'start': start, 'end': end, 'participation': 'supervisor'}])['workspace']
        code = 'SUPERVISOR_SCOPED_CAPACITY'

        def worse(data):
            twin = str(uuid4())
            data['people'][twin] = {**data['people'][first], 'id': twin}
            for key in ('memberships', 'eligibilities', 'grants'):
                data[key] += [{**row, 'id': str(uuid4()), 'person_id': twin} for row in data[key] if row['person_id'] == first]
            data['_person_rows'] = index_person_rows(data)
            session = own(data)[0]
            learner = next(p for p in session['participants'] if p['person_id'] == first)
            session['participants'].append({**learner, 'id': str(uuid4()), 'person_id': twin})
    else:
        assert kind == 'handover_overlap', kind
        row = handover(h, departure='19:00', arrival='23:40')
        activate(h, row)  # at least 15 minutes together; they have 14
        rota = duty(rota, 4, '19:00', '23:54')
        rota = h.shift(rota, '2026-10-04T23:40:00+02:00', '2026-10-05T05:00:00+02:00', people=[second],
                       typ=row['settings'][kind]['to_type_id'])['workspace']
        code = 'HANDOVER_OVERLAP'
        worse = lambda data: moved(own(data)[0], end=-1)
    return h.snapshot(rota), worse, code


@pytest.mark.parametrize('kind', sorted(ALWAYS_MANDATORY_KINDS))
def test_the_smallest_step_worse_stops_for_every_safety_kind(h, kind):
    """Real findings of the validator: the published rota breaks the rule, and the change makes it one step worse."""
    data, worse, code = safety_case(h, kind)
    changed = deepcopy(data)
    worse(changed)

    def broken(rota):
        rota = {**rota, '_published_sessions': own(data), '_published_session_checks': set(data['focus_ids']), '_staged_absences': (),
                'person_rule_subjects': set(rota['people'])}
        check = compare_with_published(rota, evaluate(rota, explain_findings=False, _skip_rounds=True))
        return [bool(f.get('already_published')) for f in finding_observations(check) if f['code'] == code and f['severity'] == 'error']

    # Unchanged, it has nothing new: the case fails for its step and for nothing else.
    assert broken(deepcopy(data)) and all(broken(deepcopy(data)))
    assert False in broken(changed), 'the worse finding stops the change'
