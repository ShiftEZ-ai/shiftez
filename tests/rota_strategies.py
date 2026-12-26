"""Hypothesis strategies for small synthetic rotas, and the one place their run size is chosen.

A strategy draws a *case*: a plain dict of names, day numbers and wall clocks. `snapshot(case)` turns it into the
evaluator's input. A failure therefore prints a short case that can be pasted into `@example(...)` or `snapshot(...)`.

ROTA_HYPOTHESIS_PROFILE selects the run:
  default   few examples, derandomised, no example database: the same examples on every pull request.
  thorough  20 times the examples from a fresh seed, for scheduled runs. A failure also prints @reproduce_failure.
"""
import copy
import os
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st

from packages.contracts.schemas import PolicyDefinition, TypeDefinition

PROFILES = {'default': 1, 'thorough': 20}
PROFILE = os.environ.get('ROTA_HYPOTHESIS_PROFILE', 'default')
if PROFILE not in PROFILES:
    raise ValueError(f'ROTA_HYPOTHESIS_PROFILE must be one of {sorted(PROFILES)}')

# Wall clocks avoid each zone's skipped and repeated hour, so every case has exactly one meaning.
CLOCKS = {'day': ('08:00', '16:00'), 'late': ('14:00', '22:00'), 'night': ('20:00', '08:00')}
TYPES = tuple(CLOCKS)
ZONE_DAYS = (
    ('Etc/UTC', '2027-06-15'),
    ('Europe/London', '2027-03-27'),       # clocks go forward on the 28th
    ('Europe/London', '2026-10-24'),       # clocks go back on the 25th
    ('America/New_York', '2027-03-13'),
    ('America/New_York', '2026-10-31'),    # clocks go back on the first day of a month
    ('Australia/Lord_Howe', '2027-04-03'),  # a half-hour change
    ('Asia/Kolkata', '2026-12-30'),        # year end, and never a whole-hour offset
    ('Pacific/Kiritimati', '2028-02-28'),  # leap day, 14 hours ahead of UTC
)


def uid(name):
    """The identifier of anything a case names: 'p0' (person), 'd0' (duty) or 'night' (duty type)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'synthetic-rota:' + name))


DEPARTMENT, RANK, CLINIC, ROOM, ROOM_TYPE, ROTA = (
    uid(name) for name in ('department', 'rank', 'clinic', 'room', 'room-type', 'rota'))
ROTA_DAYS = 5


def profile(examples):
    """Settings for one property; `examples` is its size on a pull request."""
    default = PROFILE == 'default'
    return settings(max_examples=examples * PROFILES[PROFILE], derandomize=default, database=None, deadline=None,
                    print_blob=not default, phases=[Phase.explicit, Phase.generate, Phase.shrink],
                    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])


def instant(day, clock, zone):
    """The UTC instant of an unambiguous wall time, resolved without the product's own time helpers."""
    return datetime.combine(day, time.fromisoformat(clock), ZoneInfo(zone)).astimezone(timezone.utc)


def duty_times(case, duty):
    day, kind = duty
    start, end = CLOCKS[kind]
    on = date.fromisoformat(case['first']) + timedelta(days=day)
    return (instant(on, start, case['zone']),
            instant(on + timedelta(days=int(end <= start)), end, case['zone']))


def people_of(case):
    return [uid(f'p{n}') for n in range(case['people'])]



def duty_type_lists():
    return st.lists(st.sampled_from(TYPES), min_size=1, max_size=3, unique=True).map(sorted)


def pair_rules(hours):
    """The limits that bind two duties of one person."""
    return (st.builds(lambda h: {'kind': 'min_rest', 'hours': h}, hours),
            st.builds(lambda a, b: {'kind': 'forbidden_transition', 'from_type_ids': a, 'to_type_ids': b},
                      duty_type_lists(), duty_type_lists()))


def rules(people, *, personal_only=False):
    """Mandatory rules whose meaning an independent reader can state in a line. Each is (rule, scoped person or None)."""
    who = st.none() | st.sampled_from([f'p{n}' for n in range(people)])
    # The gaps between these duties are 4, 6, 10, 12, 16 and 22 hours, give or take a clock change.
    hours = st.sampled_from([1, 5.5, 6, 9.5, 10.5, 11, 12, 13, 15.5, 16.5, 22, 24])
    personal = st.one_of(
        *pair_rules(hours),
        st.builds(lambda t, n: {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': t, 'maximum': n},
                  duty_type_lists(), st.integers(1, 2)),
        st.builds(lambda t, n, h: {'kind': 'rest_after_duty_run', 'assignment_type_ids': t, 'run_days': n, 'hours': h},
                  duty_type_lists(), st.integers(1, 2), hours),
        st.builds(lambda d: {'kind': 'restriction', 'weekdays': sorted(d)}, st.sets(st.integers(0, 6), min_size=1, max_size=3)),
        st.builds(lambda h: {'kind': 'max_hours', 'hours': h, 'window': 'week'}, st.sampled_from([8, 12, 16, 24])),
    )
    staffing = st.one_of(
        st.builds(lambda n: {'kind': 'minimum_cover', 'minimum': n}, st.integers(1, 2)),
        st.builds(lambda n: {'kind': 'maximum_participants', 'maximum': n}, st.integers(1, 2)),
    )
    personal = st.tuples(personal, who).map(list)
    return personal if personal_only else personal | st.tuples(staffing, st.none()).map(list)


def limits():
    """What narrows one rule: the duty type its scope names, and the rota days [from, until) it is in force."""
    dates = st.none() | st.tuples(st.integers(-1, 4), st.integers(0, 6)).filter(lambda pair: pair[0] < pair[1])
    return st.builds(lambda name, on: {'type': name, 'from': on and on[0], 'until': on and on[1]},
                     st.none() | st.sampled_from(TYPES), st.none() | dates)


@st.composite
def cases(draw, *, placed=True, busy=False, borders=False, max_people=3, max_duties=4, max_rules=3):
    """A rota of at most five days. `placed`: some people already hold duties, whether or not the rules allow it.
    `busy`: the first person holds every one of several duties under several personal rules, so rules often bite.
    `borders`: the rotas before and after hold duties too, beside this rota's first and last day, and a rule can name one
    duty type or be in force on some days only. Nothing in those rotas can be changed here."""
    zone, first = draw(st.sampled_from(ZONE_DAYS))
    people = draw(st.integers(1, max_people))
    days = st.sampled_from([0, 4, 1, 3]) if borders else st.integers(0, 3)
    duties = draw(st.lists(st.tuples(days, st.sampled_from(TYPES)), min_size=3 if busy else 1, max_size=max_duties,
                           unique=True).map(sorted))
    around = {}
    if borders:
        beside = draw(st.lists(st.tuples(st.sampled_from([-1, ROTA_DAYS, -2, ROTA_DAYS + 1]), st.sampled_from(TYPES),
                                         st.integers(0, people - 1)), min_size=1, max_size=3, unique=True).map(sorted))
        around = {'neighbours': [list(row) for row in beside], 'limits': draw(st.lists(limits(), min_size=max_rules, max_size=max_rules))}
    return {
        **around,
        'zone': zone, 'first': first, 'people': people, 'duties': [list(d) for d in duties],
        'cover': {kind: draw(st.sampled_from([[0, 1], [1, 1], [1, 2], [2, 2], [1, None]]))
                  for kind in sorted({kind for _, kind in duties} | {kind for _, kind, _ in around.get('neighbours', ())})},
        'rules': draw(st.lists(rules(people, personal_only=busy), min_size=2 if busy else 0, max_size=max_rules)),
        # Whole local days away, each [person, day number].
        'leave': [list(x) for x in draw(st.lists(st.tuples(st.integers(0, people - 1), st.integers(0, 4)),
                                                 max_size=2, unique=True).map(sorted))],
        'placed': [[duty, person] for duty in range(len(duties) if placed else 0)
                   for person in sorted(draw(st.sets(st.integers(0, people - 1), max_size=2)) | ({0} if busy else set()))],
    }


@st.composite
def border_pairs(draw, **shape):
    """A drawn rota whose first person works on both sides of its first or last midnight, under one limit for such a pair
    that often names only one of the two duties. A limit lost between two rotas shows in many of these cases, and in very
    few of the freely drawn ones."""
    case = draw(cases(borders=True, max_duties=1, max_people=2, max_rules=1, **shape))
    here, there = draw(st.sampled_from([(0, -1), (ROTA_DAYS - 1, ROTA_DAYS)]))
    own, other = draw(st.sampled_from(TYPES)), draw(st.sampled_from(TYPES))
    case['duties'] = [[here, own]]
    case['neighbours'] = sorted([[there, other, 0], *(row for row in case['neighbours'] if row[:2] != [there, other])][:2])
    case['cover'] = {kind: case['cover'].get(kind, [1, 1]) for kind in sorted({own, *(kind for _, kind, _ in case['neighbours'])})}
    case['placed'] = [[0, 0]] if shape.get('placed', True) else []
    case['leave'] = []
    case['rules'] = [[draw(st.one_of(*pair_rules(st.sampled_from([11, 13, 16.5, 24])))), None]]
    case['limits'] = [{**draw(limits()), 'type': draw(st.sampled_from([other, own, None]))}]
    return case


def with_ids(rule):
    """A drawn rule names duty types; the contract takes identifiers."""
    return {key: [uid(name) for name in value] if key.endswith('type_ids') else value for key, value in rule.items()}


def policy(name, rule, scope=None, severity='mandatory', **definition):
    return {'id': uid(name), 'name': name, 'kind': rule['kind'], 'department_id': DEPARTMENT, 'status': 'active',
            'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate(
                {'rule': rule, 'scope': scope or {}, 'severity': severity, **definition}).model_dump(mode='json')}


def participant(duty_id, person, start, end):
    return {'id': uid(f'{duty_id}-{person}'), 'person_id': person, 'start': start, 'end': end, 'participation': 'staff',
            'overtime': False, 'fixed': False, 'supervisor_person_id': None}


def own_shifts(data):
    return [shift for shift in data['shifts'] if shift['workspace_id'] == ROTA]


def with_places(data, places):
    """The same rota with exactly these (duty id, person) places, sharing nothing it could change."""
    data = {**data, 'shifts': copy.deepcopy(data['shifts'])}
    for shift in own_shifts(data):
        shift['participants'] = [participant(shift['id'], pid, shift['start'], shift['end'])
                                 for sid, pid in sorted(places) if sid == shift['id']]
    return data


def places_of(data):
    return {(shift['id'], p['person_id']) for shift in own_shifts(data) for p in shift['participants']}


def scoped_policy(case, n, first):
    """The nth drawn rule as stored: its person, the duty type it names and the dates it is in force."""
    rule, who = case['rules'][n]
    limit = narrowing(case, n)
    row = policy(f'rule-{n}', with_ids(rule), {**({'person_id': uid(who)} if who else {}),
                                               **({'assignment_type_id': uid(limit['type'])} if limit.get('type') else {})})
    if limit.get('from') is not None:
        row.update(starts_on=(first + timedelta(days=limit['from'])).isoformat(),
                   ends_on=(first + timedelta(days=limit['until'])).isoformat())
    return row


def narrowing(case, n):
    """What narrows the nth rule. Cover is not a personal limit, and a run already names its own duty types."""
    limit, kind = (case.get('limits') or [{}] * (n + 1))[n], case['rules'][n][0]['kind']
    if kind in {'minimum_cover', 'maximum_participants'}:
        return {}
    return {**limit, 'type': None} if kind in {'max_consecutive_duty_days', 'rest_after_duty_run'} else limit


def snapshot(case):
    """The evaluator and solver input for one case, in the shape `apps.api.snapshots.domain_snapshot` produces."""
    first = date.fromisoformat(case['first'])
    people, since = people_of(case), {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    types = {}
    for kind, (minimum, maximum) in case['cover'].items():
        definition = TypeDefinition(maximum_duration_minutes=960, requirements=[{'minimum': minimum, 'maximum': maximum}]).model_dump(mode='json')
        types[uid(kind)] = {'id': uid(kind), 'department_id': DEPARTMENT, 'name': kind, 'revision': 1, 'definition': definition, **since}
    data = {
        'organisation': {'id': uid('organisation'), 'timezone': case['zone'], 'week_start': 0},
        'department': {'id': DEPARTMENT}, 'departments': {DEPARTMENT: {'id': DEPARTMENT, 'name': 'Synthetic department'}},
        'workspace': {'id': ROTA, 'department_id': DEPARTMENT, 'status': 'draft', 'starts_on': first.isoformat(),
                      'ends_on': (first + timedelta(days=ROTA_DAYS)).isoformat(), 'content_revision': 1,
                      'base_publication_id': None, 'rule_adjustments': [], 'target_overrides': []},
        'people': {pid: {'id': pid, 'display_name': f'Synthetic person {n}', 'active': True, 'inactive_from': None, 'tags': []}
                   for n, pid in enumerate(people)},
        'categories': {RANK: {'id': RANK, 'name': 'Synthetic rank', **since}},
        'services': {CLINIC: {'id': CLINIC, 'name': 'Synthetic clinic', 'mode': 'unspecified', **since}},
        'locations': {ROOM: {'id': ROOM, 'name': 'Synthetic room', 'parent_id': None, 'location_type_id': ROOM_TYPE,
                             'capacity': 1000, **since}},
        'location_types': {ROOM_TYPE: {'id': ROOM_TYPE, 'name': 'Synthetic room type', **since}},
        'types': types,
        **{key: {} for key in ('capabilities', 'programmes', 'rotation_types', 'cohorts', 'resource_pools',
                               'operating_calendars', 'date_sets', 'tags')},
        'memberships': [{'id': uid(f'member-{pid}'), 'person_id': pid, 'department_id': DEPARTMENT, 'category_id': RANK, **since}
                        for pid in people],
        'eligibilities': [{'id': uid(f'eligible-{pid}'), 'person_id': pid, 'service_id': CLINIC, **since} for pid in people],
        **{key: [] for key in ('grants', 'rotations', 'programme_memberships', 'mentorships', 'exceptions', 'closures',
                               'recurring_series', 'wishes', 'scheduling_facts')},
        'availability': [{'id': uid(f'leave-{n}'), 'person_id': uid(f'p{person}'), 'kind': 'approved_leave',
                          'start': instant(first + timedelta(days=day), '00:00', case['zone']).isoformat(),
                          'end': instant(first + timedelta(days=day + 1), '00:00', case['zone']).isoformat()}
                         for n, (person, day) in enumerate(case['leave'])],
        'policies': [scoped_policy(case, n, first) for n in range(len(case['rules']))],
        'shifts': [], 'focus_ids': [], 'generation_options': {}, 'fingerprint': 'synthetic',
    }
    neighbours = case.get('neighbours', [])
    for name, duty in [*((f'd{n}', duty) for n, duty in enumerate(case['duties'])),
                       *((f'n{n}', duty) for n, (*duty, _) in enumerate(neighbours))]:
        start, end = (stamp.isoformat() for stamp in duty_times(case, duty))
        day, kind = duty
        data['shifts'].append({
            'id': uid(name), 'workspace_id': ROTA if name.startswith('d') else uid('rota-before' if day < 0 else 'rota-after'), 'revision': 1, 'start': start, 'end': end, 'cancelled': False,
            'locked': False, 'closed': False, 'series_id': None, 'assignment_type_id': uid(kind), 'type_revision': 1,
            'attributes': {}, 'location_id': ROOM, 'service_ids': [CLINIC], 'participants': [],
            'type_snapshot': {'id': uid(kind), 'name': kind, 'definition': copy.deepcopy(types[uid(kind)]['definition'])}})
        if name.startswith('d'):
            data['focus_ids'].append(uid(name))
    for n, (*_, person) in enumerate(neighbours):
        shift = data['shifts'][len(case['duties']) + n]
        shift['participants'] = [participant(shift['id'], uid(f'p{person}'), shift['start'], shift['end'])]
    return with_places(data, {(uid(f'd{duty}'), uid(f'p{person}')) for duty, person in case['placed']})
