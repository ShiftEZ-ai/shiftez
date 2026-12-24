"""Findings about a person's own duties read the same on every staff output: fixed words and the person's own numbers."""
from contextlib import contextmanager
import csv
from io import StringIO
import json
import re

import pytest
from sqlalchemy import event

from apps.api import models as m
from apps.api.services import schedule_view
from packages.contracts import schemas as s
from packages.domain.time import aware
from packages.domain.validation import evaluate

DAY = ('2026-10-04T22:00:00+00:00', '2026-10-05T22:00:00+00:00')  # Monday 5 October in the fixture's zone
HOURS = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
TURNS = ('DUTY_TURNS', 'Your duty on this day is outside its planned order of turns')
# Stored kind: the detail its check keeps, and the staff kind and words.
CASES = {
    'MAX_HOURS': ({'actual': 52.5, 'maximum': 48}, 'Your hours are above the limit (52.5 h, limit 48 h)'),
    'CONSECUTIVE_DAYS': ({'days': 8, 'maximum': 6}, 'You work too many days in a row (8 days, limit 6)'),
    'TRAVEL_BUFFER': ({'actual_hours': 0.5, 'required_hours': 1.0},
                      'There is too little travel time between your duties (0.5 h, needs 1 h)'),
    'RUN_TOO_SHORT': ({}, 'You work fewer days in a row than preferred'),
    'RUN_TOO_LONG': ({}, 'You work more days in a row than preferred'),
    'DAYS_OFF_SHORT': ({}, 'You have fewer days off together than preferred'),
    'WEEKENDS_TOO_LONG': ({}, 'You work more weekends in a row than preferred'),
    'WEEKEND_SPLIT': ({}, 'You work only part of a weekend'),
    'WEEKEND_TYPES_DIFFER': ({}, 'Your duties differ across a weekend'),
    'SHIFT_SUCCESSION': ({}, 'One of your duties follows another sooner than preferred'),
    'SUPERVISION_CONTINUITY': ({'minimum_pairings': 1, 'period_days': 14},
                               'Your supervision in this rotation is less regular than the rule asks for (at least 1 every 14 days)'),
    'DUTY_ALTERNATION_SPLIT': ({}, TURNS), 'DUTY_ALTERNATION_PRIORITY': ({}, TURNS), 'DUTY_ALTERNATION_ORDER': ({}, TURNS)}
WITHOUT_SESSION = {'SUPERVISION_CONTINUITY'}
SHOWN = {TURNS} | {(code, words) for code, (_, words) in CASES.items() if words != TURNS}


def stored_rows(person_id, shift_id, other_id, other_name):
    """One stored row per kind, each naming another person in its message and detail; the turns are three on one day."""
    other = {'person_id': other_id, 'display_name': other_name, 'turns': 1}
    return [{'code': code, 'severity': 'error' if code == 'DUTY_ALTERNATION_SPLIT' else 'warning', 'message': f'Stored words about {other_name}', 'person_id': person_id,
             'shift_id': None if code in WITHOUT_SESSION else shift_id, 'rule_id': None, 'rule_version': None,
             'start': (DAY if code == 'DUTY_ALTERNATION_ORDER' else HOURS)[0],
             'end': (DAY if code == 'DUTY_ALTERNATION_ORDER' else HOURS)[1],
             'remediation_type': 'override' if code == 'DUTY_ALTERNATION_SPLIT' else 'schedule',
             'detail': {**detail, 'skipped_candidates': [other], 'higher_tier_candidates': [other],
                        'earlier_same_day_candidates': [other], 'best_supervisor_id': other_id,
                        'windows': [{'pairings': {other_id: 1}}]}} for code, (detail, _) in CASES.items()]


@contextmanager
def published_with(rows):
    """Publish with these rows in the issued check, as an engine that found them would."""
    def add(_mapper, _connection, publication):
        check = publication.validation
        publication.validation = {**check, 'findings': [*check['findings'], *rows],
                                  'warning_count': check['warning_count'] + len(rows)}
    event.listen(m.Publication, 'before_insert', add)
    try:
        yield
    finally:
        event.remove(m.Publication, 'before_insert', add)


@pytest.mark.parametrize('code', CASES)
def test_own_duty_finding_has_fixed_words(code):
    detail, words = CASES[code]
    sid = None if code in WITHOUT_SESSION else 'session'
    row = {'code': code, 'person_id': 'me', 'shift_id': sid, 'message': 'Stored words', 'detail': detail}
    said = words[1] if words == TURNS else words
    assert schedule_view.staff_finding_message(row, 'me') == said
    # A saved reply is read again in the same words; odd stored numbers leave only the words.
    assert schedule_view.staff_finding_message({**row, 'message': said, 'detail': {}}, 'me') == said
    if said.endswith(')'):  # the check's numbers come first, and only plain numbers are read back
        assert schedule_view.staff_finding_message({**row, 'message': re.sub(r'\d+', '9', said)}, 'me') == said
        assert schedule_view.staff_finding_message({**row, 'message': re.sub(r'\d+', 'e+', said), 'detail': {}}, 'me') == said.partition(' (')[0]
    if said.endswith(')'):  # beside any stored detail, only its own good numbers count
        for stored in ({**detail, next(iter(detail)): 'odd'}, dict([*detail.items()][:1]), {'other': 1}):
            assert schedule_view.staff_finding_message({**row, 'message': said, 'detail': stored}, 'me') == said.partition(' (')[0]
    odd = {**row, 'detail': dict.fromkeys(detail, 'Stored words')}
    assert schedule_view.staff_finding_message(odd, 'me') == said.partition(' (')[0]
    assert schedule_view.staff_finding_message({**row, 'person_id': 'other'}, 'me') is None


@pytest.mark.parametrize('code', ['WORK_APART', 'WORK_TOGETHER', 'A_KIND_ADDED_LATER'])
def test_an_unlisted_kind_stays_with_planners(code):
    assert schedule_view.staff_finding_message({'code': code, 'person_id': 'me', 'shift_id': None, 'message': 'Words'}, 'me') is None


def test_every_staff_output_reads_own_duty_findings_alike(h, monkeypatch):
    from apps.api import main
    own, other = h.seed['people'][:2]
    name = next(p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people'] if p['id'] == other)
    rota = h.shift(h.workspace(), *HOURS, people=[own])['workspace']
    with published_with(rows := []):
        rows += stored_rows(own, h.detail(rota)['shifts'][0]['id'], other, name)
        publication = h.publish(rota)['publication_id']
    monkeypatch.setattr(main, 'asset_url', lambda *_: '/assets/print.css')
    window = 'start=2026-10-04&end=2026-10-11'
    source = h.get('staff', f'/api/publications/{publication}')['publication']
    staff = h.client('staff')
    export = staff.post(s.SCHEDULE_EXPORT_PATH, json={'format': 'csv', 'grouping': 'day', 'include_findings': True, 'source': {
        'kind': 'published', 'id': publication, 'sequence': source['sequence'], 'current': source['current'],
        'in_force_until': source['effective_until'] or source['ends_on']}})
    printed = staff.get(f'/api/reports/{publication}?format=print&layout=week&on=2026-10-04')
    answers = {'sessions': h.get('staff', '/api/schedule/sessions?' + window)['findings'],
               'score': h.get('staff', f'/api/people/{own}/score')['published']['findings'],
               'timeline': h.get('staff', '/api/timeline?' + window)['people'][0]['conflicts'],
               'person timeline': h.get('staff', f'/api/people/{own}/timeline?{window}')['people'][0]['conflicts']}
    for output, findings in answers.items():
        text = json.dumps(findings)
        assert not [value for value in (other, name, 'DUTY_ALTERNATION', 'Stored words') if value in text], output
        found = [(row['code'], row['message']) for row in findings]
        assert SHOWN <= set(found) and len(found) == len(set(found)), output
        [turns] = [row for row in findings if row['code'] == 'DUTY_TURNS']
        assert turns['shift_id'] is None and [aware(turns[key]) for key in ('start', 'end')] == [aware(at) for at in DAY]
        assert not turns.get('detail') and turns['severity'] == 'warning' and turns.get('remediation_type', 'schedule') == 'schedule'
    table = [cell for row in csv.reader(StringIO(export.content.decode('utf-8-sig'), newline='')) for cell in row]
    for output, response, cells in (('export', export, table), ('print', printed, None)):
        assert response.status_code == 200, (output, response.text[:200])
        assert not [value for value in (other, name, 'DUTY_ALTERNATION', 'Stored words') if value in response.text], output
        for code, words in SHOWN:
            assert (code in cells and words in cells) if cells else (code in response.text and words in response.text), (output, code)
    # Planners read the stored rows.
    planner = [row for person in h.get('coordinator', '/api/timeline?' + window)['people'] for row in person['conflicts']]
    assert {row['code'] for row in planner} >= set(CASES) and name in json.dumps(planner)


def test_real_checks_store_what_the_staff_words_read(h):
    """Rows a real rota check stores, so the kinds, their sessions and their numbers are the ones the words expect."""
    own, peer = h.seed['people'][:2]
    rota = h.workspace()
    for day in ('05', '06', '07', '09'):  # Monday to Wednesday, then Friday
        rota = h.shift(rota, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=[own])['workspace']
    rota = h.shift(rota, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[peer])['workspace']
    me, advice = {'person_id': own}, {'severity': 'advisory'}
    h.policy({'kind': 'max_hours', 'hours': 10, 'window': 'week'}, me)
    h.policy({'kind': 'max_consecutive_days', 'maximum': 2}, me)
    h.policy({'kind': 'run_length', 'maximum': 2}, me, **advice)
    h.policy({'kind': 'run_length', 'minimum': 2}, me, **advice)
    h.policy({'kind': 'days_off_run', 'minimum': 2}, me, **advice)
    h.policy({'kind': 'duty_alternation', 'alternation_unit': 'session', 'tolerance_percent': 0, 'tolerance_units': 0}, **advice)
    found = {}
    for row in evaluate(h.snapshot(h.refresh_draft_baseline(rota)))['findings']:
        if row['person_id'] == own:
            found.setdefault(row['code'], []).append(row)
    said = {code: schedule_view.staff_finding_message(rows[0], own) for code, rows in found.items()}
    assert said['MAX_HOURS'] == 'Your hours are above the limit (16 h, limit 10 h)'
    assert said['CONSECUTIVE_DAYS'] == 'You work too many days in a row (3 days, limit 2)'
    assert {'RUN_TOO_LONG', 'RUN_TOO_SHORT', 'DAYS_OFF_SHORT', 'DUTY_ALTERNATION_ORDER'} <= said.keys() and None not in [
        said[code] for code in CASES if code in said]
