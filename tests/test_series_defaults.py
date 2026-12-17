"""New usual assignees are fixed without reinterpreting stored series or event timing."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.recurrence import expand, stored_series_definition
from packages.domain.time import aware
from .test_events import (definition as event_definition, event, event_type, input_of,
                          occurrences, repeat, value as event_value)
from .test_resources_calendars import update
from .test_series_overlap_api import candidate, preview, save
from .test_series_overlap_combined import bulk_payload
from .test_series_reconciliation import materialise, template


def definition(**changes):
    return {'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}], **changes}


def test_fixed_default_applies_only_when_usual_assignees_exist():
    person_id = m.uid()
    fields = s.SeriesDefinition.model_json_schema()['properties']
    assert fields['usual_assignees_fixed']['default'] is True and fields['usual_assignees_fixed']['bulk'] is True
    assert fields['close_when_all_usual_unavailable']['default'] is False and 'bulk' not in fields['close_when_all_usual_unavailable']
    assert 'close_when_all_usual_unavailable' not in s._bulk_fields(s.SeriesInput)  # retired switch: never offered in Bulk
    assert s.SeriesDefinition(**definition(default_person_ids=[person_id])).usual_assignees_fixed
    assert not s.SeriesDefinition(**definition()).usual_assignees_fixed
    assert not s.SeriesDefinition(**definition(default_person_ids=[person_id], usual_assignees_fixed=False)).usual_assignees_fixed
    with pytest.raises(ValidationError, match='Choose usual assignees'):
        s.SeriesDefinition(**definition(usual_assignees_fixed=True))


def test_legacy_definition_reader_preserves_source_and_expansion():
    raw = definition(default_person_ids=[m.uid()])
    parsed = stored_series_definition(raw)
    assert not parsed.usual_assignees_fixed and 'usual_assignees_fixed' not in raw
    assert len(expand(parsed, date(2026, 10, 4), date(2026, 10, 11))) == 1


def test_new_series_fixes_its_usual_people_and_allows_explicit_opt_out(h):
    for fixed in (True, False):
        changes = {} if fixed else {'usual_assignees_fixed': False}
        # Both cases deliberately book the same person/time; acknowledge that shared fixture clash.
        source = template(h, acknowledge_overlaps=True, definition=definition(default_person_ids=[h.seed['people'][0]],
            service_ids=[h.seed['services'][0]], **changes))
        assert source['definition']['usual_assignees_fixed'] is fixed
        row = h.detail(materialise(h, source))['shifts'][0]
        assert row['participants'][0]['fixed'] is fixed


def test_series_without_usual_assignees_still_materialises_an_open_session(h):
    source = template(h)
    row = h.detail(materialise(h, source))['shifts'][0]
    assert source['definition']['usual_assignees_fixed'] is False
    assert row['participants'] == []


@pytest.mark.parametrize('timezone', ['UTC', 'Etc/GMT-11'])
def test_omitted_series_zone_uses_department_and_preserves_saved_zone(h, timezone):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = timezone
    value = candidate(h)
    del value['definition']['timezone']
    expected = datetime(2026, 10, 5, 8, tzinfo=ZoneInfo(timezone))
    proposed = preview(h, value)
    assert aware(proposed['occurrences'][0]['start']) == expected
    source = save(h, value, token=proposed['conflict_token'])['record']
    assert source['definition']['timezone'] == timezone
    assert aware(h.detail(materialise(h, source))['shifts'][0]['start']) == expected

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Etc/GMT+10'
    updated = preview(h, value, source)
    assert aware(updated['occurrences'][0]['start']) == expected
    row = save(h, value, source, token=updated['conflict_token'])['record']
    assert row['definition']['timezone'] == timezone


def test_omitted_series_zone_uses_department_in_bulk_and_preserves_saved_zone(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Etc/GMT-11'
    value = candidate(h, 'Synthetic bulk zone clinic')
    del value['definition']['timezone']
    h.command('admin', 'bulk.apply', {'item_kind': 'catalogue.create', 'common': {'catalogue': 'recurring_series'},
        'items': [{'payload': {'value': value}}], 'reason': 'Synthetic bulk series without a zone'})
    row, = [row for row in h.get('admin', '/api/catalogues')['recurring_series'] if row['name'] == value['name']]
    assert row['definition']['timezone'] == 'Etc/GMT-11'

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Etc/GMT+10'
    value['description'] = 'Synthetic bulk change without a zone'
    h.command('admin', 'bulk.apply', bulk_payload([row], [value]))
    row, = [stored for stored in h.get('admin', '/api/catalogues')['recurring_series'] if stored['id'] == row['id']]
    assert row['description'] == value['description'] and row['definition']['timezone'] == 'Etc/GMT-11'


def test_omitted_event_repeat_zone_uses_department(h):
    recurrence = repeat()
    del recurrence['timezone']
    saved = event(h, repeat=recurrence, repeat_until='2026-10-19')
    assert saved['repeat']['timezone'] == 'Etc/GMT-2'
    assert len([row for row in occurrences(h) if row['event_id'] == saved['id']]) == 3


@pytest.mark.parametrize('bulk', [False, True])
def test_omitted_event_repeat_zone_validates_repeat_until_at_both_local_day_boundaries(h, bulk):
    def submit(payload, *, refused=False):
        # Bulk reports a refused item as 409 with the item's error; single writes return 422.
        status = (409 if bulk else 422) if refused else 200
        if bulk:
            return h.command('coordinator', 'bulk.apply', {
                'item_kind': 'catalogue.create', 'common': {'catalogue': 'events'},
                'items': [{'payload': {'value': payload}}],
                'reason': 'Synthetic bulk repeated event without a zone'}, status=status)
        return h.configure('events', payload, role='coordinator', status=status)

    typ = event_type(h)

    # Boundary A: 2026-10-04 23:30 UTC-04 is 2026-10-05 03:30Z in UTC, so exclusive
    # repeat_until 2026-10-05 is valid in the department zone even though UTC would reject it.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Etc/GMT+4'
    late_local = event_value(typ, heading='Synthetic late local repeated event',
        start='2026-10-04T23:30:00-04:00', end='2026-10-05T00:30:00-04:00',
        repeat={'anchor': '2026-10-04', 'days': [{'weekday': 6, 'start_time': '23:30', 'end_time': '00:30'}]},
        repeat_until='2026-10-05')
    # Explicit UTC still fails validation on the same instant.
    explicit_utc = {**late_local, 'repeat': {**late_local['repeat'], 'timezone': 'UTC'}}
    assert 'exclusive end date' in str(submit(explicit_utc, refused=True)).lower()
    reply = submit(late_local)
    saved = reply['items'][0]['record'] if bulk else reply['record']
    assert saved['repeat']['timezone'] == 'Etc/GMT+4'
    found = [row for row in occurrences(h) if row['event_id'] == saved['id']]
    assert len(found) == 1
    assert aware(found[0]['start']) == datetime(2026, 10, 4, 23, 30, tzinfo=ZoneInfo('Etc/GMT+4'))
    assert aware(found[0]['end']) == datetime(2026, 10, 5, 0, 30, tzinfo=ZoneInfo('Etc/GMT+4'))

    # Boundary B (opposite): 2026-10-05 00:30 UTC+04 is 2026-10-04 20:30Z in UTC, so
    # exclusive repeat_until 2026-10-05 would be accepted in UTC but is invalid locally.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Etc/GMT-4'
    early_local = event_value(typ, heading='Synthetic early local repeated event',
        start='2026-10-05T00:30:00+04:00', end='2026-10-05T01:30:00+04:00',
        repeat={'anchor': '2026-10-05', 'days': [{'weekday': 0, 'start_time': '00:30', 'end_time': '01:30'}]},
        repeat_until='2026-10-05')
    assert s.EventInput.model_validate({**early_local, 'repeat': {**early_local['repeat'], 'timezone': 'UTC'}}).repeat_until == date(2026, 10, 5)
    before_ids = {row['id'] for row in occurrences(h)}
    refused = submit(early_local, refused=True)
    assert 'exclusive end date' in str(refused).lower()
    assert {row['id'] for row in occurrences(h)} == before_ids


# The organisation timezone is organisation-wide, so changing it needs the installation admin role.
@pytest.mark.usefixtures('branding_editor')
@pytest.mark.parametrize('bulk', [False, True])
def test_omitted_event_repeat_zone_on_update_refuses_silent_shift_after_department_zone_change(h, bulk):
    me = h.get('admin', '/api/me')
    org, dept = me['organisation'], me['department']
    changed = h.command('admin', 'department.settings', {
        'department_name': dept['name'], 'department_revision': dept['revision'],
        'organisation_name': org['name'], 'timezone': 'Europe/London',
        'week_start': org['week_start'], 'reason': 'Set London timezone for DST regression'},
        dept['id'], org['revision'])
    recurrence = {'anchor': '2027-03-21', 'days': [{'weekday': 6, 'start_time': '09:00', 'end_time': '10:00'}]}
    row = event(h, start='2027-03-21T09:00:00+00:00', end='2027-03-21T10:00:00+00:00',
        repeat=recurrence, repeat_until='2027-04-05')
    assert row['repeat']['timezone'] == 'Europe/London'
    before = [item for item in occurrences(h, start='2027-03-20', end='2027-04-06') if item['event_id'] == row['id']]
    expected_starts = [
        datetime(2027, 3, 21, 9, 0, tzinfo=ZoneInfo('UTC')),
        datetime(2027, 3, 28, 8, 0, tzinfo=ZoneInfo('UTC')),
        datetime(2027, 4, 4, 8, 0, tzinfo=ZoneInfo('UTC')),
    ]
    assert [aware(item['start']) for item in before] == expected_starts

    h.command('admin', 'department.settings', {
        'department_name': changed['department']['name'], 'department_revision': changed['department']['revision'],
        'organisation_name': changed['organisation']['name'], 'timezone': 'UTC',
        'week_start': changed['organisation']['week_start'], 'reason': 'Change department timezone to UTC'},
        changed['department']['id'], changed['organisation']['revision'])

    master = event_definition(h, row)
    omitted = {k: v for k, v in master['repeat'].items() if k != 'timezone'}
    edited = input_of(master, heading='Synthetic renamed meeting', repeat=omitted)
    if bulk:
        rejected = h.command('coordinator', 'bulk.apply', {
            'item_kind': 'catalogue.update', 'common': {'catalogue': 'events'},
            'items': [{'target_id': row['id'], 'expected_revision': master['revision'],
                       'payload': {'value': edited}}],
            'reason': 'Synthetic bulk edit omitting timezone after department change'}, status=409)
    else:
        rejected = h.configure('events', edited, row['id'], master['revision'], role='coordinator', status=422)
    assert rejected['error']['code'] == 'EVENT_TIMEZONE'

    stored = event_definition(h, row)
    assert stored['heading'] == master['heading']
    assert stored['repeat']['timezone'] == 'Europe/London'
    after = [item for item in occurrences(h, start='2027-03-20', end='2027-04-06') if item['event_id'] == row['id']]
    assert [(item['id'], item['revision'], item['data']['timezone'], aware(item['start']), aware(item['end']))
            for item in after] == [
        (item['id'], item['revision'], 'Europe/London', aware(item['start']), aware(item['end']))
        for item in before]

    # Cancellation with omitted repeat timezone still retains recorded London timing.
    cancel_value = input_of(stored, cancelled=True, repeat=omitted)
    h.configure('events', cancel_value, row['id'], stored['revision'], role='coordinator')
    cancelled = [item for item in occurrences(h, start='2027-03-20', end='2027-04-06') if item['event_id'] == row['id']]
    assert all(item['cancelled'] and item['data']['timezone'] == 'Europe/London' for item in cancelled)
    assert [aware(item['start']) for item in cancelled] == expected_starts


@pytest.mark.parametrize('fixed', [None, False, True])
def test_stored_series_previews_and_materialises_without_changing_its_fixed_choice(h, fixed):
    source = template(h, definition=definition(default_person_ids=[h.seed['people'][0]], service_ids=[h.seed['services'][0]]))
    raw = {key: value for key, value in source['definition'].items() if key != 'usual_assignees_fixed'}
    if fixed is not None:
        raw['usual_assignees_fixed'] = fixed
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.RecurringSeries, source['id']).definition = raw
    assert len(h.get('coordinator', f"/api/series/{source['id']}/preview")['occurrences']) == 4
    row = h.detail(materialise(h, source))['shifts'][0]
    assert row['participants'][0]['fixed'] is bool(fixed)
    assert row['series_snapshot']['definition'] == raw
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RecurringSeries, source['id']).definition == raw


@pytest.mark.parametrize('fixed', [None, False, True])
def test_occurrence_cancellation_preserves_stored_fixed_choice_and_undo(h, fixed):
    source = template(h, definition=definition(default_person_ids=[h.seed['people'][0]],
        service_ids=[h.seed['services'][0]]))
    raw = {key: value for key, value in source['definition'].items() if key != 'usual_assignees_fixed'}
    if fixed is not None:
        raw['usual_assignees_fixed'] = fixed
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.RecurringSeries, source['id']).definition = raw

    cancelled = h.command('admin', 'series.occurrence.cancel', {
        'occurrence_on': '2026-10-05', 'reason': 'Cancel one occurrence without changing usual assignees'},
        source['id'], source['revision'])
    preserved = {**raw, 'usual_assignees_fixed': bool(fixed)}
    assert cancelled['record']['definition'] == {**preserved, 'excluded_dates': ['2026-10-05']}
    workspace = h.workspace(start='2026-10-01', end='2026-11-01')
    remaining = h.detail(materialise(h, cancelled['record'], workspace))['shifts']
    assert {row['occurrence_on'] for row in remaining} == {'2026-10-12', '2026-10-19', '2026-10-26'}
    assert all(row['participants'][0]['fixed'] is bool(fixed) for row in remaining)

    undo = cancelled['undo_command']
    restored = h.command('admin', undo['kind'], undo['payload'], undo['target_id'], undo['expected_revision'])
    assert restored['record']['definition'] == preserved
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RecurringSeries, source['id']).definition == preserved


@pytest.mark.parametrize('fixed', [None, False, True])
def test_peer_preview_keeps_stored_fixed_choice(h, monkeypatch, fixed):
    from apps.api.services import planning
    from .test_series_overlap_api import candidate, preview

    source = template(h, definition=definition(default_person_ids=[h.seed['people'][0]],
        service_ids=[h.seed['services'][0]]))
    raw = {key: value for key, value in source['definition'].items() if key != 'usual_assignees_fixed'}
    if fixed is not None:
        raw['usual_assignees_fixed'] = fixed
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.RecurringSeries, source['id']).definition = raw
    observed, expand = [], planning.series_occurrences

    def expanded(snapshot, series, parsed, *args, **options):
        if series.id == source['id']:
            observed.append(parsed.usual_assignees_fixed)
        return expand(snapshot, series, parsed, *args, **options)

    monkeypatch.setattr(planning, 'series_occurrences', expanded)
    checked = preview(h, candidate(h, service=1))
    assert {row['other_series_id'] for row in checked['conflicts']} == {source['id']}
    assert observed and all(value is bool(fixed) for value in observed)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RecurringSeries, source['id']).definition == raw


@pytest.mark.parametrize('method', ['single', 'catalogue.bulk_update', 'bulk.apply'])
@pytest.mark.parametrize('fixed', [False, True])
def test_existing_series_updates_keep_omitted_fixed_choice(h, fixed, method):
    source = template(h, definition=definition(default_person_ids=[h.seed['people'][0]],
        service_ids=[h.seed['services'][0]], usual_assignees_fixed=fixed))
    raw = {key: value for key, value in source['definition'].items() if key != 'usual_assignees_fixed'}
    if not fixed:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.RecurringSeries, source['id']).definition = raw
    if method == 'bulk.apply':
        from .test_bulk import REASON, preview
        from .test_bulk_series_counting import apply

        body = {'item_kind': 'catalogue.update', 'common': {'catalogue': 'recurring_series',
            'value': {'definition': raw}}, 'items': [{'target_id': source['id'],
                'expected_revision': source['revision']}],
            'changes': [{'field': 'description', 'value': 'Synthetic bulk note'}], 'reason': REASON}
        checked = preview(h, 'admin', body)
        assert checked['counts']['ready'] == 1, checked
        with transaction(h.app.state.engine) as db:
            assert db.get(m.RecurringSeries, source['id']).definition == (source['definition'] if fixed else raw)
        result = apply(h, 'admin', body, checked)
        saved = result['items'][0]['results'][0]['record']
        assert saved['description'] == 'Synthetic bulk note'
        h.command('admin', 'bulk.apply', result['undo']['payload'])
        with transaction(h.app.state.engine) as db:
            assert db.get(m.RecurringSeries, source['id']).definition['usual_assignees_fixed'] is fixed
    elif method == 'catalogue.bulk_update':
        reply = h.command('admin', 'catalogue.bulk_update', {'catalogue': 'recurring_series',
            'items': [{'id': source['id'], 'revision': source['revision']}],
            'set': {'definition': raw}, 'reason': 'Synthetic recurrence timing edit'})
        saved = reply['records'][0]
    else:
        saved = update(h, 'recurring_series', source, definition=raw)
    assert saved['definition']['usual_assignees_fixed'] is fixed


@pytest.mark.parametrize('bulk', [False, True])
def test_enabling_fixed_usual_assignees_on_a_legacy_series_is_undoable(h, bulk):
    source = template(h, definition=definition(default_person_ids=[h.seed['people'][0]]))
    raw = {key: value for key, value in source['definition'].items() if key != 'usual_assignees_fixed'}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.RecurringSeries, source['id']).definition = raw
    if bulk:
        changed = h.command('admin', 'catalogue.bulk_update', {'catalogue': 'recurring_series',
            'items': [{'id': source['id'], 'revision': source['revision']}],
            'set': {'definition': {**raw, 'usual_assignees_fixed': True}}, 'reason': 'Fix synthetic usual assignees'})
        h.command('admin', **changed['undo'])
    else:
        value = {key: value for key, value in source.items() if key in s.SeriesInput.model_fields}
        changed = h.configure('recurring_series', value, source['id'], source['revision'])
        assert changed['previous_value']['definition']['usual_assignees_fixed'] is False
        h.configure('recurring_series', changed['previous_value'], source['id'], changed['record']['revision'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RecurringSeries, source['id']).definition['usual_assignees_fixed'] is False


def test_recurring_events_without_usual_assignees_remain_valid(h):
    row = event(h, repeat=repeat(), repeat_until='2026-10-19')
    found = [item for item in occurrences(h) if item['event_id'] == row['id']]
    assert len(found) == 3
    assert row['repeat']['default_person_ids'] == []
    assert row['repeat']['usual_assignees_fixed'] is False
