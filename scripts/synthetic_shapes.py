"""Kinds of organisation for the golden department generator, as data: who works, which duties, which rules, what must happen.

Each shape is one group of 20 people, repeated per size (s: one group for two weeks, m: three groups for four weeks).
`roster` counts people by rank. `duties` are (name, start, end, site, weekdays, minimum, maximum).
`lines` are rule lines; `cases` are hand-written placements in the first group that must raise a finding, each with a
near miss that must not. Cases name people by rank and number; `*` marks the named team leader.
One skill has a single holder who cannot work the duty that wants it: that shortage must be reported.
"""
from collections import defaultdict

from scripts.golden_department import BASE, condition, day, number, ref

SHAPE_SIZES = ('micro', 'medium')
SHORTAGE_DAY = 8
WEEK, DAILY, SIX = (0, 1, 2, 3, 4), tuple(range(7)), (0, 1, 2, 3, 4, 5)

SHAPES = {
    'round-the-clock': {
        'unit': 'Fixture ward', 'sites': {'site': 'Fixture ward block'},
        'ranks': {'lead': 'Charge nurse', 'staff': 'Ward nurse'}, 'roster': {'lead': 6, 'staff': 14},
        'skill': 'Fixture line insertion', 'holder': 'staff',
        'duties': {
            'early': ('Early shift', '07:00', '15:00', 'site', DAILY, 3, 4),
            'late': ('Late shift', '15:00', '23:00', 'site', DAILY, 2, 3),
            'night': ('Night shift', '23:00', '07:00', 'site', DAILY, 2, 2),
        },
        'lines': [
            {'rule': 'people_per_session', 'numbers': {'min': 1}, 'rank': 'lead', 'duty': 'night'},
            {'rule': 'duty_spacing', 'numbers': {'min': 11}},
            {'rule': 'consecutive_duty_days', 'numbers': {'max': 3}, 'kind': 'max_consecutive_duty_days',
             'settings': {'assignment_type_ids': ['$night']}},
            {'rule': 'rest_after_duty_run', 'numbers': {'min': 48}, 'kind': 'rest_after_duty_run',
             'settings': {'assignment_type_ids': ['$night'], 'run_days': 3}},
            {'rule': 'weekends_in_a_row', 'numbers': {'max': 1}, 'kind': 'max_consecutive_weekends',
             'settings': {'weekend_start': 5, 'weekend_days': 2}},
            {'rule': 'workload_limit', 'numbers': {'max': 5}, 'measure': 'duties'},
        ],
        'shortage': 'early',
        'cases': [
            ('duty_spacing', 'MIN_REST', [('late', 0, ['staff:0']), ('early', 1, ['staff:0'])],
             [('late', 0, ['staff:0']), ('late', 1, ['staff:0'])]),
            ('consecutive_duty_days', 'CONSECUTIVE_DUTY_DAYS', [('night', d, ['staff:0']) for d in range(4)],
             [('night', d, ['staff:0']) for d in range(3)]),
            ('rest_after_duty_run', 'REST_AFTER_DUTY_RUN',
             [*[('night', d, ['staff:0']) for d in range(3)], ('late', 4, ['staff:0'])],
             [*[('night', d, ['staff:0']) for d in range(3)], ('late', 5, ['staff:0'])]),
            ('weekends_in_a_row', 'CONSECUTIVE_WEEKENDS', [('early', 5, ['staff:0']), ('early', 12, ['staff:0'])],
             [('early', 5, ['staff:0']), ('early', 6, ['staff:0'])]),
            ('workload_limit', 'MAX_DUTIES', [('early', d, ['staff:0']) for d in range(6)],
             [('early', d, ['staff:0']) for d in range(5)]),
            ('people_per_session', 'SCOPED_COVERAGE_GAP', [('night', 2, ['staff:0', 'staff:1'])],
             [('night', 2, ['staff:0', 'lead:0'])]),
        ],
    },
    'multi-site': {
        'unit': 'Fixture outreach team',
        'sites': {'harbour': 'Fixture harbour site', 'hill': 'Fixture hill site', 'valley': 'Fixture valley site'},
        'ranks': {'lead': 'Specialist', 'staff': 'Associate'}, 'roster': {'lead': 7, 'staff': 13},
        'skill': 'Fixture imaging', 'holder': 'staff', 'holder_tag': 'harbour-only', 'tagged': {'harbour-only': ['staff:1']},
        'duties': {
            'harbour-am': ('Harbour morning', '08:00', '12:00', 'harbour', WEEK, 2, 3),
            'harbour-pm': ('Harbour afternoon', '13:00', '17:00', 'harbour', WEEK, 1, 2),
            'hill-am': ('Hill morning', '08:00', '12:00', 'hill', WEEK, 1, 2),
            'hill-pm': ('Hill afternoon', '12:30', '16:30', 'hill', WEEK, 1, 2),
            'valley-day': ('Valley day', '09:00', '15:00', 'valley', WEEK, 2, 3),
        },
        'lines': [
            {'rule': 'people_per_session', 'numbers': {'min': 1}, 'rank': 'lead', 'duty': 'valley-day'},
            {'rule': 'travel_between_places', 'numbers': {'min': 90}, 'kind': 'travel_buffer',
             'settings': {'from_location_id': '$harbour', 'to_location_id': '$hill'}},
            {'rule': 'travel_between_places', 'numbers': {'min': 90}, 'kind': 'travel_buffer',
             'settings': {'from_location_id': '$hill', 'to_location_id': '$harbour'}},
            {'rule': 'workload_limit', 'numbers': {'apply': None}, 'tag': 'harbour-only', 'sites': ['hill', 'valley']},
            {'rule': 'workload_limit', 'numbers': {'max': 6}, 'measure': 'duties'},
        ],
        # The only holder may work at the harbour alone, so the hill cannot be given one.
        'shortage': 'hill-pm',
        'cases': [
            ('travel_between_places', 'TRAVEL_BUFFER', [('harbour-am', 0, ['staff:0']), ('hill-pm', 0, ['staff:0'])],
             [('harbour-am', 0, ['staff:0']), ('harbour-pm', 0, ['staff:0'])]),
            ('travel_between_places', 'TRAVEL_BUFFER', [('hill-am', 0, ['staff:0']), ('harbour-pm', 0, ['staff:0'])],
             [('hill-am', 0, ['staff:0']), ('hill-pm', 0, ['staff:0'])]),
            ('workload_limit', 'RESTRICTION', [('valley-day', 1, ['staff:1'])], [('harbour-am', 1, ['staff:1'])]),
            ('people_per_session', 'SCOPED_COVERAGE_GAP', [('valley-day', 1, ['staff:0', 'staff:2'])],
             [('valley-day', 1, ['staff:0', 'lead:0'])]),
        ],
    },
    'trainee-heavy': {
        'unit': 'Fixture teaching unit', 'sites': {'site': 'Fixture teaching building'},
        'ranks': {'lead': 'Supervisor', 'staff': 'Trainee'}, 'roster': {'lead': 6, 'staff': 14},
        'skill': 'Fixture assessor', 'holder': 'lead',
        'supervised': {'training': 3},
        'duties': {
            'training': ('Supervised session', '08:30', '12:30', 'site', WEEK, 4, 6),
            'review': ('Afternoon review', '13:30', '17:30', 'site', WEEK, 2, 3),
        },
        'lines': [
            {'rule': 'people_per_session', 'numbers': {'min': 2}, 'rank': 'staff', 'duty': 'training'},
            {'rule': 'people_per_session', 'numbers': {'min': 1}, 'rank': 'lead', 'duty': 'review'},
            # Tighter than the duty type's own three trainees per supervisor.
            {'rule': 'supervision', 'numbers': {'max': 2}, 'rank': 'lead', 'duty': 'training'},
            {'rule': 'workload_limit', 'numbers': {'max': 4}, 'rank': 'staff', 'measure': 'duties'},
            {'rule': 'workload_limit', 'numbers': {'apply': None}, 'rank': 'staff',
             'scope': {'weekdays': [2], 'start_time': '13:00', 'end_time': '18:00'}},
        ],
        'shortage': 'review',
        'cases': [
            ('supervision', 'SUPERVISOR_SCOPED_CAPACITY', [('training', 0, ['lead:0', 'staff:0', 'staff:1', 'staff:2'])],
             [('training', 0, ['lead:0', 'staff:0', 'staff:1'])]),
            ('workload_limit', 'MAX_DUTIES', [('training', d, ['lead:0', 'staff:0']) for d in range(5)],
             [('training', d, ['lead:0', 'staff:0']) for d in range(4)]),
            ('workload_limit', 'RESTRICTION', [('review', 2, ['staff:0'])], [('review', 1, ['staff:0'])]),
            ('people_per_session', 'SCOPED_COVERAGE_GAP', [('review', 1, ['staff:0', 'staff:1'])],
             [('review', 1, ['staff:0', 'lead:0'])]),
        ],
    },
    'service-desk': {
        'unit': 'Fixture help desk', 'sites': {'site': 'Fixture town hall'},
        'ranks': {'lead': 'Team leader', 'staff': 'Advisor', 'junior': 'Apprentice'},
        'roster': {'lead': 5, 'staff': 10, 'junior': 5},
        'skill': 'Fixture sign language', 'holder': 'staff',
        'duties': {
            'opening': ('Opening desk', '08:00', '14:00', 'site', SIX, 2, 4),
            'closing': ('Closing desk', '14:00', '20:00', 'site', SIX, 2, 3),
            'sunday': ('Sunday event', '10:00', '16:00', 'site', (6,), 1, 2),
        },
        'lines': [
            {'rule': 'team_leads', 'numbers': {'min': 1, 'max': 1}, 'rank': 'lead', 'duty': 'opening',
             'kind': 'team_lead_requirement', 'settings': {'continuity': 'whole_duty'}},
            {'rule': 'duty_spacing', 'numbers': {'min': 13}},
            {'rule': 'workload_limit', 'numbers': {'max': 24}, 'rank': 'junior', 'measure': 'scheduled_hours'},
            {'rule': 'days_in_a_row', 'numbers': {'max': 5}},
        ],
        'shortage': 'opening',
        'cases': [
            ('team_leads', 'LEAD_GAP', [('opening', 0, ['lead:0', 'staff:0'])], [('opening', 0, ['lead:0*', 'staff:0'])]),
            ('duty_spacing', 'MIN_REST', [('closing', 0, ['staff:0']), ('opening', 1, ['staff:0'])],
             [('closing', 0, ['staff:0']), ('closing', 1, ['staff:0'])]),
            ('workload_limit', 'MAX_HOURS', [('opening', d, ['junior:0']) for d in range(5)],
             [('opening', d, ['junior:0']) for d in range(4)]),
            ('days_in_a_row', 'CONSECUTIVE_DAYS', [('opening', d, ['staff:0']) for d in range(6)],
             [('opening', d, ['staff:0']) for d in range(5)]),
        ],
    },
    # The clocks go forward in New York on Sunday 14 March 2027, day 13 of the rota. A late duty until 21:00 and an
    # early one at 08:00 are 11 hours apart on every other night, and 10 hours apart on that one.
    'rtl-clock-change': {
        'timezone': 'America/New_York',
        'unit': 'وحدة الاستقبال التجريبية', 'sites': {'site': 'المبنى الرئيسي التجريبي'},
        'ranks': {'lead': 'رئيسة المناوبة', 'staff': 'עובדת קבלה'}, 'roster': {'lead': 6, 'staff': 14},
        'skill': 'ترجمة تجريبية', 'holder': 'staff',
        'names': ['عبد الرحمن بن عبد العزيز آل تجربة الطويل جدًا ذو الاسم المركّب المتعدد الأجزاء',
                  'בת־שבע אלישבע כהן־לוי לבית משפחת הדוגמה הארוכה במיוחד',
                  'Dr. نور O\'Example-בן־דוגמה (ثنائي الاتجاه)', 'مُحَمَّدٌ التَّجْرِيبِيُّ'],
        'duties': {
            'early': ('مناوبة صباحية', '08:00', '12:00', 'site', DAILY, 2, 3),
            'late': ('משמרת ערב', '17:00', '21:00', 'site', DAILY, 2, 3),
            'night': ('مناوبة ليلية', '22:00', '06:00', 'site', DAILY, 1, 1),
        },
        'lines': [
            {'rule': 'people_per_session', 'numbers': {'min': 1}, 'rank': 'lead', 'duty': 'late'},
            {'rule': 'duty_spacing', 'numbers': {'min': 11}},
            {'rule': 'workload_limit', 'numbers': {'max': 6}, 'measure': 'duties'},
        ],
        'shortage': 'early',
        'cases': [
            ('duty_spacing', 'MIN_REST', [('late', 12, ['staff:0']), ('early', 13, ['staff:0'])],
             [('late', 11, ['staff:0']), ('early', 12, ['staff:0'])]),
            ('people_per_session', 'SCOPED_COVERAGE_GAP', [('late', 1, ['staff:0', 'staff:1'])],
             [('late', 1, ['staff:0', 'lead:0'])]),
        ],
    },
}


def cast(shape, days, first, rng):
    """One group's 20 people: who holds which rank, who is away, and the names the cases use for them."""
    ranks = [rank for rank, count in shape['roster'].items() for _ in range(count)]
    rng.shuffle(ranks)
    staff, roles, count = {}, {}, defaultdict(int)
    for n, rank in enumerate(ranks):
        key = f'p{first + n:03}'
        staff[key] = {'rank': rank, 'tags': [], 'skills': ['supervising'] if rank == 'lead' and 'supervised' in shape else [],
                      'availability': []}
        roles[f'{rank}:{count[rank]}'] = key
        count[rank] += 1
    for tag, members in shape.get('tagged', {}).items():
        for member in members:
            staff[roles[member]]['tags'].append(tag)
    if first == 0:
        holder = staff[roles[f"{shape['holder']}:{count[shape['holder']] - 1}"]]
        holder['skills'].append('wanted')
        if 'holder_tag' in shape:
            holder['tags'].append(shape['holder_tag'])
        else:
            holder['availability'].append([SHORTAGE_DAY - 1, SHORTAGE_DAY + 4, '00:00', '00:00', 'recorded_leave'])
    # Two more people have a short leave. They are not the ones the cases place.
    for role in rng.sample([f'staff:{n}' for n in range(3, count['staff'] - 1)], 2):
        start = rng.randrange(days - 2)
        staff[roles[role]]['availability'].append([start, start + rng.randint(1, 2), '00:00', '00:00', 'recorded_leave'])
    return staff, roles


def build_shape(build, name, groups, rng, varied):
    """Add one shape's commands. `rng` picks who is who and who is away; a varied set also lowers some minimums."""
    shape, spec, days = SHAPES[name], build.spec, build.days
    if build.timezone != shape.get('timezone', build.timezone):
        raise ValueError(f"The {name} shape needs an organisation in {shape['timezone']}: "
                         f"python scripts/manage.py init-demo --timezone {shape['timezone']}")
    for key, title in shape['ranks'].items():
        build.catalogue(key, 'categories', name=title, **BASE)
    build.catalogue('wanted', 'capabilities', name=shape['skill'], **BASE)
    if 'supervised' in shape:
        build.catalogue('supervising', 'capabilities', name='Fixture supervision', **BASE)
    build.catalogue('space', 'location_types', name='Fixture room', **BASE)
    for key, title in shape['sites'].items():
        build.catalogue(key, 'locations', name=title, location_type_id='$space', capacity=1000, **BASE)
    for key, duty in shape['duties'].items():
        definition = {'requirements': [{'minimum': 1}]}
        if per_supervisor := shape.get('supervised', {}).get(key):
            definition['supervision'] = {'trainee_category_ids': ['$staff'], 'capability_id': '$supervising',
                                         'trainees_per_supervisor': per_supervisor}
        build.catalogue(key, 'assignment_types', name=duty[0], definition=definition, **BASE)

    def person_name(key, profile):
        n, names = int(key[1:]), shape.get('names')
        return f"{names[n % len(names)] if names else shape['ranks'][profile['rank']]} {n + 1:03} (test)"

    for group in range(groups):
        prefix = f'clinic-{group}'
        build.catalogue(prefix, 'services', name=f"{shape['unit']} {group + 1}", **BASE)
        for site, title in shape['sites'].items():
            build.catalogue(f'{prefix}-{site}', 'locations', name=f'{title} {group + 1}', location_type_id='$space',
                            parent_id=ref(site), capacity=20, **BASE)
        staff, roles = cast(shape, days, group * 20, rng)
        spec['people'].update(staff)
        build.hire(prefix, staff, person_name)
        if group == 0:
            first_group = roles
        for key, (title, start, end, site, weekdays, minimum, maximum) in shape['duties'].items():
            # A duty that ends the next morning cannot start on the last day of the rota.
            build.series(f'{prefix}-{key}', key, prefix, f'{prefix}-{site}', (start, end), weekdays,
                         [day(days - 1)] if end < start else [], f'{title} {group + 1}')
            if varied:
                minimum = rng.randint(max(1, minimum - 1), minimum)
            build.line('people_per_session', f'{prefix}-{key}', {'min': number(minimum), 'max': number(maximum)},
                       where=condition(service_ids=[ref(prefix)], assignment_type_ids=[ref(key)]))

    for n, line in enumerate(shape['lines']):
        who = {**({'category_ids': [ref(line['rank'])]} if 'rank' in line else {}),
               **({'tags': [line['tag']]} if 'tag' in line else {})}
        where = {**({'assignment_type_ids': [ref(line['duty'])]} if 'duty' in line else {}),
                 **({'location_ids': [ref(site) for site in line['sites']]} if 'sites' in line else {})}
        period = {'measure': line['measure'], 'period': {'kind': 'calendar_week'}} if 'measure' in line else {}
        build.line(line['rule'], f'shape-{n}', {key: number(value) for key, value in line['numbers'].items()},
                   who=condition(**who) if who else None, where=condition(**where) if where else None,
                   kind=line.get('kind'), settings=line.get('settings'), **period, **line.get('scope', {}))
    wanted = condition(service_ids=['$clinic-0'], assignment_type_ids=[ref(shape['shortage'])])
    wanted['conditions'].append({'field': 'date', 'op': 'is', 'value': day(SHORTAGE_DAY)})
    build.line('people_per_session', 'shortage', {'target': number(1, 'high')},
               who=condition(capability_ids=['$wanted']), where=wanted)
    build.activate_rules()

    def placed(rows):
        return [(f'clinic-0-{key}', offset, [(first_group[role.rstrip('*')], role.endswith('*')) for role in people])
                for key, offset, people in rows]

    spec['expect'].update(
        shortages={f"clinic-0-{shape['shortage']}": {'day': SHORTAGE_DAY, 'count': 1}},
        cases=[{'rule': rule, 'code': code, 'breach': placed(breach), 'near_miss': placed(near_miss)}
               for rule, code, breach, near_miss in shape['cases']])
