"""Build and seed one versioned synthetic department through public commands.

Sizes: s (micro, 20 people), m (medium, 60), l (department, 160), xl (stress, 480 with a year of history).
Shapes: clinic (every rule in the catalogue, any size) and those in scripts/synthetic_shapes.py (s or m).
Seed: 0 is the reviewed set. Any other number gives a varied set with the same counts and expected outcomes;
"random" draws one. The seed is always printed, and the same size, shape, seed and timezone repeat the set exactly.

On a local instance (python scripts/manage.py init-demo, then python scripts/dev.py):

    python -m scripts.golden_department --local http://127.0.0.1:8000 --size m --shape multi-site --seed 7

On staging: python -m scripts.golden_department --size l --api-base "$API_BASE"

Use a dedicated synthetic staging department with catalogue v2 and no existing
rotas. Supply existing session and CSRF values in GOLDEN_<ROLE>_SESSION and
GOLDEN_<ROLE>_CSRF for admin, credentialer, coordinator and approver. Sign in
separately as approver. Replay with the same identities and options to resume.
Use a separate department for each set. The receipt prints the draft ID,
input digest and generation options used by the checks.

The seeder waits as long as the server's rate limit asks, so xl takes several minutes.
"""
import argparse
from collections import defaultdict
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import random
import sys
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from scripts.golden_scenarios import PACK, command_key, compile_scenario


PACK_DIR = PACK.with_name('department-v1')
REASON = 'Versioned synthetic department fixture'
START = date(2027, 3, 1)
SIZES = {
    'micro': (1, 14, 0, 12),
    'medium': (3, 28, 0, 30),
    'department': (8, 31, 0, 60),
    'stress': (24, 19, 12, 90),  # 19 days: 1,497 sessions, and one rota holds at most 1,500
}
ALIASES = {'s': 'micro', 'm': 'medium', 'l': 'department', 'xl': 'stress'}
BASE = {'starts_on': '2025-01-01'}
WEEKDAYS = (0, 1, 2, 3, 4)
EVERY_DAY = tuple(range(7))
ROLES = ('admin', 'credentialer', 'coordinator', 'approver')
STREAMS = {
    'early': ('08:00', '12:00', 'room'),
    'mid': ('12:30', '16:30', 'side'),
    'late': ('17:00', '21:00', 'room'),
    'teaching': ('09:00', '13:00', 'side'),
}
RESPONSE = {
    'response-am': ('07:00', '11:00', 'response-room'),
    'response-pm': ('12:00', '16:00', 'response-room'),
    'night': ('20:00', '06:00', 'response-room'),
}


def ref(key):
    return '$' + key


def condition(**fields):
    return {'conditions': [{'field': field, 'op': 'any', 'values': values} for field, values in fields.items()]}


def number(value=None, level='mandatory'):
    return {'level': level, **({'value': value} if value is not None else {})}


def day(offset):
    return (START + timedelta(days=offset)).isoformat()


def catalogue_item(catalogue, **value):
    return {'catalogue': catalogue, 'value': value, 'reason': REASON}


class Builder:
    """Collects the public commands, rule lines and series of one synthetic department."""

    def __init__(self, spec, days, timezone):
        self.spec, self.days, self.timezone, self.zone = spec, days, timezone, ZoneInfo(timezone)
        self.begins, self.ends, self.rules = day(0), day(days), defaultdict(list)
        self._series = []

    def instant(self, offset, clock):
        return datetime.fromisoformat(f'{day(offset)}T{clock}').replace(tzinfo=self.zone).isoformat()

    def add(self, key, role, kind, payload, **metadata):
        self.spec['commands'].append({'key': key, 'role': role, 'kind': kind, 'payload': payload, **metadata})

    def catalogue(self, key, item, **value):
        payload = catalogue_item(item, **value)
        if item == 'recurring_series':
            self._series.append((key, payload['value']))
        else:
            self.add(key, 'admin', 'catalogue.create', payload)

    def bulk_catalogue(self, key, item, records):
        records = list(records)
        self.add(key, 'admin', 'bulk.apply', {'item_kind': 'catalogue.create', 'reason': REASON,
            'items': [{'payload': catalogue_item(item, **value)} for _, value in records]},
            bulk_records=[name for name, _ in records])

    def bulk_apply(self, key, role, items):
        """Apply already-resolved child writes in one public transaction."""
        self.add(key, role, 'bulk.apply', {'reason': REASON, 'items': list(items)})

    def flush_series(self):
        if self._series:
            self.bulk_catalogue('series', 'recurring_series', self._series)
            self._series.clear()

    def line(self, rule, key, numbers, *, who=None, where=None, kind=None, settings=None, **scope):
        entry = {'id': command_key(self.spec, f'line:{rule}:{key}'), 'numbers': numbers,
                 'starts_on': self.begins, 'ends_on': self.ends, **scope}
        if who is not None:
            entry['who'] = who
        if where is not None:
            entry['where'] = where
        if kind is not None:
            entry['settings'] = {kind: settings}
        self.rules[rule].append(entry)

    def series(self, key, duty, service, location, timing, weekdays, excluded=(), name=None):
        start, end = timing
        definition = {'timezone': self.timezone, 'anchor': self.begins, 'service_ids': [ref(service)],
                      'excluded_dates': list(excluded),
                      'days': [{'weekday': weekday, 'start_time': start, 'end_time': end} for weekday in weekdays]}
        self.catalogue(key, 'recurring_series', name=name or f'Fixture {key}', assignment_type_id=ref(duty),
                       location_id=ref(location), starts_on=self.begins, ends_on=self.ends, definition=definition)
        self.spec['series'][key] = [day(offset) for offset in range(self.days)
                               if (START + timedelta(days=offset)).weekday() in weekdays and day(offset) not in excluded]

    def hire(self, prefix, staff, name):
        """One group's people with their ranks, clinic access, skills, training, availability and wishes."""
        self.bulk_catalogue(f'{prefix}-staff', 'people', (
            (key, {'display_name': name(key, profile), 'is_test': True,
                   'tags': profile.get('tags', []),
                   **({'active': False, 'inactive_from': day(profile['last_day'])} if 'last_day' in profile else {})})
            for key, profile in staff.items()))

        memberships = defaultdict(list)
        qualifications = defaultdict(list)
        access_items = defaultdict(list)
        teaching = []
        for key, profile in staff.items():
            start = day(profile['first_day']) if 'first_day' in profile else BASE['starts_on']
            memberships[profile['rank'], start].append(key)
            qualifications['clinic', start].append(key)
            if 'response' in profile:
                qualifications['response', start].append(key)
            for skill in profile.get('skills', []):
                qualifications[skill, start].append(key)
            if programme := profile.get('programme'):
                teaching.append((key, programme, start, profile))

        for (rank, start), members in memberships.items():
            access_items['admin'].append({'item_kind': 'membership.bulk_create', 'payload':
                {'person_ids': [ref(person) for person in members], 'reason': REASON,
                 'category_id': ref(rank), 'starts_on': start}})
        for (qual, start), members in qualifications.items():
            if qual in {'clinic', 'response'}:
                access_items['credentialer'].append({'item_kind': 'eligibility.bulk_create', 'payload':
                    {'person_ids': [ref(person) for person in members], 'reason': REASON,
                     'service_ids': [ref(prefix if qual == 'clinic' else qual)], 'starts_on': start}})
            else:
                access_items['credentialer'].append({'item_kind': 'grant.bulk_create', 'payload':
                    {'person_ids': [ref(person) for person in members], 'reason': REASON,
                     'capability_ids': [ref(qual)], 'evidence': REASON, 'starts_on': start}})

        for role, items in access_items.items():
            self.bulk_apply(f'{prefix}-{role}-access', role, items)

        if teaching:
            self.train(prefix, teaching)

        personal_items = []
        for key, profile in staff.items():
            for index, interval in enumerate(profile.get('availability', [])):
                first, last, from_time, to_time, kind = interval
                personal_items.append({'item_kind': 'availability.record', 'payload':
                    {'person_id': ref(key), 'kind': kind, 'start': self.instant(first, from_time),
                     'end': self.instant(last, to_time), 'private_reason': REASON}})
            if wish := profile.get('wish'):
                personal_items.append({'item_kind': 'wish.create', 'payload':
                    {'person_id': ref(key), 'kind': wish, 'first_day': self.begins,
                     'last_day': day(6), 'assignment_type_id': '$night', 'points': 1}})
        if personal_items:
            self.bulk_apply(f'{prefix}-personal', 'coordinator', personal_items)

    def train(self, prefix, teaching):
        self.bulk_catalogue(f'{prefix}-programmes', 'programme_memberships', (
            (f'{key}-programme', {'person_id': ref(key), 'programme_id': ref(programme),
                'starts_on': start, 'ends_on': self.ends}) for key, programme, start, _ in teaching))
        self.bulk_catalogue(f'{prefix}-rotations', 'rotations', (
            (f'{key}-rotation', {'person_id': ref(key), 'cohort_id': ref(f"{programme}-{profile['cohort']}"),
                'rotation_type_id': ref(profile['rotation']), 'service_id': ref(prefix),
                'starts_on': self.begins, 'ends_on': self.ends}) for key, programme, _, profile in teaching))

    def activate_rules(self):
        for rule, lines in self.rules.items():
            self.add(rule, 'coordinator', 'rule.propose',
                {'catalogue_id': rule, 'catalogue_version': 2, 'lines': lines, 'reason': REASON})
        self.add('activate-rules', 'approver', 'policy.activate_many', {'reason': REASON,
            'items': [{'policy_id': ref(rule), 'expected_revision': ref(rule + '.revision')} for rule in self.rules]})

    def open_rota(self, name):
        self.add('rota', 'coordinator', 'workspace.create',
            {'name': name, 'starts_on': self.begins, 'ends_on': self.ends})
        self.add('expand', 'coordinator', 'series.expand',
            {'workspace_id': '$workspace', 'series_ids': [ref(key) for key in self.spec['series']]},
            revision='$workspace.revision')
        self.spec['session_count'] = sum(map(len, self.spec['series'].values()))

def vary_clinic(pack, days, rng):
    """Change the free choices of the clinic pack: lower minimums, other preferences and short leave.

    Nobody the witnesses or the planted shortages rely on changes, so the expected outcomes stay the same.
    """
    for duty in ('early', 'mid', 'late'):
        pack['staffing'][duty] = [[rng.randint(1, minimum), maximum] for minimum, maximum in pack['staffing'][duty]]
    for profile in pack['profiles'].values():
        if 'clinic_priority' in profile:
            profile['clinic_priority'] = rng.randint(1, 3)
    for member in rng.sample(range(17, 20), 2):
        first = rng.randrange(days - 3)
        pack['profiles'][str(member)]['availability'] = [
            [first, first + rng.randint(1, 3), '00:00', '00:00', 'recorded_leave']]


def load_department(size='department', timezone='UTC', shape='clinic', seed=0):
    """One department as public commands with its expected outcomes. The same arguments give the same result."""
    from scripts.synthetic_shapes import SHAPE_SIZES, SHAPES, build_shape
    size = ALIASES.get(size, size)
    if type(seed) is not int or seed < 0:
        raise ValueError('The seed is a whole number from 0')
    if shape != 'clinic' and (shape not in SHAPES or size not in SHAPE_SIZES):
        raise ValueError(f"Choose clinic, or one of {', '.join(SHAPES)} in size s or m")
    groups, days, history_months, seconds = SIZES[size]
    pack = json.loads((PACK_DIR / 'spec.json').read_text(encoding='utf-8'))
    label = size + (f'-{shape}' if shape != 'clinic' else '') + (f'-seed{seed}' if seed else '')
    spec = {'id': f'golden-department-{label}', 'revision': pack['revision'], 'commands': [],
            'people': {}, 'series': {}, 'history_months': history_months, 'expect': pack['expect'],
            'inputs': {'generation_options': {'mode': 'rebalance', 'diagnostic_seconds': 1,
                       'stop_without_improvement_seconds': 3, 'fairness_plateau_seconds': 3,
                       'allocation_order': 'tiered'}}}
    build = Builder(spec, days, timezone)
    rng = random.Random(f'{size}:{shape}:{seed}')
    if shape == 'clinic':
        if seed:
            vary_clinic(pack, days, rng)
        build_clinic(build, pack, groups, history_months)
    else:
        spec['expect'] = {'statuses': pack['expect']['statuses']}
        build_shape(build, shape, groups, rng, varied=bool(seed))
    build.flush_series()
    spec['expect']['search_seconds'] = seconds
    build.open_rota(f'Golden department {label} (test)')
    return spec


def build_clinic(build, pack, groups, history_months):
    """The reviewed department: every catalogue rule and dimension, with a year of published nights in the largest size."""
    spec, days, timezone, begins, ends, base = build.spec, build.days, build.timezone, build.begins, build.ends, BASE
    add, catalogue, line, series = build.add, build.catalogue, build.line, build.series
    previous_month = START - timedelta(days=1)

    for key, title in pack['ranks'].items():
        catalogue(key, 'categories', name=title, **base)
    for key, title in pack['skills'].items():
        catalogue(key, 'capabilities', name=title, **base)
    for key, title in pack['programmes'].items():
        catalogue(key, 'programmes', name=title, **base)
        for cohort in range(2):
            catalogue(f'{key}-{cohort}', 'cohorts', name=f'{title} cohort {cohort + 1}',
                      programme_id=ref(key), **base, ends_on=ends)
    for key, title in pack['rotation_types'].items():
        catalogue(key, 'rotation_types', name=title, **base, leave_policy='allowed')

    catalogue('space', 'location_types', name='Fixture clinical space', **base)
    for key, title in [('site', 'Fixture main site'), ('annex', 'Fixture second site')]:
        catalogue(key, 'locations', name=title, location_type_id='$space', capacity=1000, **base)
    catalogue('response-room', 'locations', name='Fixture response room', location_type_id='$space',
              parent_id='$site', capacity=8, **base)
    catalogue('response', 'services', name='Fixture urgent response', **base)

    for key, title in pack['duty_types'].items():
        definition = {'requirements': [{'minimum': 1}]}
        if key == 'teaching':
            definition['supervision'] = {'trainee_category_ids': ['$resident'],
                                         'capability_id': '$supervisor', 'trainees_per_supervisor': 2}
        catalogue(key, 'assignment_types', name=title, definition=definition, **base)

    for group in range(groups):
        prefix = f'clinic-{group}'
        catalogue(prefix, 'services', name=f'Fixture clinic {group + 1}', **base)
        for room, site in (('room', 'site'), ('side', 'annex')):
            catalogue(f'{prefix}-{room}', 'locations', name=f'Fixture room {group + 1} {room}',
                      location_type_id='$space', parent_id=ref(site), capacity=8, **base)

        staff = {}
        for member in range(20):
            key = f'p{group * 20 + member:03}'
            profile = {**pack['profiles'][str(member)], **pack['personas'].get(key, {})}
            for field in ('first_day', 'last_day'):
                if field in profile:
                    profile[field] = days * profile[field] // SIZES['department'][1]
            staff[key] = profile
        spec['people'].update(staff)
        build.hire(prefix, staff, lambda key, profile: f"{pack['ranks'][profile['rank']]} {int(key[1:]) + 1:03} (test)")

        def at(duty):
            return condition(service_ids=[ref(prefix)], assignment_type_ids=[ref(duty)])

        for duty, (a, b, room) in STREAMS.items():
            series(f'{prefix}-{duty}', duty, prefix, f'{prefix}-{room}', (a, b), WEEKDAYS)
            for weekday, (minimum, maximum) in enumerate(pack['staffing'][duty]):
                line('people_per_session', f'{prefix}-{duty}-{weekday}',
                     {'min': number(minimum), 'max': number(maximum)}, where=at(duty), weekdays=[weekday])

        seniors = condition(category_ids=['$consultant'])
        trainees = condition(category_ids=['$resident'])
        line('team_leads', prefix, {'min': number(1), 'max': number(1)}, who=seniors, where=at('early'),
             kind='team_lead_requirement', settings={'continuity': 'whole_duty'})
        line('people_per_session', f'{prefix}-trainee', {'min': number(1)}, who=trainees, where=at('teaching'))
        line('supervision', prefix, {'max': number(1)}, who=seniors, where=at('teaching'))
        line('spread_evenly', prefix, {'max': number(1)}, who=trainees, where=at('teaching'))
        for n, (who, maximum) in enumerate([
            (None, 6), (trainees, 4), (condition(programme_ids=['$programme-a']), 5),
            (condition(rotation_type_ids=['$rotation-b']), 5), (condition(cohort_ids=['$programme-b-1']), 5),
        ]):
            line('workload_limit', f'{prefix}-weekly-{n}', {'max': number(maximum)}, who=who,
                 where=condition(service_ids=[ref(prefix)]), measure='duties', period={'kind': 'calendar_week'})
        for key, profile in staff.items():
            if 'clinic_priority' in profile:
                line('preferences', key, {'priority': number(profile['clinic_priority'], 'medium')},
                     who=condition(person_ids=[ref(key)]), where=at(profile['preferred_stream']))

    for duty, (a, b, room) in RESPONSE.items():
        excluded = [day(days - 1)] if duty == 'night' else []
        series(f'daily-{duty}', duty, 'response', room, (a, b), EVERY_DAY, excluded)
        line('people_per_session', duty, {'min': number(1), 'max': number(1)},
             where=condition(assignment_type_ids=[ref(duty)]))
    series('language-cover', 'language', 'clinic-0', 'clinic-0-room', ('14:00', '16:00'),
           [2], [day(offset) for offset in range(2, days, 7) if offset != 9])

    person = lambda *members: condition(person_ids=[ref(member) for member in members])
    duty = lambda *types: condition(assignment_type_ids=[ref(key) for key in types])
    local = condition(service_ids=['$clinic-0'])
    night = duty('night')
    learners = condition(tags=['fixture-teaching'])
    line('handover_overlap', 'teaching-mid', {'min': number(15)}, where=condition(location_ids=['$clinic-0-side']),
         kind='handover_overlap', settings={'from_type_id': '$teaching', 'to_type_id': '$mid', 'service_id': '$clinic-0',
                                              'from_start': STREAMS['teaching'][0], 'to_start': STREAMS['mid'][0]})
    line('people_per_session', 'language-shortfall', {'target': number(1, 'high')},
         who=condition(capability_ids=['$language-skill']), where=duty('language'))
    shortage_night = {'conditions': [*night['conditions'], {'field': 'date', 'op': 'is', 'value': day(8)}]}
    line('people_per_session', 'night-shortfall', {'target': number(2, 'high')},
         who=condition(category_ids=['$consultant']), where=shortage_night)
    line('people_per_session', 'night-senior', {'min': number(1)},
         who=condition(category_ids=['$consultant']), where=shortage_night)
    line('workload_limit', 'person-override', {'max': number(5)}, who=person('p005'), where=local,
         measure='duties', period={'kind': 'calendar_week'})
    line('workload_limit', 'part-time', {'max': number(3)}, who=person('p003'),
         measure='duties', period={'kind': 'calendar_week'})
    line('workload_limit', 'night-refusal', {'apply': number()}, who=person('p004'), where=night)
    line('workload_limit', 'part-time-days', {'apply': number()}, who=person('p003'), weekdays=[3, 4, 5, 6])
    line('workload_limit', 'protected-teaching', {'apply': number()}, who=learners,
         where=condition(location_ids=['$annex']), weekdays=[2], start_time='09:00', end_time='13:00')
    line('days_in_a_row', 'run', {'max': number(3)}, who=person('p010'))
    line('days_off_together', 'break', {'min': number(2, 'medium')}, who=person('p011'))
    weekend = {'weekend_start': 5, 'weekend_days': 2}
    line('weekends_in_a_row', 'weekends', {'max': number(1)}, who=person('p011'),
         kind='max_consecutive_weekends', settings=weekend)
    line('weekend_shape', 'whole', {'apply': number(level='medium')}, who=person('p012'),
         kind='weekend_shape', settings=weekend)
    line('shift_order', 'forwards', {'apply': number(level='medium')}, who=person('p013'),
         kind='shift_succession', settings={'type_order': ['$early', '$late', '$night']})
    line('duty_spacing', 'rest', {'min': number(10)}, who=person('p010', 'p013'))
    line('duty_spacing', 'next-day', {'apply': number()}, who=person('p010'),
         kind='forbidden_transition', settings={'from_type_ids': ['$night'], 'to_type_ids': ['$early']})
    line('consecutive_duty_days', 'night-cap', {'max': number(2)}, who=person('p015'),
         kind='max_consecutive_duty_days', settings={'assignment_type_ids': ['$night']})
    line('rest_after_duty_run', 'night-rest', {'min': number(12)}, who=person('p010'),
         kind='rest_after_duty_run', settings={'assignment_type_ids': ['$night'], 'run_days': 2})
    line('rest_after_series', 'night-block', {'apply': number(level='medium')}, who=person('p010'),
         kind='shift_succession', settings={'from_type_ids': ['$night'], 'series_length': 2, 'rest_days': 2})
    line('travel_between_places', 'sites', {'min': number(60)}, who=person('p014'),
         kind='travel_buffer', settings={'from_location_id': '$clinic-0-room', 'to_location_id': '$clinic-0-side'})
    line('together_apart', 'separate', {'apply': number(level='medium')}, where=duty('teaching'),
         kind='together_apart', settings={'mode': 'apart', 'level': 'session', 'person_ids': ['$p005', '$p006']})
    line('duty_alternation', 'response-turns', {'apply': number(level='medium')}, who=person('p011', 'p012'),
         where=duty('response-am'), kind='duty_alternation', settings={'alternation_unit': 'day'})
    line('supervision_continuity', 'same-supervisor', {'min': number(2, 'medium')}, who=person('p005'), where=duty('teaching'),
         kind='supervision_continuity', settings={'period_days': 28, 'same_supervisor': True})
    line('absence_closure', 'clinic', {'apply': number()}, where=local,
         kind='absence_closure', settings={'allow_closure': True, 'auto_close': False})
    line('companion_cover', 'extra-cover', {'min': number(2)}, where=duty('language'),
         kind='minimum_cover', settings={'when_person_ids': ['$p014']})
    line('allocation_order', 'priority', {'session_priority': number(3, 'medium')}, where=night)
    line('preferences', 'night-conflict', {'priority': number(4, 'high')}, who=person('p004'), where=night)
    line('preferences', 'night-seeker', {'priority': number(3, 'medium')}, who=person('p010'), where=night)
    line('fair_share', 'night-share', {'apply': number(level='medium')}, who=person('p010', 'p011'),
         kind='balance_goal', settings={'metric': 'duties', 'period': 'rolling', 'period_months': 12, 'aim': 'equal_share',
                                       'tolerance_percent': 0, 'tolerance_units': 0, 'assignment_type_ids': ['$night']})

    build.activate_rules()

    historical = []
    for month in reversed(range(history_months)):
        year, month_index = divmod(previous_month.year * 12 + previous_month.month - 1 - month, 12)
        start = date(year, month_index + 1, 1)
        end = (start + timedelta(days=32)).replace(day=1)
        historical.append((start, end))

    if historical:
        first_day, last_day = historical[0][0], historical[-1][1]
        for key, weekdays, member in [('night-history-a', (0, 2, 4, 6), '$p010'),
                                       ('night-history-b', (1, 3, 5), '$p011')]:
            catalogue(key, 'recurring_series', name=f'Fixture {key}', assignment_type_id='$night',
                      location_id='$response-room', starts_on=first_day.isoformat(), ends_on=last_day.isoformat(),
                      definition={'timezone': timezone, 'anchor': first_day.isoformat(), 'service_ids': ['$response'],
                          'default_person_ids': [member], 'usual_assignees_fixed': True,
                          'excluded_dates': [(end - timedelta(days=1)).isoformat() for _, end in historical],
                          'days': [{'weekday': weekday, 'start_time': '20:00', 'end_time': '06:00'}
                                   for weekday in weekdays]})
    spec['historical_sessions'] = sum((end - start).days - 1 for start, end in historical)
    for index, (start, end) in enumerate(historical, 1):
        key = f'history-{index}'
        add(key, 'coordinator', 'workspace.create',
            {'name': f'Fixture past rota {index}', 'starts_on': start.isoformat(), 'ends_on': end.isoformat()})
        add(key + '-expand', 'coordinator', 'series.expand', {'workspace_id': '$workspace',
            'series_ids': ['$night-history-a', '$night-history-b']}, revision='$workspace.revision')
        for action, role in [('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')]:
            add(f'{key}-{action}', role, 'workspace.' + action, {'reason': REASON},
                target='$workspace', revision='$workspace.revision')

    return spec


def seed_department(spec, command, read, committed):
    version = read('coordinator', '/api/me')['catalogue_version']
    if version != 2:
        raise ValueError('The golden department requires catalogue v2')
    rotas = read('coordinator', '/api/workspaces?limit=1&include_archived=true')['workspaces']
    first_rota = 'history-1' if spec['history_months'] else 'rota'
    if rotas and committed('coordinator', command_key(spec, first_rota)) is None:
        raise ValueError('The golden department requires a dedicated department without rotas')
    return compile_scenario(command, spec, read=read, committed=committed)


RATE_WINDOW_SECONDS = 60
RATE_ATTEMPTS = 5


def api_transport(client, sleep=time.sleep):
    """command, read and committed over the public API, from `client(role)`: a signed-in HTTP client.

    The server's request limits stay in charge: a refused request waits for the time in Retry-After and is sent again
    with the same key. A refusal without a usable wait, or one that repeats, stops the seed; running it again resumes it.
    """
    def send(role, method, path, operation, missing=False, **options):
        for attempt in range(1, RATE_ATTEMPTS + 1):
            response = client(role).request(method, path, **options)
            delay = response.headers.get('Retry-After', '')
            if (response.status_code != 429 or attempt == RATE_ATTEMPTS
                    or not delay.isdecimal() or not 0 < int(delay) <= RATE_WINDOW_SECONDS):
                break
            sleep(int(delay))
        if response.is_success:
            return response.json()
        error = (response.json().get('error', {}).get('code')
                 if response.headers.get('content-type', '').startswith('application/json') else None)
        if missing and response.status_code == 404 and error == 'RECEIPT_NOT_FOUND':
            return None
        raise ValueError(f'{operation} failed with HTTP {response.status_code} ({error or "no error code"})')

    def read(role, path):
        return send(role, 'GET', path, 'Seed read')

    def committed(role, key):
        reply = send(role, 'GET', '/api/commands/' + key, 'Read seed receipt', missing=True)
        return reply['result'] if reply else None

    def command(role, kind, payload, *, target, revision, key):
        return send(role, 'POST', '/api/commands', kind, headers={'Idempotency-Key': key},
                    json={'kind': kind, 'payload': payload, 'target_id': target, 'expected_revision': revision})

    return command, read, committed


def seed_value(text):
    if text == 'random':
        return random.SystemRandom().randrange(1, 2 ** 31)
    if not text.isdecimal():
        raise argparse.ArgumentTypeError('use a whole number from 0, or random')
    return int(text)


def staging_client(stack, origin, role, parser):
    prefix = 'GOLDEN_' + role.upper()
    token, csrf = os.getenv(prefix + '_SESSION'), os.getenv(prefix + '_CSRF')
    if not token or not csrf:
        parser.error(f'Set {prefix}_SESSION and {prefix}_CSRF from a signed-in session')
    return stack.enter_context(httpx.Client(base_url=origin, timeout=180,
        cookies={'__Host-rota': token, 'rota_session': token},
        headers={'Origin': origin, 'X-CSRF-Token': csrf}))


def local_client(stack, origin, role, passwords):
    client = stack.enter_context(httpx.Client(base_url=origin, timeout=180, headers={'Origin': origin}))
    reply = client.post('/auth/login', json={'username': role, 'password': passwords[role]})
    if not reply.is_success:
        raise ValueError(f'Demo sign-in as {role} failed with HTTP {reply.status_code}; run init-demo for this instance')
    client.headers['X-CSRF-Token'] = client.cookies['rota_csrf']
    return client


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--api-base', help='HTTPS staging origin')
    target.add_argument('--local', metavar='ORIGIN', help='local development server, signed in with the init-demo accounts')
    parser.add_argument('--credentials', type=Path, default=Path('.run/demo-credentials.json'), help='written by init-demo')
    parser.add_argument('--size', choices=[*ALIASES, *SIZES], default='department')
    parser.add_argument('--shape', default='clinic')
    parser.add_argument('--seed', type=seed_value, default=0, help='0 (default), a whole number, or random')
    args = parser.parse_args()
    from scripts.synthetic_shapes import SHAPES
    url = urlsplit(args.local or args.api_base)
    if url.username or url.password or url.path not in ('', '/') or url.query or url.fragment or not url.hostname:
        parser.error('Use an origin without a path or credentials')
    if args.local and (url.scheme != 'http' or url.hostname not in ('127.0.0.1', 'localhost')):
        parser.error('--local needs a server on this computer, such as http://127.0.0.1:8000')
    if args.api_base and url.scheme != 'https':
        parser.error('Use an HTTPS staging origin')
    try:
        load_department(args.size, SHAPES.get(args.shape, {}).get('timezone', 'UTC'), args.shape, args.seed)
    except ValueError as error:
        parser.error(str(error))
    origin = f'{url.scheme}://{url.netloc}'
    chosen = {'size': args.size, 'shape': args.shape, 'seed': args.seed}
    print('Seeding', json.dumps(chosen), file=sys.stderr, flush=True)

    def wait(seconds):
        print(f'The server asked for a {seconds} s pause', file=sys.stderr, flush=True)
        time.sleep(seconds)

    with ExitStack() as stack:
        try:
            if args.local:
                try:
                    passwords = json.loads(args.credentials.read_text(encoding='utf-8'))['accounts']
                except OSError:
                    parser.error(f'No demo accounts in {args.credentials}; run python scripts/manage.py init-demo')
                clients = {role: local_client(stack, origin, role, passwords) for role in ROLES}
            else:
                clients = {role: staging_client(stack, origin, role, parser) for role in ROLES}
            command, read, committed = api_transport(clients.__getitem__, wait)
            actors = {role: read(role, '/api/me') for role in ROLES}
            deployment = 'development' if args.local else 'staging'
            if any(actor['deployment'] != deployment or role not in actor['roles'] for role, actor in actors.items()):
                raise ValueError(f'All sessions must have their named role on {deployment}')
            if len({actor['department']['id'] for actor in actors.values()}) != 1:
                raise ValueError('All sessions must use the same department')
            if actors['coordinator']['identity_id'] == actors['approver']['identity_id']:
                raise ValueError('Rule author and approver must sign in separately')
            timezone = actors['coordinator']['organisation']['timezone']
            receipt = seed_department(load_department(args.size, timezone, args.shape, args.seed), command, read, committed)
        except httpx.HTTPError:
            parser.exit(1, 'Seed transport failed. Resume with the same department, options and identities.\n')
        except ValueError as error:
            parser.exit(1, f'{error}\n')
    print(json.dumps({**chosen, 'timezone': timezone, 'workspace_id': receipt['workspace']['id'],
                      'input_sha256': receipt['input_sha256'], 'generation_options': receipt['generation_options']}))


if __name__ == '__main__':
    main()
