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
from tests.test_bulk_wish_dev_merge import apply_checked, preview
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
    saturday_sunday(h)
    made = wish(h, '2026-10-01', 'whole_weekends', last='2026-10-31', **given)['wish']
    assert weekend_of(made) == expected


def saturday_sunday(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).weekend_days = [5, 6]


def weekend_of(row):
    return row['weekend_start'], row['weekend_days']


def update(h, row, **changed):
    fields = {key: row[key] for key in ('person_id', 'first_day', 'last_day', 'kind', 'points')} | changed
    return h.command('staff', 'wish.update', fields, row['id'], row['revision'])


def test_an_update_that_names_no_weekend_keeps_the_preferences_own(h):
    saved = wish(h, '2026-10-01', 'whole_weekends', last='2026-10-31')['wish']
    saturday_sunday(h)
    changed = update(h, saved, points=2)
    assert (changed['wish']['points'], weekend_of(changed['wish'])) == (2, (4, 2))
    # Undo of a row from before weekends were stored sends null, and null stays.
    undone = update(h, changed['wish'], weekend_start=None, weekend_days=None)['wish']
    assert weekend_of(undone) == (None, None)
    assert weekend_of(update(h, undone, points=1)['wish']) == (None, None)


def test_a_preference_changed_to_a_weekend_kind_takes_the_departments_weekend(h):
    saturday_sunday(h)
    saved = wish(h, '2026-10-01')['wish']
    assert weekend_of(saved) == (None, None)
    changed = update(h, saved, kind='whole_weekends')['wish']
    assert weekend_of(changed) == (5, 2)
    assert weekend_of(update(h, changed, kind='prefer_off')['wish']) == (None, None)


def test_a_whole_weekend_has_two_days_where_the_department_or_the_preference_has_one(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).weekend_days = [6]
    saved = wish(h, '2026-10-01', 'max_weekends_in_row', last='2026-10-31', limit=1)['wish']
    assert weekend_of(saved) == (6, 1)
    assert weekend_of(update(h, saved, kind='whole_weekends')['wish']) == (6, 2)


@pytest.mark.parametrize(('before', 'after', 'expected'), [
    ('whole_weekends', 'prefer_off', (None, None)), ('prefer_off', 'whole_weekends', (5, 2))])
def test_bulk_changes_a_preference_to_or_from_a_weekend_kind(h, before, after, expected):
    saturday_sunday(h)
    saved = wish(h, '2026-10-01', before)['wish']
    body = {'item_kind': 'wish.update', 'changes': [{'field': 'kind', 'how': 'set', 'value': after}],
            'reason': 'Synthetic change of kind',
            'items': [{'target_id': saved['id'], 'expected_revision': saved['revision']}]}
    check = preview(h, 'staff', body)
    assert check['counts']['ready'] == 1, check
    apply_checked(h, 'staff', body, check)
    rows = {row['id']: row for row in h.get('staff', '/api/wishes?start=2026-10-01&end=2026-11-01')['wishes']}
    assert (rows[saved['id']]['kind'], weekend_of(rows[saved['id']])) == (after, expected)


def test_screens_state_the_contracts_limits_and_never_their_own_numbers():
    texts = {name: (SRC / name).read_text(encoding='utf-8') for name in (
        'accounts.ts', 'date_sets.ts', 'staff_import.ts', 'fairness.ts', 'feedback.ts', 'person_profile.ts',
        'schedule_export.ts', 'app.ts', 'forms.ts', 'balance_goal.ts', 'agenda.ts')}
    copies = re.compile(r"12 characters|minLength:12\b|limit:1_000_000|limit:1024\*1024|\b1 MB\b|first 500 sessions|after 180 days"
                        r"|25,000 rows|up to 100 sessions|1,000 data rows|up to 366 days|weekend_start:4\b|weekend_start\?\?4\b"
                        r"|TURNAROUND_HOURS=12\b")
    found = [f'{name}: {match.group(0)}' for name, text in texts.items() for match in copies.finditer(text)]
    assert not found, f'Read these from the generated contract: {found}'
