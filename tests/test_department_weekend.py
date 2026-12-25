"""New weekend rules and preferences start from the department's weekend, and the limits a screen states are the contract's."""
from itertools import combinations
import json
from pathlib import Path
import re
import subprocess

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.weekends import weekend_shape
from tests.test_client_toast_save import FAKE_DOM
from tests.test_staff_wishes import wish

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
DEFAULT = {'weekend_start': s.WEEKEND_START_DEFAULT, 'weekend_days': s.WEEKEND_DAYS_DEFAULT}


def run_node(client_modules, body, payload=None):
    script = (FAKE_DOM + f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
              f"const rc=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
              f"const p=JSON.parse(process.argv[1]);console.log(JSON.stringify({body}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize(('days', 'minimum', 'expected'), [
    ([5, 6], 1, (5, 2)), ([4, 5], 1, (4, 2)), ([0, 6], 1, (6, 2)), ([4, 5, 6], 1, (4, 3)),
    ([4], 1, (4, 1)), ([4], 2, (4, 2)),
    ([], 1, tuple(DEFAULT.values())), (None, 1, tuple(DEFAULT.values())), ([2, 5], 1, tuple(DEFAULT.values())),
    ([0, 1, 2, 3], 1, tuple(DEFAULT.values())),
])
def test_a_departments_weekend_days_become_one_rule_shape(days, minimum, expected):
    assert tuple(weekend_shape(days, minimum).values()) == expected


def test_the_client_reads_every_weekend_as_the_server_does(client_modules):
    cases = [[list(days), minimum] for size in range(7) for days in combinations(range(7), size) for minimum in (1, 2)]
    got = run_node(client_modules, 'p.map(([days,minimum])=>d.departmentWeekend(minimum,days))', cases)
    assert got == [weekend_shape(days, minimum) for days, minimum in cases]


def test_a_new_catalogue_rule_starts_from_the_department_weekend_and_a_saved_one_stays(client_modules):
    entry = {'line_settings': {'max_consecutive_weekends': ['weekend_start', 'weekend_days', 'overtime_only']}, 'default_settings': {}}
    saved = {**entry, 'rule': {'definition': {'rule': {'settings': {}}}}}
    other = {'line_settings': {'max_hours': ['window']}, 'default_settings': {'max_hours': {'window': 'week'}}}
    got = run_node(client_modules, '(()=>{const read=()=>p.map(e=>rc.settingsOf(e)),usual=read();d.setWeekend([5,6]);return [usual,read()];})()',
                   [entry, saved, other])
    assert got[0] == [{}, {}, other['default_settings']]
    assert got[1] == [{'max_consecutive_weekends': {'weekend_start': 5, 'weekend_days': 2}}, {}, other['default_settings']]


@pytest.mark.parametrize(('given', 'expected'), [({}, (5, 2)), ({'weekend_start': 6, 'weekend_days': 3}, (6, 3))])
def test_a_weekend_preference_without_a_weekend_means_the_departments(h, given, expected):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).weekend_days = [5, 6]
    made = wish(h, '2026-10-01', 'whole_weekends', last='2026-10-31', **given)['wish']
    assert (made['weekend_start'], made['weekend_days']) == expected


def test_screens_state_the_contracts_limits_and_never_their_own_numbers():
    texts = {name: (SRC / name).read_text(encoding='utf-8') for name in (
        'accounts.ts', 'date_sets.ts', 'staff_import.ts', 'fairness.ts', 'feedback.ts', 'person_profile.ts',
        'schedule_export.ts', 'app.ts', 'forms.ts', 'balance_goal.ts', 'agenda.ts')}
    copies = re.compile(r"12 characters|minLength:12\b|limit:1_000_000|limit:1024\*1024|\b1 MB\b|first 500 sessions|after 180 days"
                        r"|25,000 rows|up to 100 sessions|1,000 data rows|up to 366 days|weekend_start:4\b|weekend_start\?\?4\b"
                        r"|TURNAROUND_HOURS=12\b")
    found = [f'{name}: {match.group(0)}' for name, text in texts.items() for match in copies.finditer(text)]
    assert not found, f'Read these from the generated contract: {found}'
