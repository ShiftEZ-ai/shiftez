"""Seed a large synthetic department with every kind of rule through the public commands of a local server.

    python scripts/manage.py init-demo
    python scripts/dev.py --port 8806
    python -m scripts.seed_rules_at_scale --origin http://127.0.0.1:8806 --size small --report var/small.json

Use an empty demo department for each size. For medium and large, run the API alone (uvicorn apps.api.main:app): the worker
recomputes fairness for every open rota and holds the only SQLite writer meanwhile. Every command has a stable key, so running the script again continues an
interrupted seed instead of repeating it. A refusal by the server is recorded in the report with its message; nothing is
written to the database directly. All names, dates and rules are fictional.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import random
import time
from urllib.parse import urlsplit
import uuid
from zoneinfo import ZoneInfo

import httpx

from scripts.rules_at_scale_lines import build_lines, waiting_changes

REASON = 'Synthetic data for rule checks at scale'
SINCE = '2025-01-01'
PUBLISHED = (date(2026, 12, 1), date(2027, 1, 1))
DRAFT = (date(2027, 1, 1), date(2027, 2, 1))
# `sessions`: how many sessions a duty type has on each of its days; `steps`: rounds over every kind of rule line; `rotas`:
# rotas a month is divided into, because one rota holds at most 1,500 sessions.
SIZES = {
    'small': {'people': 50, 'types': 20, 'services': 9, 'locations': 18, 'divisions': 3, 'sessions': .8, 'steps': 1, 'rotas': 1},
    'medium': {'people': 150, 'types': 60, 'services': 25, 'locations': 30, 'divisions': 5, 'sessions': 1, 'steps': 1, 'rotas': 1},
    'large': {'people': 400, 'types': 100, 'services': 60, 'locations': 80, 'divisions': 10, 'sessions': 1.5, 'steps': 3, 'rotas': 3},
}
REST = timedelta(hours=11)

LONG = ('Comprehensive multidisciplinary assessment, rehabilitation and follow-up of adults with complex needs, including '
        'the joint family review and weekly planning')
HARD_PEOPLE = ['Q', 'Ng', 'Sam Reed', 'Sam Reed', 'Sam Reeder', 'Zoë Müller-Lüdenscheidt', "Siobhán O'Callaghan-Ní Dhomhnaill",
               'Ngô Thị Phương Thảo', '王小明', 'أمينة الخطيب', 'Дмитрий Волков', 'Θεοδώρα Παπαδημητρίου', '<b>Bold</b> & Co',
               '<img src=x onerror=alert(1)>', 'Robert"); DROP TABLE people;--', 'Null', 'Everyone',
               'Maria del Carmen Fernández-Echeverría y Montenegro de la Santísima Trinidad Vázquez-Figueroa Ortiz de Zárate',
               'Søren Østergård', 'Aleksandra Wojciechowska-Brzęczyszczykiewicz']
FIRST = ('Ada Bo Cai Dara Eli Fay Gus Hana Ivo Jun Kit Lea Mio Noa Ola Pia Quin Rhea Sol Tess Uma Vik Wren Xan Yara Zed '
         'Amir Bea Cruz').split()
LAST = ('Abel Birch Costa Diaz Ek Frost Gray Holm Iqbal Jansen Kaya Lind Marsh Nowak Okoro Park Quist Rossi Sato Toft '
        'Usman Vale Weir').split()
RANKS = ['Senior consultant', 'Consultant', 'Specialist', 'Fellow', 'Resident', 'Nurse practitioner', 'Technician', 'X']
RANK_WEIGHTS = [2, 3, 3, 2, 5, 3, 1, 1]
TRAINEE_RANKS = ('Fellow', 'Resident')
SKILLS = ['Supervisor', 'Team leader', 'Paediatric sedation', 'Ultrasound', 'Interpreter (Français / العربية)', 'Q', LONG[:120]]
PROGRAMMES = ['Core training', 'Advanced fellowship', 'Programme supérieur de médecine générale', '一般プログラム']
ROTATION_TYPES = ['Clinic block', 'Night block', 'Research block', 'Elective <away>']
TAGS = ['part-time', 'locum', 'night-averse', 'new starter', 'é', 'mentor', 'a tag of max length abc', '<i>vip</i>']
SERVICES = ['ENT', 'General medicine', 'Paediatrics', 'Imaging', 'Emergency', 'Q', LONG[:150], 'Clínica de Otoño', '循環器内科',
            '<b>Day unit</b>', 'Cardiology', 'Renal', 'Neurology', 'Oncology', 'Maternity', 'Ophthalmology', 'Dermatology',
            'Orthopaedics', 'Pain service', 'Endoscopy', 'Sleep unit', 'Allergy', 'Infection', 'Geriatrics', 'Rehabilitation']
# name, start, end, places, weekdays, shape ('staff': plain, 'teach': one supervisor with trainees, 'open': may stay empty)
WEEK, ALL_DAYS = (0, 1, 2, 3, 4), tuple(range(7))
PATTERNS = [
    ('Morning clinic', '08:00', '12:00', 1, WEEK, 'staff'), ('Afternoon clinic', '13:00', '17:00', 1, WEEK, 'staff'),
    ('Teaching clinic', '08:30', '12:30', 3, (0, 1, 2, 3), 'teach'), ('Night on-call', '20:00', '08:00', 1, ALL_DAYS, 'staff'),
    ('Day on-call', '08:00', '20:00', 1, ALL_DAYS, 'staff'), ('Early round', '06:30', '10:30', 1, ALL_DAYS, 'staff'),
    ('Evening list', '16:00', '22:00', 1, WEEK, 'staff'), ('Late supper cover', '18:00', '00:30', 1, (4, 5, 6), 'staff'),
    ('Extra list', '09:00', '15:00', 0, WEEK, 'open'), ('Weekend round', '09:00', '13:00', 2, (5, 6), 'staff'),
    ('Joint theatre list', '07:30', '15:30', 2, (0, 2, 4), 'staff'), ('Planning hour', '12:00', '13:00', 1, WEEK, 'staff'),
]
HARD_TYPES = {5: 'Q', 6: LONG, 7: '<script>alert("duty")</script> list', 10: 'Bloc opératoire — été', 11: '夜勤'}


class Refused(Exception):
    def __init__(self, status, code, message, detail):
        super().__init__(f'HTTP {status} {code}: {message}' + (f' {str(detail)[:300]}' if detail and code == 'SCHEMA_INVALID' else ''))
        self.status, self.code, self.message, self.detail = status, code, message, detail


class Seeder:
    def __init__(self, origin, accounts, size, report):
        self.origin, self.accounts, self.size, self.path = origin, accounts, size, Path(report)
        self.shape, self.clients, self.stack = SIZES[size], {}, ExitStack()
        self.began = time.time()
        self.refusals, self.timings, self.ids = [], defaultdict(list), {}
        self.week = None
        self.ids_path = self.path.with_suffix('.sessions.json')
        self.kept = json.loads(self.ids_path.read_text(encoding='utf-8')) if self.ids_path.exists() else {}

    # -- transport -------------------------------------------------------------------------------------------------
    def client(self, role):
        if role not in self.clients:
            client = self.stack.enter_context(httpx.Client(base_url=self.origin, timeout=300, headers={'origin': self.origin}))
            secret = self.accounts[role]
            secret = secret['password'] if isinstance(secret, dict) else secret
            client.post('/auth/login', json={'username': role, 'password': secret}).raise_for_status()
            client.headers['x-csrf-token'] = client.cookies['rota_csrf']
            self.clients[role] = client
        return self.clients[role]

    def send(self, role, method, path, **options):
        for _ in range(8):
            response = self.client(role).request(method, path, **options)
            if response.status_code != 429 and not (response.status_code == 202 and 'retry-after' in response.headers):
                break
            time.sleep(min(20, int(response.headers.get('retry-after', '2'))))
        if response.is_success:
            return response.json()
        try:
            error = response.json().get('error') or {}
        except ValueError:
            error = {}
        raise Refused(response.status_code, error.get('code'), error.get('message') or response.text[:300], error.get('details'))

    def get(self, role, path):
        return self.send(role, 'GET', path)

    def command(self, key, role, kind, payload, target=None, revision=None):
        """Send one command once: a committed one is read back by its key."""
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, f'rules-at-scale:{self.size}:{key}'))
        prior = self.client(role).get('/api/commands/' + key)
        if prior.status_code == 200:
            return prior.json()['result']
        began = time.time()
        reply = self.send(role, 'POST', '/api/commands', headers={'idempotency-key': key},
                          json={'kind': kind, 'payload': payload, 'target_id': target, 'expected_revision': revision})
        self.timings[kind].append(round(time.time() - began, 2))
        return reply

    def attempt(self, key, *args, **options):
        """A command the server may refuse: the refusal is recorded, not worked around."""
        try:
            return self.command(key, *args, **options)
        except Refused as refusal:
            self.refuse(key, refusal)
            return None

    def refuse(self, what, refusal):
        self.refusals.append({'what': what, 'status': refusal.status, 'code': refusal.code, 'message': refusal.message,
                              'detail': refusal.detail})
        self.say('refused', what, '-', str(refusal)[:220])

    def say(self, *words):
        print(f'[{time.time() - self.began:6.0f}s]', *words, flush=True)

    # -- records ---------------------------------------------------------------------------------------------------
    def catalogue(self, kind, rows):
        """Create named records in one bulk command; returns their ids in order."""
        rows, made = list(rows), []
        for start in range(0, len(rows), 100):
            reply = self.command(f'{kind}:{start}', 'admin', 'bulk.apply', {'item_kind': 'catalogue.create', 'reason': REASON,
                'items': [{'payload': {'catalogue': kind, 'value': value, 'reason': REASON}} for value in rows[start:start + 100]]})
            for item in reply['items']:
                if item['result'] != 'changed':
                    raise ValueError(f"{kind} {rows[start + item['index']]}: {item['issues']}")
                made.append(item['results'][0]['record']['id'])
        self.say(kind, len(made))
        return made

    def named(self, kind, names, **fields):
        return dict(zip(names, self.catalogue(kind, ({'name': name, 'starts_on': SINCE, **fields} for name in names))))

    def people_command(self, key, kind, people, **fields):
        role = 'admin' if kind == 'membership' else 'credentialer'
        for start in range(0, len(people), 100):
            self.command(f'{key}:{start}', role, kind + '.bulk_create',
                         {'person_ids': people[start:start + 100], 'reason': REASON, 'starts_on': SINCE, **fields})

    def catalogue_page(self):
        """Show the rule catalogue as the Rules page, as departments made today do; the demo department predates it."""
        department = self.get('admin', '/api/me')['department']
        if not department['display_settings'].get('rule_catalogue'):
            self.command('catalogue-page', 'admin', 'department.display', {'rule_catalogue': True, 'reason': REASON},
                         department['id'], department['revision'])

    def department(self):
        ids, shape = self.ids, self.shape
        ids['ranks'] = self.named('categories', RANKS)
        ids['skills'] = self.named('capabilities', SKILLS)
        ids['programmes'] = self.named('programmes', PROGRAMMES)
        ids['rotation_types'] = self.named('rotation_types', ROTATION_TYPES, leave_policy='allowed')
        ids['cohorts'] = dict(zip([f'{name} {year}' for name in PROGRAMMES for year in (2026, 2027)], self.catalogue('cohorts', (
            {'name': f'{name[:60]} intake {year}', 'programme_id': key, 'starts_on': SINCE, 'ends_on': '2028-01-01'}
            for name, key in ids['programmes'].items() for year in (2026, 2027)))))
        clinics = SERVICES + [f'{name} clinic {n}' for n in (2, 3) for name in SERVICES[:20]]
        ids['services'] = self.named('services', clinics[:shape['services']])
        space = self.catalogue('location_types', [{'name': 'Clinical space', 'starts_on': SINCE}])[0]
        # Three levels: sites, floors, rooms.
        sites = ['Main site', 'North annex', 'Ø']
        floors = [f'{site} floor {n}' for site in sites for n in (1, 2)]
        place = lambda name, parent=None: {'name': name, 'location_type_id': space, 'capacity': 200, 'starts_on': SINCE,
                                           **({'parent_id': parent} if parent else {})}
        ids['sites'] = dict(zip(sites, self.catalogue('locations', map(place, sites))))
        site_ids = list(ids['sites'].values())
        ids['floors'] = dict(zip(floors, self.level('floors', [place(name, site_ids[n // 2]) for n, name in enumerate(floors)])))
        floor_ids = list(ids['floors'].values())
        rooms = ['A1', LONG[:140], 'Theatre 2', '<u>Room</u> 4', 'Salle d’été', '1'][:max(3, shape['locations'] - 9)]
        rooms += [f'Room {n}' for n in range(5, 5 + shape['locations'] - 9 - len(rooms))]
        ids['rooms'] = dict(zip(rooms, self.level('rooms', [place(name, floor_ids[n % 6]) for n, name in enumerate(rooms)])))

        trainees = [ids['ranks'][name] for name in TRAINEE_RANKS]
        self.types, values = [], []
        for n in range(shape['types']):
            base, start, end, places, weekdays, pattern = PATTERNS[n % len(PATTERNS)]
            division = n % shape['divisions']
            name = HARD_TYPES.get(n, f'{base} {n // len(PATTERNS) + 1}{chr(65 + division)}')
            definition = {'requirements': [{'minimum': places}]}
            if pattern == 'teach':
                definition['supervision'] = {'trainee_category_ids': trainees, 'capability_id': ids['skills']['Supervisor'],
                                             'trainees_per_supervisor': 4}
            if pattern == 'open':
                definition.update(extra_cover=True, requirements=[{'minimum': 0}])
            values.append({'name': name, 'definition': definition, 'starts_on': SINCE})
            self.types.append({'name': name, 'base': base, 'start': start, 'end': end, 'places': places, 'weekdays': weekdays,
                               'pattern': pattern, 'division': division})
        for row, key in zip(self.types, self.catalogue('assignment_types', values)):
            row['id'] = key
        ids['types'] = {row['name']: row['id'] for row in self.types}
        ids['date_sets'] = {'Public holidays': self.command('date-set', 'admin', 'catalogue.create', {'catalogue': 'date_sets',
            'reason': REASON, 'value': {'name': 'Public holidays', 'entries': [
                {'name': 'New year', 'repeat': 'yearly_gregorian', 'first_day': '2026-01-01', 'last_day': '2026-01-01'},
                {'name': 'Winter closure', 'first_day': '2027-01-14', 'last_day': '2027-01-16'}]}})['record']['id']}
        for name in TAGS:
            self.attempt(f'tag:{name}', 'admin', 'catalogue.create', {'catalogue': 'tags', 'reason': REASON,
                         'value': {'name': name, 'labels': ['people']}})

    def level(self, key, rows):
        """Locations of one tree level (the same catalogue kind, under its own command key)."""
        reply = self.command(f'locations:{key}', 'admin', 'bulk.apply', {'item_kind': 'catalogue.create', 'reason': REASON,
            'items': [{'payload': {'catalogue': 'locations', 'value': value, 'reason': REASON}} for value in rows]})
        return [item['results'][0]['record']['id'] for item in reply['items']]

    def staff(self):
        ids, count = self.ids, self.shape['people']
        names = HARD_PEOPLE[:max(12, min(len(HARD_PEOPLE), count // 3))]
        names += [f'{FIRST[n % len(FIRST)]} {LAST[(n * 7) % len(LAST)]}' for n in range(count - len(names))]
        ranks = [name for name, weight in zip(RANKS, RANK_WEIGHTS) for _ in range(weight)]
        self.people = []
        for n, name in enumerate(names):
            rank = ranks[(n * 7) % len(ranks)]
            senior = rank in RANKS[:3]
            self.people.append({'name': name, 'rank': rank, 'division': n % self.shape['divisions'],
                'tags': sorted({TAGS[n % len(TAGS)], *([TAGS[(n * 3) % len(TAGS)]] if n % 4 == 0 else [])}),
                'skills': (['Supervisor', 'Team leader'] if senior else []) + ([SKILLS[2 + n % 5]] if n % 3 == 0 else []),
                'programme': PROGRAMMES[n % len(PROGRAMMES)] if rank in TRAINEE_RANKS else None})
        made = self.catalogue('people', ({'display_name': p['name'], 'is_test': True, 'tags': p['tags']} for p in self.people))
        for person, key in zip(self.people, made):
            person['id'] = key
        ids['people'] = made
        for field, kind, table in (('rank', 'membership', 'ranks'), ('division', 'eligibility', 'services')):
            groups = defaultdict(list)
            for person in self.people:
                groups[person[field]].append(person['id'])
            for value, members in groups.items():
                scope = {'category_id': ids[table][value]} if kind == 'membership' else {
                    'service_ids': [key for n, key in enumerate(ids[table].values()) if n % self.shape['divisions'] == value]}
                self.people_command(f'{kind}:{value}', kind, members, **scope)
        for skill in SKILLS:
            if members := [p['id'] for p in self.people if skill in p['skills']]:
                self.people_command(f'skill:{skill}', 'grant', members, capability_ids=[ids['skills'][skill]], evidence=REASON)
        trainees = [p for p in self.people if p['programme']]
        self.catalogue('programme_memberships', ({'person_id': p['id'], 'programme_id': ids['programmes'][p['programme']],
            'starts_on': SINCE, 'ends_on': '2028-01-01'} for p in trainees))
        services = list(ids['services'].values())
        self.catalogue('rotations', ({'person_id': p['id'], 'cohort_id': ids['cohorts'][f"{p['programme']} {2026 + n % 2}"],
            'rotation_type_id': ids['rotation_types'][ROTATION_TYPES[(n + half) % 3]], 'service_id': services[p['division']],
            'starts_on': begins, 'ends_on': ends} for n, p in enumerate(trainees)
            for half, (begins, ends) in enumerate([('2026-11-01', '2027-01-16'), ('2027-01-16', '2027-05-01')])))

    def scheduling_groups(self):
        me = self.get('coordinator', '/api/me')
        settings = self.get('admin', '/api/planning-settings')
        self.attempt('planning-settings', 'admin', 'planning.settings',
                     {'definition': {'coordinator_identity_ids': [me['identity_id']]}, 'reason': REASON},
                     revision=settings.get('revision'))
        for n, (name, field, values) in enumerate([('Seniors', 'category_ids', [self.ids['ranks'][r] for r in RANKS[:3]]),
                                                   ('Trainees', 'category_ids', [self.ids['ranks'][r] for r in TRAINEE_RANKS]),
                                                   ('Night team', 'tags', ['locum', 'mentor']), ('Z', 'person_ids', self.ids['people'][:4])]):
            self.attempt(f'group:{name}', 'admin', 'planning_group.create', {'reason': REASON, 'definition': {
                'name': name, 'starts_on': SINCE, 'primary_priority': n * 10, 'owner_identity_ids': [me['identity_id']],
                'membership': {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': values}]}}})

    # -- rotas -----------------------------------------------------------------------------------------------------
    def periods(self, month):
        """The rotas a month is divided into, as (first day, day after the last)."""
        count, length = self.shape['rotas'], (month[1] - month[0]).days
        edges = [month[0] + timedelta(days=length * n // count) for n in range(count + 1)]
        return list(zip(edges, edges[1:]))

    def zone_time(self, day, clock):
        hour, minute = map(int, clock.split(':'))
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.zone)

    def leave(self):
        """Recorded absence and dated preferences in both months, away from the first days so the rota can avoid them."""
        self.away = defaultdict(list)
        kinds = ['recorded_leave', 'external_commitment', 'protected_time', 'off_duty', 'recorded_leave']
        records = []
        for n, person in enumerate(self.people[::3]):
            for month, (begins, _) in enumerate((PUBLISHED, DRAFT) if n % 2 else (DRAFT,)):
                first = begins + timedelta(days=4 + (n * 5 + month * 3) % 20)
                start = self.zone_time(first, '00:00')
                end = self.zone_time(first + timedelta(days=1 + n % 5), '00:00')
                self.away[person['id']].append((start, end))
                records.append({'payload': {'person_id': person['id'], 'kind': kinds[n % len(kinds)],
                                            'start': start.isoformat(), 'end': end.isoformat(), 'private_reason': REASON}})
        self.command('leave', 'coordinator', 'bulk.apply', {'item_kind': 'availability.record', 'reason': REASON, 'items': records})
        for n, person in enumerate(self.people[1::4]):
            first = DRAFT[0] + timedelta(days=(n * 3) % 24)
            kind = ('prefer_off', 'prefer_on', 'avoid_shift_type', 'prefer_shift_type')[n % 4]
            self.attempt(f'wish:{n}', 'coordinator', 'wish.create', {'person_id': person['id'], 'kind': kind, 'points': 1,
                'first_day': first.isoformat(), 'last_day': (first + timedelta(days=n % 3)).isoformat(),
                **({'assignment_type_id': self.types[3]['id']} if 'shift_type' in kind else {})})
        for n, person in enumerate(self.people[2::5]):
            first = DRAFT[0] + timedelta(days=(n * 4) % 26)
            request = self.attempt(f'request:{n}', 'coordinator', 'request.create', {'person_id': person['id'],
                'kind': ('leave', 'meeting', 'administrative')[n % 3], 'private_reason': REASON,
                'start': self.zone_time(first, '08:00').isoformat(), 'end': self.zone_time(first, '17:00').isoformat()})
            if request and n % 3 == 0:
                record = request['record']
                self.attempt(f'request:{n}:decide', 'approver', 'request.decide',
                             {'decision': 'approve' if n % 2 else 'reject', 'reason': REASON}, record['id'], record['revision'])
        self.say('leave, preferences and requests')

    def usual_week(self):
        """Recurring sessions with their usual people: one weekly pattern in which nobody overlaps or misses 11 hours of
        rest. People away in December are left out, so that month can be published."""
        away = {pid for pid, rows in self.away.items() if any(start < self.zone_time(PUBLISHED[1], '00:00') for start, _ in rows)}
        busy, load, rows, week = defaultdict(list), Counter(), [], 7 * 24 * 60
        rest, rnd = int(REST.total_seconds() // 60), random.Random(f'{self.size}:week')
        minutes = lambda clock: int(clock[:2]) * 60 + int(clock[3:])

        def free(person, slots):
            return all(end + rest <= a + turn or start >= b + rest + turn for start, end in slots
                       for a, b in busy[person['id']] for turn in (-week, 0, week))

        rooms, services = list(self.ids['rooms'].values()), list(self.ids['services'].values())
        for n, kind in enumerate(self.types):
            if kind['pattern'] == 'teach':
                continue  # these need a supervisor and trainees: see `teaching`
            groups = [kind['weekdays']] if len(kind['weekdays']) < 7 else [(0, 2, 4), (1, 3, 5, 6)]
            for extra in range(int(self.shape['sessions']) + (rnd.random() < self.shape['sessions'] % 1)):
                for days in groups:
                    start, end = minutes(kind['start']), minutes(kind['end'])
                    slots = [(day * 1440 + start, day * 1440 + end + 1440 * (end <= start)) for day in days]
                    team = sorted((p for p in self.people if p['division'] == kind['division'] and p['id'] not in away and free(p, slots)),
                                  key=lambda p: (load[p['id']], p['id']))[:kind['places']]
                    if len(team) < kind['places']:
                        continue
                    for person in team:
                        busy[person['id']] += slots
                        load[person['id']] += len(days)
                    shared = [key for m, key in enumerate(services) if m % self.shape['divisions'] == kind['division']]
                    rows.append({'name': f"{kind['name'][:120]} {'·'.join(map(str, days))} {extra + 1}", 'assignment_type_id': kind['id'],
                        'location_id': rooms[(n + extra) % len(rooms)], 'starts_on': PUBLISHED[0].isoformat(),
                        'ends_on': DRAFT[1].isoformat(), 'definition': {'timezone': self.zone.key, 'anchor': PUBLISHED[0].isoformat(),
                            'service_ids': [shared[(n // self.shape['divisions'] + extra) % len(shared)]],
                            'default_person_ids': [p['id'] for p in team], 'usual_assignees_fixed': bool(team and n % 3),
                            # The last night of each rota would end outside it.
                            'excluded_dates': [(last - timedelta(days=1)).isoformat() for month in (PUBLISHED, DRAFT)
                                               for _, last in self.periods(month)] if end <= start else [],
                            'days': [{'weekday': day, 'start_time': kind['start'], 'end_time': kind['end']} for day in days]}})
        self.busy_week = busy
        made = []
        for start in range(0, len(rows), 100):
            part = rows[start:start + 100]
            # Some usual people are on leave in January. The server lists those dates for review before it saves.
            seen = self.send('admin', 'POST', '/api/series/preview', json={'items': [{'value': row} for row in part]})
            reply = self.command(f'series:{start}', 'admin', 'bulk.apply', {'item_kind': 'catalogue.create', 'reason': REASON,
                'overlap_acknowledgement': seen['conflict_token'],
                'items': [{'payload': {'catalogue': 'recurring_series', 'value': row, 'reason': REASON}} for row in part]})
            if bad := [item for item in reply['items'] if item['result'] != 'changed']:
                raise ValueError(f"recurring series: {bad[0]['issues']}")
            made += [item['results'][0]['record']['id'] for item in reply['items']]
        self.say('recurring series', len(made))
        return made

    def teaching(self, workspace, begins, ends):
        """Teaching sessions: one supervisor (sometimes the named lead) with trainees, on top of the usual week."""
        items, rooms, services = [], list(self.ids['rooms'].values()), list(self.ids['services'].values())
        rnd, load = random.Random(f'{self.size}:{begins}'), Counter()
        for offset in range((ends - begins).days):
            day, taken = begins + timedelta(days=offset), set()
            for n, kind in enumerate(self.types):
                if kind['pattern'] != 'teach' or day.weekday() not in kind['weekdays']:
                    continue
                start, end = self.zone_time(day, kind['start']), self.zone_time(day, kind['end'])
                pool = [p for p in self.people if p['division'] == kind['division'] and p['id'] not in taken
                        and not self.busy_week[p['id']] and not any(a < end and start < b for a, b in self.away.get(p['id'], []))]
                pool.sort(key=lambda p: (load[p['id']], p['id']))
                lead = next((p for p in pool if 'Supervisor' in p['skills']), None)
                learners = [p for p in pool if p['rank'] in TRAINEE_RANKS][:kind['places'] - 1]
                if lead is None or len(learners) < kind['places'] - 1:
                    continue
                chosen = [(lead, {'participation': 'supervisor', 'team_lead': rnd.random() < .5})] + [
                    (p, {'participation': 'trainee', 'supervisor_person_id': lead['id']}) for p in learners]
                taken.update(p['id'] for p, _ in chosen)
                load.update(p['id'] for p, _ in chosen)
                items.append({'workspace_id': workspace['id'], 'assignment_type_id': kind['id'], 'attributes': {},
                    'location_id': rooms[n % len(rooms)], 'service_ids': [services[kind['division']]],
                    'start': start.isoformat(), 'end': end.isoformat(), 'participants': [
                        {'person_id': p['id'], 'start': start.isoformat(), 'end': end.isoformat(), **more} for p, more in chosen]})
        return items

    def in_parts(self, key, about, rows, size, send):
        """Send rows in parts. One command has a fixed time to finish: too much for it is recorded, then sent in smaller parts."""
        waiting = [(start, size) for start in range(0, len(rows), size)]
        while waiting:
            start, size = waiting.pop(0)
            part = rows[start:start + size]
            try:
                began = time.time()
                send(f'{key}:{start}:{size}', part)
                self.say(about, min(start + size, len(rows)), '/', len(rows), f'{time.time() - began:.1f}s')
            except Refused as refusal:
                self.refuse(f'{about}: {len(part)} after {start} in one command', refusal)
                if refusal.code != 'COMMAND_WRITE_TIMEOUT' or size <= 5:
                    raise
                waiting[:0] = [(start + n, size // 4) for n in range(0, len(part), size // 4)]

    def rota(self, name, begins, ends):
        key = f'rota:{begins}'
        workspace = self.command(key, 'coordinator', 'workspace.create',
                                 {'name': name, 'starts_on': begins.isoformat(), 'ends_on': ends.isoformat()})['workspace']

        def create(command_key, part):
            revision = self.revision_of(workspace)
            reply = self.command(command_key, 'coordinator', 'bulk.apply', {'reason': REASON, 'items': [{'item_kind': 'shift.create',
                'target_id': workspace['id'], 'expected_revision': revision, 'payload': item} for item in part]})
            if bad := [item for item in reply['items'] if item['result'] != 'changed']:
                raise ValueError(f"{name}: {bad[0]['issues']}")

        self.in_parts(f'{key}:teaching', f'{name} teaching', self.teaching(workspace, begins, ends), 100, create)
        self.in_parts(f'{key}:usual', f'{name} recurring', self.series, 100, lambda command_key, part: self.command(
            command_key, 'coordinator', 'series.expand', {'workspace_id': workspace['id'], 'series_ids': part},
            revision=self.revision_of(workspace)))
        return workspace

    def shift_ids(self, workspace):
        """Session ids, kept beside the report: reading them again would check the whole rota again."""
        if workspace['id'] not in self.kept:
            rows = self.get('coordinator', f"/api/workspaces/{workspace['id']}")['shifts']
            rows.sort(key=lambda row: (row['start'], row['id']))
            self.kept[workspace['id']] = [row['id'] for row in rows]
            # Sessions whose usual people may be taken off: the others are fixed to them.
            self.kept[workspace['id'] + ':loose'] = [row['id'] for row in rows if row['participants'] and not any(
                p['fixed'] for p in row['participants'])]
            self.ids_path.write_text(json.dumps(self.kept), encoding='utf-8')
        return self.kept[workspace['id']]

    def on_workspace(self, action, workspace):
        self.command(f"{workspace['id']}:{action}", 'coordinator', f'workspace.{action}', {'reason': REASON}, workspace['id'],
                     self.revision_of(workspace))
        self.say('draft', action)

    def revision_of(self, workspace):
        """Its revision without reading (and checking) the whole rota; an archived one is listed only on request."""
        rows = self.get('coordinator', '/api/workspaces?limit=100&include_archived=true')['workspaces']
        return next(row['revision'] for row in rows if row['id'] == workspace['id'])

    def refresh(self, workspace):
        """Bring the draft's captured rules and records up to date, as a coordinator does in the draft."""
        preview = self.command(f"{workspace['id']}:refresh:preview", 'coordinator', 'workspace.baseline.refresh.preview', {}, workspace['id'],
                               self.revision_of(workspace))
        self.command(f"{workspace['id']}:refresh:apply", 'coordinator', 'workspace.baseline.refresh.apply', {
            'expected_baseline_hash': preview['baseline']['snapshot_hash'], 'reason': REASON,
            'expected_comparison_hash': preview['comparison_hash'],
            'decisions': dict.fromkeys(preview['conflicts'], 'use_department')}, workspace['id'], preview['revision'])
        self.say('draft brought up to date', self.timings['workspace.baseline.refresh.apply'][-1:])

    def sessions_action(self, key, workspace, action, shift_ids):
        for start in range(0, len(shift_ids), 100):
            self.attempt(f'{key}:{start}', 'coordinator', 'shift.action', {'workspace_id': workspace['id'], 'action': action,
                         'shift_ids': shift_ids[start:start + 100], 'reason': REASON}, revision=self.revision_of(workspace))

    def closures(self, workspace):
        """Recurring sessions whose usual people are all away: the server proposes closing them, and half are closed."""
        proposed = self.get('coordinator', f"/api/workspaces/{workspace['id']}/closure-proposal")['sessions']
        self.say('closures proposed', len(proposed))
        self.sessions_action(f"{workspace['id']}:close", workspace, 'cancel', [
            row['shift_id'] for row in proposed if row.get('closure_allowed', True)][::2])

    def publish(self, workspace):
        for action, role in (('validate', 'coordinator'), ('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
            try:
                self.command(f"{workspace['id']}:{action}", role, 'workspace.' + action, {'reason': REASON}, workspace['id'],
                             self.revision_of(workspace))
            except Refused as refusal:
                findings = ((refusal.detail or {}).get('findings') or [])
                self.say(action, 'refused', Counter(f['code'] for f in findings if f.get('severity') == 'error').most_common(8))
                raise
            self.say('published month:', action)

    # -- rules -----------------------------------------------------------------------------------------------------
    def check(self, entry, lines, settings=None):
        return self.send('coordinator', 'POST', f'/api/rules/catalogue/{entry}/check',
                         json={'catalogue_version': 2, 'lines': lines, 'settings': settings or {}})

    def problem(self, entry, lines):
        """Why the server's own check refuses these lines (None: it does not)."""
        try:
            issues = self.check(entry, lines).get('issues') or []
        except Refused as refusal:
            return refusal
        return Refused(200, 'ISSUES', json.dumps(issues, ensure_ascii=False)[:600], None) if issues else None

    def admitted(self, entry, rows):
        """Lines the server accepts for this rule. Each refused line is recorded with the server's words."""
        kept = []
        for row in rows:
            problem = self.problem(entry, [row['line']])
            if problem:
                self.refuse(f"{entry}: {row['about']}", problem)
                # A refused date condition must not hide the rest of the variant: try it once without its Where.
                if 'relative' in json.dumps(row['line'].get('where')):
                    row['line'] = {**row['line'], 'where': None, 'note': row['about'] + ' (its date condition was refused)'}
                    problem = self.problem(entry, [row['line']])
            row['refused'] = bool(problem)
            if not problem:
                kept.append(row)
        return kept

    def propose(self, entry, rows, amendment):
        """Propose the whole rule; when the server refuses it, record that and leave out the lines written to be refused."""
        kept = self.admitted(entry, rows)
        for attempt in range(4):
            reply = self.attempt(f'rule:{entry}' + (f':{attempt}' if attempt else ''), 'coordinator', 'rule.propose', {
                'catalogue_id': entry, 'catalogue_version': 2, 'lines': [row['line'] for row in kept], 'reason': REASON, **amendment})
            if reply:
                return reply['record'], len(kept)
            last = self.refusals[-1]
            twice = {pair['line_ids'][1] for pair in last['detail'] or []} if last['code'] == 'DUPLICATE_LINES' else set()
            for row in kept:
                row['refused'] = row['line']['id'] in twice if twice else row['about'].startswith('REFUSE')
                if row['refused']:
                    self.say('  left out:', row['about'])
            kept = [row for row in kept if not row['refused']]
        raise ValueError(f'{entry} was refused')

    def rules(self):
        self.lines, proposals = build_lines(self), []
        entries = self.get('coordinator', '/api/rules/catalogue?version=2')['entries']
        existing = {e['id']: e['rule'] for e in entries if e['rule']}
        for entry, rows in self.lines.items():
            began, rule = time.time(), existing.get(entry)
            record, count = self.propose(entry, rows, {
                'expected_policy_id': rule['id'], 'expected_revision': rule['revision'],
                'expected_line_ids': [line['id'] for line in rule['definition']['rule']['lines']]} if rule else {})
            proposals.append((entry, record))
            self.say('rule', entry, f'{count}/{len(rows)} lines', f'{time.time() - began:.1f}s')
        # Fair share comes last: with its goals in force a new draft of this size can no longer be made within the time limit.
        self.activate('activate', [record for entry, record in proposals if entry != 'fair_share'])
        week = self.attempt('rota:week', 'coordinator', 'workspace.create', {'name': 'Week with its own numbers (test)',
            'starts_on': DRAFT[1].isoformat(), 'ends_on': (DRAFT[1] + timedelta(days=7)).isoformat()})
        if week:
            self.week = week['workspace']
            self.adjustments(self.week)
        self.activate('activate:fair-share', [record for entry, record in proposals if entry == 'fair_share'])

    def activate(self, key, records):
        if self.attempt(key, 'approver', 'policy.activate_many', {'reason': REASON, 'acknowledge_unresolved': True,
                'items': [{'policy_id': record['id'], 'expected_revision': record['revision']} for record in records]}):
            self.say('activated', len(records), 'rules')

    def waiting(self):
        """Changes left waiting for approval, a switched-off rule and changes that hold for the draft only."""
        entries = {e['id']: e for e in self.get('coordinator', '/api/rules/catalogue?version=2')['entries']}
        for entry, change in waiting_changes(self, entries).items():
            rule = entries[entry]['rule']
            self.attempt(f'waiting:{entry}', 'coordinator', 'rule.propose', {'catalogue_id': entry, 'catalogue_version': 2,
                'expected_policy_id': rule['id'], 'expected_revision': rule['revision'], 'reason': REASON,
                'expected_line_ids': [line['id'] for line in rule['definition']['rule']['lines']], **change})

    def adjustments(self, workspace):
        entries = {e['id']: e for e in self.get('coordinator', '/api/rules/catalogue?version=2')['entries']}
        for entry, mode, number, amount in (('workload_limit', 'set', 'max', 9), ('days_in_a_row', 'set', 'max', 7),
                                            ('weekends_in_a_row', 'off', None, None), ('duty_spacing', 'set', 'min', 1),
                                            ('people_per_session', 'off', None, None)):
            rule = entries[entry]['rule']
            if not rule:
                continue
            line = next((row for row in rule['definition']['rule']['lines'] if number in row['numbers']), None) if number else None
            self.attempt(f'adjust:{entry}:{mode}', 'coordinator', 'workspace.rule_adjust', {'policy_id': rule['id'], 'mode': mode,
                'reason': REASON, **({'line_id': line['id'], 'number': number, 'amount': amount} if line else {})},
                workspace['id'], self.revision_of(workspace))

    # -- the whole seed --------------------------------------------------------------------------------------------
    def run(self):
        me = self.get('coordinator', '/api/me')
        if me['deployment'] == 'production' or me['catalogue_version'] != 2:
            raise ValueError('Use a local development department with catalogue v2')
        self.zone = ZoneInfo(me['organisation']['timezone'])
        self.catalogue_page()
        self.department()
        self.staff()
        self.scheduling_groups()
        self.leave()
        self.series = self.usual_week()
        # Drafts are filled first: once a month is published and rules are in force, each save checks far more. They are
        # archived meanwhile, then restored and brought up to date, all through the usual commands.
        drafts, self.planted = [], Counter()
        for n, period in enumerate(self.periods(DRAFT), 1):
            draft = self.rota('Draft month (test)' if self.shape['rotas'] == 1 else f'Draft month, part {n} (test)', *period)
            shifts = self.shift_ids(draft)
            closed = shifts[::47]
            short = [key for key in self.kept.get(draft['id'] + ':loose', []) if key not in set(closed)][::4]
            for action, chosen in (('cancel', closed), ('unassign', short), ('lock', shifts[5::53])):
                self.sessions_action(f"{draft['id']}:{action}", draft, action, chosen)
                self.planted[action] += len(chosen)
            self.closures(draft)
            self.on_workspace('archive', draft)
            drafts.append(draft)
        published = []
        for n, period in enumerate(self.periods(PUBLISHED), 1):
            rota = self.rota('Published month (test)' if self.shape['rotas'] == 1 else f'Published month, part {n} (test)', *period)
            self.sessions_action(f"{rota['id']}:cancel", rota, 'cancel', self.shift_ids(rota)[::61])
            self.publish(rota)
            published.append(rota)
        self.rules()
        for draft in drafts:
            self.on_workspace('restore', draft)
            self.refresh(draft)
        self.waiting()
        self.report(published, drafts)

    def report(self, published, drafts):
        rows = {entry: {'lines': len(lines), 'refused': sum(row['refused'] for row in lines)} for entry, lines in self.lines.items()}
        value = {'size': self.size, 'published_workspace': published[0]['id'], 'draft_workspace': drafts[0]['id'],
                 'published_workspaces': [row['id'] for row in published], 'draft_workspaces': [row['id'] for row in drafts],
                 'adjusted_workspace': self.week and self.week['id'],
                 'planted': {'draft': dict(self.planted)}, 'rules': rows, 'ids': self.ids,
                 'about': {row['line']['id']: row['about'] for lines in self.lines.values() for row in lines},
                 'refusals': self.refusals, 'seconds': {kind: values for kind, values in self.timings.items()}}
        self.path.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding='utf-8')
        self.say('done:', sum(r['lines'] - r['refused'] for r in rows.values()), 'lines in', len(rows), 'rules,',
                 len(self.refusals), 'refusals recorded in', self.path)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--size', choices=SIZES, default='small')
    parser.add_argument('--credentials', default='.run/demo-credentials.json')
    parser.add_argument('--report', required=True)
    args = parser.parse_args()
    if urlsplit(args.origin).hostname not in ('127.0.0.1', 'localhost'):
        parser.error('Use a local development server')
    accounts = json.loads(Path(args.credentials).read_text(encoding='utf-8'))['accounts']
    seeder = Seeder(args.origin, accounts, args.size, args.report)
    with seeder.stack:
        seeder.run()


if __name__ == '__main__':
    main()
