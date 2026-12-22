"""Synthetic departments in four sizes and several kinds of organisation: exact replay, outcomes and polite seeding."""
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import httpx
import pytest

from apps.api import models
from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from scripts import golden_department
from scripts.golden_department import ALIASES, api_transport, day, load_department, seed_department
from scripts.golden_scenarios import compile_scenario
from scripts.synthetic_shapes import SHAPES
from tests.golden_checks import place
from tests.scheduler_departments import apply
from tests.synthetic_departments import limiter_clock, seed_synthetic


# Sessions in s and m. Every shape has 20 people in s and 60 in m.
SESSIONS = {'clinic': (82, 324), 'round-the-clock': (41, 249), 'multi-site': (50, 300), 'trainee-heavy': (20, 120),
            'service-desk': (26, 156), 'rtl-clock-change': (41, 249)}
CLINICAL_WORDS = ('clinic', 'patient', 'nurse', 'ward', 'consultant', 'resident', 'doctor', 'medical', 'hospital')


def zone_of(shape):
    return SHAPES.get(shape, {}).get('timezone', 'UTC')


def digest(size, shape, seed):
    return hashlib.sha256(json.dumps(load_department(size, zone_of(shape), shape, seed)).encode()).hexdigest()


def names_in(spec):
    """Every name the seed sends: catalogue records, people and the rota."""
    def walk(value):
        if isinstance(value, dict):
            yield from (part for key, part in value.items() if key in {'name', 'display_name'} and isinstance(part, str))
            for part in value.values():
                yield from walk(part)
        elif isinstance(value, list):
            for part in value:
                yield from walk(part)
    return list(walk([row['payload'] for row in spec['commands']]))


def test_every_shape_has_declared_counts_for_any_seed():
    assert set(SESSIONS) == {'clinic', *SHAPES}
    for shape, counts in SESSIONS.items():
        for size, people, sessions in zip('sm', (20, 60), counts):
            digests = set()
            for seed in (0, 1, 7, 2 ** 31):
                spec = load_department(size, zone_of(shape), shape, seed)
                assert (len(spec['people']), spec['session_count']) == (people, sessions), (shape, size, seed)
                keys = [row['key'] for row in spec['commands']]
                assert len(keys) == len(set(keys))
                assert all(len(name) <= 160 for name in names_in(spec))
                digests.add(digest(size, shape, seed))
            assert len(digests) == 4, (shape, size, 'each seed must give its own set')


def test_a_seed_replays_the_same_set_in_another_process():
    sets = [(size, 'clinic', seed) for size in ALIASES for seed in (0, 7)] + [
        (size, shape, 7) for size in 'sm' for shape in SHAPES]
    code = ('import json, sys; from tests.test_synthetic_departments import digest;'
            'print(json.dumps([digest(*row) for row in json.loads(sys.argv[1])]))')
    other = subprocess.run([sys.executable, '-c', code, json.dumps(sets)], cwd=Path(__file__).parents[1], check=True,
                           capture_output=True, text=True, env={**os.environ, 'PYTHONHASHSEED': '12345'})
    assert json.loads(other.stdout) == [digest(*row) for row in sets]


def test_size_aliases_and_refused_combinations():
    for alias, size in ALIASES.items():
        assert load_department(alias) == load_department(size)
    for size, zone, shape, seed in [('l', 'UTC', 'multi-site', 0), ('s', 'UTC', 'unknown', 0), ('s', 'UTC', 'clinic', -1),
                                    ('s', 'UTC', 'rtl-clock-change', 0)]:
        with pytest.raises(ValueError):
            load_department(size, zone, shape, seed)


def test_the_service_desk_is_not_a_clinical_organisation():
    names = ' '.join(names_in(load_department('m', shape='service-desk'))).lower()
    assert 'help desk' in names and not [word for word in CLINICAL_WORDS if word in names]


def findings_for(data, department, case, placements):
    """The findings of the case's rule and code about the people and sessions placed, on an otherwise empty rota."""
    ids, draft = department.ids, deepcopy(data)
    ranks = department.spec['people']
    sessions = department.sessions(draft)
    placed, people = set(), set()
    for series, offset, members in placements:
        shift = sessions[series, day(offset)]
        lead = next((ids[key] for key, _ in members if ranks[key]['rank'] == 'lead'), None)
        rows = []
        for key, team_lead in members:
            row = {'person_id': ids[key], 'team_lead': team_lead}
            if series == 'clinic-0-training':
                row.update({'participation': 'supervisor'} if ids[key] == lead else
                           {'participation': 'trainee', 'supervisor_person_id': lead})
            rows.append(row)
            people.add(ids[key])
        place(draft, shift['id'], rows)
        placed.add(shift['id'])
    return [f for f in finding_observations(evaluate(draft)) if f['code'] == case['code']
            and f.get('rule_id') == ids[case['rule']] and (f.get('person_id') in people or f.get('shift_id') in placed)]


def check_shape(h, size, shape, seed, record_property):
    department = seed_synthetic(h, size, shape, seed)
    spec, ids, data = department.spec, department.ids, department.snapshot()
    sessions = department.sessions(data)
    assert len(data['focus_ids']) == len(sessions) == spec['session_count']
    names = {row['display_name'] for row in data['people'].values()}
    sent = {item['payload']['value']['display_name'] for row in spec['commands'] if row['key'].endswith('-staff')
            for item in row['payload']['items']}
    assert len(sent) == len(spec['people']) and sent <= names

    for case in spec['expect']['cases']:
        about = (shape, seed, case['rule'], case['code'])
        found = findings_for(data, department, case, case['breach'])
        assert found, (*about, 'the rule did not bind')
        assert {f['severity'] for f in found} == {'error'}, about
        assert not findings_for(data, department, case, case['near_miss']), (*about, 'the allowed placement was refused')

    if shape == 'rtl-clock-change':
        hours = {key[1]: (datetime.fromisoformat(row['end']) - datetime.fromisoformat(row['start'])).total_seconds() / 3600
                 for key, row in sessions.items() if key[0] == 'clinic-0-night'}
        assert {date for date, length in hours.items() if length != 8} == {day(12)} and hours[day(12)] == 7

    data['generation_options'] = department.receipt['generation_options']
    result = generate(data, spec['expect']['search_seconds'], workers=1)
    record_property('synthetic_solver_status', result['solver_status'])
    record_property('synthetic_solver_timings', str(result.get('phase_timings')))
    assert result['solver_status'] in spec['expect']['statuses'], (shape, size, seed, result['status'])
    assert result['status'] == 'candidate_feasible', result['status']
    after = apply(data, result)
    checked = evaluate(after)
    assert checked['error_count'] == 0, [(f['code'], f.get('rule_id')) for f in checked['findings'] if f['severity'] == 'error']
    shortages = {f['shift_id']: f for f in finding_observations(checked)
                 if f['code'] == 'SCOPED_COVERAGE_GAP' and f['rule_id'] == ids['people_per_session']}
    expected = {sessions[key, day(value['day'])]['id']: value['count'] for key, value in spec['expect']['shortages'].items()}
    assert shortages.keys() == expected.keys()
    for sid, count in expected.items():
        assert shortages[sid]['severity'] == 'warning'
        assert shortages[sid]['detail']['required'] - shortages[sid]['detail']['available'] == count


@pytest.mark.parametrize('shape', SHAPES)
def test_small_shape(cp_sat_engine, shape, record_property):
    check_shape(cp_sat_engine, 's', shape, 0, record_property)


@pytest.mark.cpu_budget
@pytest.mark.parametrize('seed', [0, 7])
@pytest.mark.parametrize('shape', SHAPES)
def test_medium_shape(cp_sat_engine, shape, seed, record_property):
    check_shape(cp_sat_engine, 'm', shape, seed, record_property)


class Recorded:
    """A signed-in client that keeps what it sent, what came back and the limiter's window it was counted in."""

    def __init__(self, client, windows):
        self.client, self.windows, self.log = client, windows, []

    def request(self, method, path, **options):
        response = self.client.request(method, path, **options)
        if method == 'POST':
            self.log.append((options['headers']['Idempotency-Key'], response.status_code,
                             response.headers.get('Retry-After'), self.windows[-1]))
        return response


def check_pacing(clients, waits, limit):
    """Every refusal came from a full window, was waited out in full and its command sent again; no window took more than
    the limit. A window ends by itself too, not only by a pause, so the limiter's own windows are counted."""
    refusals = []
    for recorded in clients.values():
        accepted = Counter()
        for index, (key, status, retry_after, window) in enumerate(recorded.log):
            if status == 429:
                refusals.append(int(retry_after))
                assert accepted[window] == limit and recorded.log[index + 1][0] == key
            else:
                assert status == 200
                accepted[window] += 1
        assert max(accepted.values()) <= limit, accepted
    assert refusals and sorted(refusals) == sorted(waits)


# 12 commands at 5 a minute. The minute also turns by itself after `turn` of them (12: not before they are all sent).
@pytest.mark.parametrize('turn, pauses', [(12, 2), (1, 2), (5, 1)])
def test_seeding_waits_for_the_products_own_rate_limit(h, turn, pauses):
    object.__setattr__(h.settings, 'rate_commands_per_minute', 5)
    spec = load_department('s', shape='service-desk')
    creates = [row for row in spec['commands'] if row['role'] == 'admin'][:12]
    client, last_second = h.client('admin'), models.now().replace(second=59, microsecond=0)
    with limiter_clock(lambda: last_second + timedelta(seconds=len(admin.log) >= turn)) as (sleep, waits, windows):
        admin = Recorded(client, windows)
        command, read, committed = api_transport({'admin': admin}.__getitem__, sleep)
        receipt = compile_scenario(command, {**spec, 'commands': creates}, read=read, committed=committed)
    assert receipt['ids'].keys() >= {row['key'] for row in creates if 'bulk_records' not in row}
    assert len(waits) == pauses
    check_pacing({'admin': admin}, waits, 5)


@pytest.mark.cpu_budget
def test_largest_size_seeds_within_the_default_rate_limit(h):
    assert h.settings.rate_commands_per_minute == 120
    clients = {}
    with limiter_clock() as (sleep, waits, windows):
        transport = api_transport(lambda role: clients.setdefault(role, Recorded(h.client(role), windows)), sleep)
        spec = load_department('xl', h.get('coordinator', '/api/me')['organisation']['timezone'])
        receipt = seed_department(spec, *transport)
    assert len(spec['people']) == 480 and set(spec['people']) <= receipt['ids'].keys()
    check_pacing(clients, waits, 120)


def rate_limited_server(limit, retry_after=lambda left: str(left)):
    """A command endpoint with a fixed 60-second window for each caller, on a clock that only `advance` moves."""
    clock, hits, taken = [0], {}, []

    def answer(request):
        window = request.headers['X-Role'], clock[0] // 60
        hits[window] = hits.get(window, 0) + 1
        if hits[window] > limit:
            return httpx.Response(429, headers={'Retry-After': retry_after(60 - clock[0] % 60)},
                                  json={'error': {'code': 'RATE_LIMITED'}})
        taken.append(request.headers['Idempotency-Key'])
        return httpx.Response(200, json={})

    def advance(seconds):
        clock[0] += seconds
    transport = httpx.MockTransport(answer)
    clients = {role: httpx.Client(transport=transport, base_url='http://test', headers={'X-Role': role})
               for role in golden_department.ROLES}
    return clients, advance, clock, taken


def test_all_commands_of_the_largest_size_arrive_once_and_in_order():
    clients, sleep, clock, taken = rate_limited_server(120)
    command, _, _ = api_transport(clients.__getitem__, sleep)
    rows = load_department('xl')['commands']
    for row in rows:
        command(row['role'], row['kind'], row['payload'], target=None, revision=None, key=row['key'])
    assert taken == [row['key'] for row in rows]
    # 345 administrator commands are the longest queue: three windows, so two pauses of a minute.
    assert clock[0] == 120


@pytest.mark.parametrize('retry_after, sent', [('', 1), ('soon', 1), ('0', 1), ('3600', 1), ('1', golden_department.RATE_ATTEMPTS)])
def test_seeding_stops_when_the_server_gives_no_usable_wait_or_keeps_refusing(retry_after, sent):
    clients, sleep, clock, _ = rate_limited_server(0, lambda left: retry_after)
    command, _, _ = api_transport(clients.__getitem__, sleep)
    with pytest.raises(ValueError, match='HTTP 429 .RATE_LIMITED'):
        command('admin', 'catalogue.create', {}, target=None, revision=None, key='one')
    assert clock[0] == sent - 1


def run_command(monkeypatch, capsys, *arguments):
    monkeypatch.setattr(sys, 'argv', ['golden_department', *arguments])
    with pytest.raises(SystemExit) as stopped:
        golden_department.main()
    return stopped.value.code, capsys.readouterr().err


def test_command_prints_the_seed_it_drew_and_only_signs_in_to_this_computer(monkeypatch, capsys, tmp_path):
    missing = ('--credentials', str(tmp_path / 'none.json'))
    code, output = run_command(monkeypatch, capsys, '--local', 'http://127.0.0.1:1', '--size', 's', '--seed', 'random', *missing)
    drawn = json.loads(output.split('Seeding ', 1)[1].split('\n', 1)[0])
    assert code == 2 and drawn['seed'] > 0 and drawn['size'] == 's' and 'init-demo' in output
    for arguments in (('--local', 'http://rota.example.test'), ('--api-base', 'http://127.0.0.1:1'),
                      ('--local', 'http://127.0.0.1:1', '--size', 'xl', '--shape', 'multi-site')):
        code, output = run_command(monkeypatch, capsys, *arguments, *missing)
        assert code == 2 and 'Seeding' not in output
