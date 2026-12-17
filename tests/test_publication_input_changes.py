"""Issued versus current assessment of a published rota, and INPUT CHANGED AFTER PUBLICATION advisories."""
import copy
import json
from datetime import date
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.services.published_inputs import publication_input_changes
from packages.contracts import schemas as s
from packages.domain.publication_inputs import INPUT_CHANGED_AFTER_PUBLICATION, UNAVAILABLE, input_changes
from .conftest import TEST_PASSWORD
from .governance_support import identity, second_department
from .test_organisation_isolation import second_organisation
from .test_published_operational import frozen
from .test_resources_calendars import attach, calendar, update

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
DUTY = ('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00')


def published(h):
    """One duty on Sunday 4 October in a clinic whose calendar opens on Sundays 08:00-12:00."""
    cal = calendar(h)
    attach(h, cal)
    draft = h.shift(h.workspace('Synthetic issued rota', '2026-10-04', '2026-10-08'), *DUTY)
    assert draft['validation']['valid']
    pub = h.publish(draft['workspace'])['publication_id']
    return cal, pub


def coverage(h, pub, role='coordinator'):
    return h.get(role, f'/api/publications/{pub}/coverage')


def changed(body, kind, ident=None):
    rows = [row for row in body['input_changes'] if row['kind'] == kind and ident in (None, row['id'])]
    assert all(row['code'] == INPUT_CHANGED_AFTER_PUBLICATION and row['severity'] == 'info' for row in rows)
    return rows


def fields(row):
    return {change['field']: (change['published'], change['current']) for change in row['changes']}


def bump_inputs(h, db):
    db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def evidence(body):
    return json.dumps(body['issued'], sort_keys=True)


@BOTH
def test_unchanged_publication_has_labelled_assessments_and_no_advisory(h):
    _, pub = published(h)
    body = coverage(h, pub)
    assert body['label'] == s.CURRENT_ASSESSMENT_LABEL
    assert body['basis'] == f'As published, re-checked against {s.LIVE_RECHECK_BASIS}. Not attendance.'
    assert body['issued']['label'] == s.ISSUED_ASSESSMENT_LABEL
    assert body['issued']['basis'] == s.ISSUED_ASSESSMENT_BASIS
    assert body['issued']['valid'] is True and body['issued']['error_count'] == 0
    assert body['evaluation']['valid'] is True
    assert body['input_changes'] == []


@BOTH
def test_used_calendar_change_is_advised_and_issued_evidence_stays(h):
    cal, pub = published(h)
    before, issued = frozen(h, pub), evidence(coverage(h, pub))
    saved = update(h, 'operating_calendars', cal, definition={**cal['definition'], 'overrides': [
        {'on': '2026-10-04', 'label': 'Synthetic closed day'}]})
    assert saved['definition']['overrides'][0]['on'] == '2026-10-04'
    body = coverage(h, pub)
    row, = changed(body, 'operating_calendars', cal['id'])
    assert row['name'] == cal['name'] and row['current_available'] is True
    # Today's value is the calendar as saved (normalised), the published one as recorded.
    assert fields(row) == {'definition.overrides': ({'available': True, 'value': cal['definition']['overrides']},
                                                    {'available': True, 'value': saved['definition']['overrides']})}
    assert evidence(body) == issued and frozen(h, pub) == before
    # The current safety assessment keeps today's duty-time calendar check and its blocking effect.
    assert any(f['code'] == 'CALENDAR_CLOSED' and f['severity'] == 'error' for f in body['evaluation']['findings'])
    assert body['evaluation']['valid'] is False and body['issued']['valid'] is True


@BOTH
@pytest.mark.parametrize('inactive_from', [date(2026, 10, 6), date(2026, 10, 4)], ids=['after-duty', 'on-duty-day'])
def test_dated_deactivation_is_advised_on_both_sides_of_its_effective_date(h, inactive_from):
    _, pub = published(h)
    person_id = h.seed['people'][0]
    before, issued = frozen(h, pub), evidence(coverage(h, pub))
    with transaction(h.app.state.engine, write=True) as db:
        person = db.get(m.Person, person_id)
        person.active, person.inactive_from = False, inactive_from
        bump_inputs(h, db)
    body = coverage(h, pub)
    row, = changed(body, 'people', person_id)
    # The publication never recorded active dates: the published value is unavailable, never inferred.
    assert fields(row) == {'active': (UNAVAILABLE, {'available': True, 'value': False}),
                           'inactive_from': (UNAVAILABLE, {'available': True, 'value': inactive_from.isoformat()})}
    assert evidence(body) == issued and frozen(h, pub) == before
    # The live duty-time check reports an assignee inactive for the duty as NOT_ELIGIBLE (attendance_blockers).
    inactive = [f for f in body['evaluation']['findings'] if f['code'] in {'NOT_ELIGIBLE', 'PERSON_INACTIVE'}]
    if inactive_from > date(2026, 10, 4):
        assert inactive == [] and body['evaluation']['valid'] is True
    else:
        assert inactive and all(f['code'] == 'NOT_ELIGIBLE' and f['severity'] == 'error' for f in inactive)
        assert body['evaluation']['valid'] is False
    assert body['issued']['valid'] is True


@BOTH
def test_tightened_mandatory_cover_keeps_live_error_and_names_published_and_current_minimum(h):
    _, pub = published(h)
    before, issued = frozen(h, pub), evidence(coverage(h, pub))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.AssignmentType, h.seed['type'])
        definition = copy.deepcopy(row.definition)
        assert definition['requirements'][0]['minimum'] == 1
        definition['requirements'][0]['minimum'] = 2
        row.definition, row.revision = definition, row.revision + 1
        bump_inputs(h, db)
    body = coverage(h, pub)
    row, = changed(body, 'types', h.seed['type'])
    assert fields(row)['definition.requirements.0.minimum'] == ({'available': True, 'value': 1},
                                                                 {'available': True, 'value': 2})
    assert any(f['code'] == 'COVERAGE_GAP' and f['severity'] == 'error' and f['detail']['required'] == 2
               for f in body['evaluation']['findings'])
    assert body['evaluation']['valid'] is False and body['issued']['valid'] is True
    assert evidence(body) == issued and frozen(h, pub) == before


@BOTH
def test_advisories_reach_only_team_readers_in_the_same_department(h):
    cal, pub = published(h)
    with transaction(h.app.state.engine, write=True) as db:
        person = db.get(m.Person, h.seed['people'][0])
        person.active, person.inactive_from = False, date(2026, 10, 6)
        bump_inputs(h, db)
    update(h, 'operating_calendars', cal, definition={**cal['definition'], 'overrides': [
        {'on': '2026-10-04', 'label': 'Synthetic closed day'}]})
    for role in s.PERMISSIONS['publications.read_team']:
        assert {row['kind'] for row in coverage(h, pub, role)['input_changes']} >= {'people', 'operating_calendars'}
    assert h.get('staff', '/api/me')['person_id'] == h.seed['people'][0]
    # A staff reader is summary-only on the issued side, also with a role that does not read the team's rotas.
    identity(h, 'staff_programme_lead', ['staff', 'programme_lead'], h.seed['people'][0])
    for role in ('staff', 'staff_programme_lead'):
        own = coverage(h, pub, role)
        assert own['input_changes'] == []
        assert own['issued'] == {'label': s.ISSUED_ASSESSMENT_LABEL, 'basis': s.ISSUED_ASSESSMENT_BASIS,
                                 'valid': True}
        assert own['evaluation']['findings'] == []
    identity(h, 'programme_lead_only', ['programme_lead'])
    for role in ('credentialer', 'programme_lead_only'):
        assert h.client(role).get(f'/api/publications/{pub}/coverage').status_code == 403
    second_department(h)
    for role in ('separate-admin', 'separate-staff'):
        assert h.client(role).get(f'/api/publications/{pub}/coverage').status_code == 404


@BOTH
def test_other_organisation_records_are_never_read_as_current_values(h):
    _, pub = published(h)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, pub)
        snapshot = copy.deepcopy(publication.snapshot)
        snapshot['locations'] = {other['location']: {'id': other['location'], 'name': 'Issued room', 'capacity': 1}}
        snapshot['people'] = {other['people'][0]: {'id': other['people'][0], 'display_name': 'Issued person'}}
        rows = publication_input_changes(db, SimpleNamespace(snapshot=snapshot, department_id=publication.department_id),
                                         h.seed['organisation_id'])
    foreign = {row['id']: row for row in rows if row['id'] in {other['location'], other['people'][0]}}
    assert {row['id']: (row['name'], row['current_available'], row['changes']) for row in foreign.values()} == {
        other['location']: ('Issued room', False, []), other['people'][0]: ('Issued person', False, [])}


@BOTH
def test_sibling_department_records_are_never_read_as_current_values(h):
    _, pub = published(h)
    sibling = second_department(h)
    cal = h.configure('operating_calendars', {'name': 'Sibling opening', 'starts_on': '2020-01-01', 'definition': {
        'timezone': 'Etc/GMT-2', 'week': [], 'overrides': []}}, role='separate-admin')['record']
    person = h.configure('people', {'display_name': 'Synthetic sibling person'}, role='separate-admin')['record']
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, pub)
        snapshot = copy.deepcopy(publication.snapshot)
        snapshot['operating_calendars'] = {cal['id']: {**cal, 'name': 'Issued opening', 'description': 'Issued'}}
        snapshot['department'] = {'id': sibling, 'operating_calendar_id': 'issued-calendar', 'weekend_days': [0]}
        snapshot['people'] = {person['id']: {'id': person['id'], 'display_name': 'Issued sibling person'}}
        rows = publication_input_changes(db, SimpleNamespace(snapshot=snapshot, department_id=publication.department_id),
                                         h.seed['organisation_id'])
    assert {row['id']: (row['kind'], row['name'], row['current_available'], row['changes']) for row in rows
            if row['id'] in {cal['id'], sibling, person['id']}} == {
        cal['id']: ('operating_calendars', 'Issued opening', False, []),
        sibling: ('department', None, False, []),
        person['id']: ('people', 'Issued sibling person', False, [])}


@BOTH
def test_coverage_etag_changes_when_a_compared_input_changes(h):
    cal, pub = published(h)
    reader, path = h.client('coordinator'), f'/api/publications/{pub}/coverage'
    first = reader.get(path)
    assert first.status_code == 200 and first.json()['input_changes'] == []
    assert reader.get(path, headers={'If-None-Match': first.headers['ETag']}).status_code == 304
    update(h, 'operating_calendars', cal, definition={**cal['definition'], 'overrides': [
        {'on': '2026-10-04', 'label': 'Synthetic closed day'}]})
    after = reader.get(path, headers={'If-None-Match': first.headers['ETag']})
    assert after.status_code == 200 and after.headers['ETag'] != first.headers['ETag']
    assert [row['id'] for row in after.json()['input_changes']] == [cal['id']]


@BOTH
def test_input_changes_reuse_cached_projection_and_invalidate_on_input_change(h, monkeypatch):
    from apps.api.services import published_inputs

    cal, pub = published(h)
    calls, original = [], published_inputs.publication_input_changes

    def counted(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(published_inputs, 'publication_input_changes', counted)
    first = coverage(h, pub)
    assert first['input_changes'] == [] and len(calls) == 1
    assert coverage(h, pub)['input_changes'] == [] and len(calls) == 1
    update(h, 'operating_calendars', cal, definition={**cal['definition'], 'overrides': [
        {'on': '2026-10-04', 'label': 'Synthetic closed day'}]})
    updated = coverage(h, pub)
    assert [row['id'] for row in updated['input_changes']] == [cal['id']] and len(calls) == 2
    assert coverage(h, pub)['input_changes'] == updated['input_changes'] and len(calls) == 2


def test_comparison_reads_only_recorded_values_and_leaves_inputs_unchanged():
    snapshot = {
        'department': {'id': 'd', 'operating_calendar_id': 'c1', 'weekend_days': [5, 6]},
        'operating_calendars': {'c1': {'id': 'c1', 'revision': 1, 'name': 'Opening', 'definition': {'week': [1]}}},
        'people': {'p': {'id': 'p', 'display_name': 'Synthetic person'}},
        # Two issued versions differing only in bookkeeping are one version and one advisory.
        'shifts': [{'assignment_type_id': 't', 'type_snapshot': {'id': 't', 'revision': 1, 'name': 'Type',
                                                                  'definition': {'a': 1}}},
                   {'assignment_type_id': 't', 'type_snapshot': {'id': 't', 'revision': 2, 'name': 'Type',
                                                                  'definition': {'a': 1}}}],
    }
    current = {
        'department': {'d': {'id': 'd', 'name': 'Dept', 'operating_calendar_id': 'c1', 'weekend_days': [5, 6]}},
        # Bookkeeping and fields the publication did not record are never compared.
        'operating_calendars': {'c1': {'id': 'c1', 'revision': 7, 'name': 'Opening', 'definition': {'week': [1, 2]},
                                       'description': 'Added after publication'}},
        'people': {'p': {'id': 'p', 'display_name': 'Synthetic person', 'active': True, 'inactive_from': None}},
        'types': {},
    }
    kept = copy.deepcopy((snapshot, current))
    rows = input_changes(snapshot, current)
    assert (snapshot, current) == kept
    assert [(row['kind'], row['id'], row['current_available']) for row in rows] == [
        ('operating_calendars', 'c1', True), ('types', 't', False)]
    assert rows[0]['changes'] == [{'field': 'definition.week', 'published': {'available': True, 'value': [1]},
                                   'current': {'available': True, 'value': [1, 2]}}]
    assert rows[1]['changes'] == [] and rows[1]['name'] == 'Type'
    # Unrecorded facts never share the module's UNAVAILABLE marker with callers.
    inactive = input_changes(snapshot, {**current, 'people': {'p': {**current['people']['p'], 'active': False}}})
    marker, = [change['published'] for row in inactive if row['kind'] == 'people' for change in row['changes']]
    assert marker == UNAVAILABLE and marker is not UNAVAILABLE
