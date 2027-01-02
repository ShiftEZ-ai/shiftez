"""One settings history: who may read which section, nothing from elsewhere, no secret, and no value it was not told."""
from datetime import UTC, date, datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import github_integrations, settings_history
from packages.contracts import schemas as s
from packages.domain import time as domain_time
from . import once_a_minute
from .conftest import grant_branding_editor
from .governance_support import identity
from .test_organisation_isolation import OTHER
from .test_organisation_isolation import tenants  # noqa: F401 (two organisations and a sibling department)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

PATH = '/api/settings/history'
REASON = 'Synthetic settings change'
INSTALLATION = {s.INSTALLATION_ADMIN_ROLE, *s.SYSTEM_ROLES}
# Written out, not computed: a section that opens to another role has to change this table too.
READERS = {
    **dict.fromkeys(('auto_schedule', 'scheduling_groups', 'swaps', 'changes', 'names', 'times_of_day', 'notifications',
                     'reminders', 'organisation', 'department', 'display', 'sign_in_sessions', 'ai'), {'admin'}),
    'branding': INSTALLATION, 'sign_in': INSTALLATION, 'ai_provider': {'operator'}, 'integrations': {'operator'},
}


def me(h, role='admin'):
    value = h.get(role, '/api/me')
    return value['department'], value['organisation']


def save(h, role='admin', *, reason=REASON, **changes):
    """One save of the department's settings, as the settings pages send it."""
    department, organisation = me(h, role)
    return h.command(role, 'department.settings', {
        'department_name': department['name'], 'department_revision': department['revision'],
        'organisation_name': organisation['name'], 'timezone': organisation['timezone'],
        'week_start': organisation['week_start'], 'reason': reason, **changes}, department['id'], organisation['revision'])


def display(h, role='admin', *, reason=REASON, **changes):
    department, _ = me(h, role)
    return h.command(role, 'department.display', {**changes, 'reason': reason}, department['id'], department['revision'])


def entries(h, role='admin', section=None, **params):
    query = '&'.join(f'{key}={value}' for key, value in {'section': section, **params}.items() if value is not None)
    return h.get(role, f'{PATH}?{query}')['entries']


def said(entry):
    return {change['field']: (change.get('was', 'default'), change.get('now', 'default')) if change['known'] else 'changed'
            for change in entry['changes']}


def redo(h, role, undo, reason='Synthetic restore'):
    return h.command(role, undo['kind'], {**undo['payload'], 'reason': reason}, undo['target_id'], undo['expected_revision'])


def test_only_who_may_save_a_section_reads_its_history(h):
    assert set(READERS) == set(settings_history.SECTIONS)
    for role in s.ROLE_NAMES:
        if role not in h.seed['identities'] and role != s.INSTALLATION_ADMIN_ROLE:  # h.client signs that one in itself
            identity(h, role, [role])
        allowed = {section for section, roles in READERS.items() if role in roles}
        for section in READERS:
            answer = h.client(role).get(PATH, params={'section': section})
            assert answer.status_code == (200 if section in allowed else 403), (role, section)
        everything = h.client(role).get(PATH)
        assert everything.status_code == (200 if allowed else 403), role
        if allowed:
            assert set(everything.json()['sections']) == allowed, role
            assert everything.headers['cache-control'] == 'no-store'
    assert h.client('admin').get(PATH, params={'section': 'email_settings'}).status_code == 403


def test_each_section_follows_the_roles_its_own_save_asks_for(monkeypatch):
    """Not a second list of roles: a change to who may save a section changes who reads its history."""
    monkeypatch.setitem(s.PERMISSIONS, 'planning.configure', ('approver',))
    monkeypatch.setitem(s.PERMISSIONS, 'access.installation_admin', ('auditor',))
    assert list(settings_history.writers('scheduling_groups')) == ['approver']
    assert list(settings_history.writers('sign_in')) == ['auditor']


def test_every_saved_department_setting_has_a_place_in_the_history():
    """A new setting is either listed with its section or deliberately left out here."""
    listed = {key for fields in settings_history.DEPARTMENT_FIELDS.values() for key in fields} | set(settings_history.ORGANISATION_FIELDS)
    groups = {'generation_defaults', 'generation_controls', 'wish_settings', 'autoschedule_animation', 'bulk_settings'}  # each listed by its own fields
    protocol = {'reason', 'department_revision', 'inherit_generation_mode'}
    assert set(s.DepartmentSettingsInput.model_fields) - listed == groups | protocol
    assert set(s.DisplaySettingsInput.model_fields) - listed == {'whereabouts', 'reason'}
    assert set(s.WhereaboutsSettings.model_fields) <= set(settings_history.DEPARTMENT_FIELDS['display'])
    assert set(s.SessionSettingsInput.model_fields) - listed == {'reason'}


def test_a_save_says_who_when_what_from_and_to_and_why(h):
    save(h, swap_open_offer_cap=20)
    save(h, swap_open_offer_cap=12, announcement_reminder_interval_hours=48, reason='Synthetic fewer open offers')
    swaps, reminders = entries(h, section='swaps'), entries(h, section='reminders')
    assert said(swaps[0]) == {'swap_open_offer_cap': (20, 12)}
    assert said(reminders[0]) == {'announcement_reminder_interval_hours': (24, 48)}
    assert swaps[0]['id'] == reminders[0]['id'] and swaps[0]['reason'] == 'Synthetic fewer open offers'
    with transaction(h.app.state.engine) as db:
        assert swaps[0]['actor'] == db.get(m.Identity, h.seed['identities']['admin']).display_name
    both = entries(h)[0]
    assert {change['section'] for change in both['changes']} == {'swaps', 'reminders'} and both['at'] == swaps[0]['at']
    # Saved on a page this one is not about: not listed there.
    assert all(not entry['changes'] for entry in entries(h, section='changes'))


def test_the_first_kept_save_does_not_guess_what_it_changed(h):
    save(h, swap_open_offer_cap=20)
    first = entries(h, section='swaps')
    assert [(entry['changes'], entry['first']) for entry in first] == [([], True)]


def test_a_new_departments_first_change_is_told_from_its_creation(tenants):
    h, *_, sibling = tenants
    with transaction(tenants[1], write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['operator'], department_id=sibling['id'], role='operator', starts_on=date(2020, 1, 1)))
    with transaction(tenants[1]) as db:
        created = db.scalar(select(m.DefinitionHistory).where(m.DefinitionHistory.department_id == sibling['id'],
                                                              m.DefinitionHistory.kind == 'department_settings'))
        assert created.object_id == sibling['id']


def test_names_display_and_times_of_day_each_have_their_own_and_restore_as_today(h):
    display(h, names_default='short')
    display(h, whereabouts={'area_share': 40, 'max_areas': 2})
    display(h, names_default='full')
    names = entries(h, section='names')
    # The first save kept the values before it as a version of its own.
    assert [said(entry) for entry in names] == [{'names_default': ('short', 'full')}, {'names_default': ('default', 'short')}]
    assert said(entries(h, section='display')[0]) == {'area_share': (25, 40)}
    latest, older = names[0]['undo'], names[1]['undo']
    assert latest['latest'] and not older['latest']
    # Undo the latest: back to the save before it, the display change included.
    redo(h, 'admin', latest)
    department, _ = me(h)
    assert department['display_settings']['names_default'] == 'short' and department['display_settings']['whereabouts']['area_share'] == 40
    # An older save comes back as it was.
    redo(h, 'admin', next(entry['undo'] for entry in entries(h, section='names') if said(entry) == {'names_default': ('default', 'short')}))
    assert me(h)[0]['display_settings']['whereabouts']['area_share'] == 25


def test_score_priorities_keep_their_restore_and_other_auto_schedule_changes_have_none(h):
    save(h, generation_defaults={'search_minutes': 5})
    weights = s.GenerationOptions().model_dump(mode='json')['scoring']['weights']
    save(h, generation_defaults={'scoring': {'weights': {**weights, 'fairness': weights['fairness'] + 5}}})
    save(h, generation_defaults={'search_minutes': 7})
    listed = entries(h, section='auto_schedule')
    assert said(listed[0]) == {'search_minutes': (5, 7)} and 'undo' not in listed[0]
    assert said(listed[1]) == {'scoring.weights.fairness': (weights['fairness'], weights['fairness'] + 5)}
    redo(h, 'admin', listed[1]['undo'])
    assert me(h)[0]['generation_defaults']['scoring']['weights']['fairness'] == weights['fairness']
    assert me(h)[0]['generation_defaults']['search_minutes'] == 7


def test_defaults_that_were_only_written_down_are_no_change(h):
    save(h, swap_open_offer_cap=20)
    save(h, generation_defaults={'search_minutes': 9})  # stores every other option at its default
    assert set(said(entries(h, section='auto_schedule')[0])) == {'search_minutes'}


def test_department_history_skips_equal_fields_and_keeps_new_leaves_last(monkeypatch):
    defaults = settings_history._defaults()
    older = {
        'generation_defaults': {'scoring': {'weights': {'fairness': 12}}},
        'wish_settings': {'types': {'retired': {'allowed': None}, 'prefer_off': {'approver_roles': ['admin']}}},
    }
    newer = {
        'generation_defaults': {'scoring': {'weights': {'fairness': 12}}, 'target_score': 50},
        'wish_settings': {'types': {'prefer_off': {'allowed': True, 'approver_roles': []}}},
    }
    originals = json.dumps([older, newer, defaults])
    leaves = settings_history._leaves
    flattened = set()

    def record(key, value):
        flattened.add(key)
        return leaves(key, value)

    monkeypatch.setattr(settings_history, '_leaves', record)
    changes = settings_history._department_changes(older, newer, {'auto_schedule'}, defaults)
    assert changes == [
        {'section': 'auto_schedule', 'field': 'wishes.retired.allowed', 'known': True, 'was': None},
        {'section': 'auto_schedule', 'field': 'wishes.prefer_off.approver_roles', 'known': True, 'was': ['admin'], 'now': []},
        {'section': 'auto_schedule', 'field': 'target_score', 'known': True, 'now': 50},
    ]
    assert 'scoring' not in flattened  # Equal saved values, even though they differ from the default.
    assert 'animation' not in flattened  # Absent on both sides, so its defaults are irrelevant too.
    assert json.dumps([older, newer, defaults]) == originals


def test_notifications_and_scheduling_groups_compare_their_own_versions(h):
    department = h.seed['department_id']
    policy = {'department_id': department, 'push_enabled': True, 'lock_screen_detail': 'event', 'reason': REASON}
    revision = h.get('staff', '/api/me/notification-preferences')['policy_revision']
    revision = h.command('admin', 'notification.policy.update', policy, revision=revision)['revision']
    h.command('admin', 'notification.policy.update', {**policy, 'lock_screen_detail': 'generic'}, revision=revision)
    listed = entries(h, section='notifications')
    assert said(listed[0]) == {'lock_screen_detail': ('event', 'generic')}
    assert said(listed[1])['push_enabled'] == (False, True)
    redo(h, 'admin', listed[0]['undo'])
    assert said(entries(h, section='notifications')[0]) == {'lock_screen_detail': ('generic', 'event')}

    people = [h.seed['identities']['coordinator']]
    first = h.command('admin', 'planning.settings', {'definition': {'coordinator_identity_ids': people}, 'reason': REASON})
    h.command('admin', 'planning.settings', {'definition': {'coordinator_identity_ids': people, 'archive_after_days': 30}, 'reason': REASON},
              revision=first['settings']['revision'])
    listed = entries(h, section='scheduling_groups')
    assert said(listed[0]) == {'archive_after_days': (None, 30)}
    was, now = said(listed[1])['coordinator_identity_ids']
    assert was == [] and len(now) == 1 and people[0] not in now  # named, not an id
    redo(h, 'admin', listed[0]['undo'])


def test_sign_in_sessions_are_told_apart_from_other_settings(h):
    department, _ = me(h)
    limits = {'idle_minutes': 60, 'max_hours': 24, 'reason': REASON}
    saved = h.command('admin', 'department.sessions', limits, department['id'], department['revision'])
    h.command('admin', 'department.sessions', {**limits, 'idle_minutes': 90}, department['id'], saved['department']['revision'])
    listed = entries(h, section='sign_in_sessions')
    assert said(listed[0]) == {'idle_minutes': (60, 90)} and 'undo' not in listed[0]
    assert listed[1]['first'] and entries(h, section='swaps') == []


def test_a_calendar_is_said_by_name_and_only_this_departments(h):
    save(h, swap_open_offer_cap=20)
    with transaction(h.app.state.engine, write=True) as db:
        calendar = m.OperatingCalendar(department_id=h.seed['department_id'], name='Synthetic opening hours', starts_on=date(2020, 1, 1), definition={})
        db.add(calendar)
        db.flush()
        ident = calendar.id
    save(h, operating_calendar_id=ident)
    assert said(entries(h, section='department')[0]) == {'operating_calendar_id': ('Demo departmental working days', 'Synthetic opening hours')}


def test_organisation_settings_are_read_by_who_may_change_them(h):
    grant_branding_editor(h)
    save(h, week_start=1)
    save(h, week_start=3)
    assert said(entries(h, section='organisation')[0]) == {'week_start': (1, 3)}
    with transaction(h.app.state.engine, write=True) as db:
        db.query(m.RoleBinding).filter_by(identity_id=h.seed['identities']['admin'], role=s.INSTALLATION_ADMIN_ROLE).update({'revoked': True})
    assert not any(change['field'] in {'week_start', 'organisation'} for entry in entries(h) for change in entry['changes'])


def test_an_organisation_change_after_one_that_was_not_kept_says_changed_only(h):
    grant_branding_editor(h)
    save(h, week_start=1)
    with transaction(h.app.state.engine, write=True) as db:  # a revision no history row was kept for
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        organisation.week_start, organisation.revision = 5, organisation.revision + 1
    save(h, week_start=3)
    assert said(entries(h, section='organisation')[0]) == {'organisation': 'changed'}


@pytest.mark.usefixtures('branding_editor')
def test_branding_tells_names_and_says_an_image_changed(h):
    from .test_branding_configuration import upload
    names = {'app_name': 'Synthetic rota', 'institution_name': s.BRANDING_DEFAULTS['institution_name'], 'reason': REASON}
    first = h.command('admin', 'branding.update', names, revision=1)
    h.command('admin', 'branding.update', {**names, 'emblem_image_id': upload(h)['image_id']}, revision=first['branding']['revision'])
    listed = entries(h, section='branding')
    assert [said(entry) for entry in listed] == [{'emblem': 'changed'}, {'app_name': (s.BRANDING_DEFAULTS['app_name'], 'Synthetic rota')}]
    assert listed[0]['undo']['kind'] == 'branding.undo' and 'undo' not in listed[1]
    redo(h, 'admin', listed[0]['undo'])


def test_sign_in_names_what_changed_and_never_a_value_or_the_secret(h):
    from .test_github_integrations import KEY
    from .api_command_cases import DATA_KEY_ATTR
    object.__setattr__(h.settings, DATA_KEY_ATTR, KEY)
    client = h.client(s.INSTALLATION_ADMIN_ROLE)
    body = {'expected_revision': 0, 'confirmed': True, 'reason': REASON, 'remember_me_days': 45, 'client_secret': 'synthetic-secret-value',
            'client_id': 'synthetic-client'}
    answer = client.put('/api/admin/auth-config', json=body)
    assert answer.status_code == 200, answer.text
    page = client.get(PATH, params={'section': 'sign_in'})
    assert said(page.json()['entries'][0]) == {'remember_me_days': 'changed', 'client_id': 'changed', 'client_secret': 'changed'}
    for value in ('synthetic-secret-value', 'synthetic-client', '45'):
        assert value not in json.dumps(page.json()['entries'][0]['changes'])


def test_sign_in_goes_back_from_its_latest_save_only(h):
    client, address = h.client(s.INSTALLATION_ADMIN_ROLE), '/api/admin/auth-config'
    for revision, days in enumerate((45, 60)):
        assert client.put(address, json={'expected_revision': revision, 'confirmed': True, 'reason': REASON, 'remember_me_days': days}).status_code == 200
    listed = client.get(PATH, params={'section': 'sign_in'}).json()['entries']
    assert [entry.get('undo') for entry in listed] == [
        {'kind': 'auth.config.undo', 'target_id': None, 'expected_revision': 2, 'payload': {}, 'latest': True}, None]
    # The page's own Undo, as the history sends it; one that is out of date is refused.
    back = {'expected_revision': listed[0]['undo']['expected_revision'], 'confirmed': True, 'reason': 'Synthetic undo'}
    assert client.post(address + '/undo', json=back).json()['remember_me_days'] == 45
    assert client.post(address + '/undo', json=back).status_code == 409


def test_a_deleted_provider_comes_back_from_its_last_delete_only(h):
    from .test_score_check_ai import profile
    from .api_command_cases import scoring
    scoring(h)
    row, reason = profile(h, enabled=True), {'reason': REASON}
    revision = row['revision']

    def undos():
        return [entry.get('undo') for entry in entries(h, 'operator', 'ai_provider') if 'provider_deleted' in said(entry)]
    for deletes in (1, 2):
        h.command('operator', 'ai_provider.delete', reason, row['id'], revision)
        latest, *older = undos()
        assert latest == {'kind': 'ai_provider.restore', 'target_id': row['id'], 'expected_revision': revision + 1, 'payload': {}, 'latest': True}
        assert older == [None] * (deletes - 1)
        restored = redo(h, 'operator', latest)['profile']
        revision = restored['revision']
        assert not restored['enabled'] and undos() == [None] * deletes


def test_ai_provider_and_github_say_changed_and_never_a_key(h, monkeypatch):
    from .test_github_integrations import KEY, REPO, TOKEN
    from .test_score_check_ai import profile
    from .api_command_cases import DATA_KEY_ATTR, scoring
    scoring(h)
    row = profile(h, enabled=True)
    row = h.command('operator', 'ai_provider.save', {'name': 'Synthetic renamed provider', 'kind': 'openai_chat', 'model': 'synthetic-model',
                                                     'base_url': 'https://example.com/v1', 'enabled': True}, row['id'], row['revision'])['profile']
    h.command('operator', 'ai_provider.enabled', {'enabled': True, 'reason': REASON}, revision=me(h)[0]['revision'])
    h.command('operator', 'ai_provider.key', {'profile_id': row['id'], 'api_key': 'fictional-replacement-key'}, revision=row['revision'])
    listed = entries(h, 'operator', 'ai_provider')
    fields = [(change['field'], change['known'], change.get('about')) for entry in listed for change in entry['changes']]
    assert fields[0] == ('api_key', False, row['name']) and ('ai_enabled', False, None) in fields and ('provider', False, row['name']) in fields
    object.__setattr__(h.settings, DATA_KEY_ATTR, KEY)
    monkeypatch.setattr(github_integrations, 'check_repository', lambda repo, token, *, deadline: (True, None))
    saved = h.command('operator', 'integration.github.connect', {'repo': REPO, 'token': TOKEN})
    h.command('operator', 'integration.github.disconnect', {'revision': saved['revision']})
    assert [said(entry) for entry in entries(h, 'operator', 'integrations')] == [{'github_disconnected': 'changed'}, {'github_connected': 'changed'}]
    everything = json.dumps(h.get('operator', PATH))
    assert not any(secret in everything for secret in ('fictional-replacement-key', TOKEN, TOKEN[-4:], REPO))
    # Turning AI reading on or off also leaves no trace in what an administrator reads.
    assert 'ai_enabled' not in json.dumps(h.get('admin', PATH))


def test_unlisted_department_values_never_leave(h):
    save(h, swap_open_offer_cap=20)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = {'smtp_password': 'synthetic-unlisted-value'}
    save(h, swap_open_offer_cap=21)
    assert 'synthetic-unlisted-value' not in json.dumps(h.get('admin', PATH)) and said(entries(h)[0]) == {'swap_open_offer_cap': (20, 21)}


def test_shared_settings_show_the_whole_organisation_and_nothing_else_leaves_its_department(tenants):
    """Two departments of one organisation and one of another, each saving its own and the shared settings.

    With two organisations the shared ones take the operator role, so each of them holds it here."""
    h, owner, other, sibling = tenants
    with transaction(owner, write=True) as db:
        first = db.scalar(select(m.Identity).where(m.Identity.id == h.seed['identities']['admin']))
        for name, department in (('near-admin', sibling['id']),):
            row = m.Identity(issuer='local-development', subject=name, display_name='Fictional ' + name, password_hash=first.password_hash)
            db.add(row)
            db.flush()
            h.seed['identities'][name] = row.id
            for role in ('admin', s.INSTALLATION_ADMIN_ROLE, 'operator'):
                db.add(m.RoleBinding(identity_id=row.id, department_id=department, role=role, starts_on=date(2020, 1, 1)))
        for name, department in (('admin', h.seed['department_id']), (OTHER + 'admin', other['department_id'])):
            for role in (s.INSTALLATION_ADMIN_ROLE, 'operator'):
                db.add(m.RoleBinding(identity_id=h.seed['identities'][name], department_id=department, role=role, starts_on=date(2020, 1, 1)))
    marks = {'admin': 'Synthetic home reason', 'near-admin': 'Synthetic sibling reason', OTHER + 'admin': 'Synthetic far reason'}
    for index, (role, reason) in enumerate(marks.items()):
        save(h, role, swap_open_offer_cap=20 + index, reason=reason)
        save(h, role, swap_open_offer_cap=30 + index, week_start=(me(h, role)[1]['week_start'] + 1) % 7, reason=reason)
        display(h, role, names_default='short', reason=reason)
        # Shared: the name, the logos and the sign-in, whoever saves them.
        branding = h.get(role, '/api/admin/branding')['branding']
        h.command(role, 'branding.update', {'app_name': f'Synthetic name {index}', 'institution_name': 'Synthetic institution', 'reason': reason}, revision=branding['revision'])
        config = h.get(role, '/api/admin/auth-config')
        answer = h.client(role).put('/api/admin/auth-config', json={'expected_revision': config['revision'], 'confirmed': True,
                                                                   'remember_me_days': 40 + index, 'reason': reason})
        assert answer.status_code == 200, answer.text
    homes = {'admin': h.seed['department_id'], 'near-admin': sibling['id'], OTHER + 'admin': other['department_id']}
    with transaction(owner) as db:
        names = {role: db.get(m.Department, ident).name for role, ident in homes.items()}
    organisation = {'admin': {'admin', 'near-admin'}, 'near-admin': {'admin', 'near-admin'}, OTHER + 'admin': {OTHER + 'admin'}}
    shared = {'organisation_name', 'timezone', 'week_start', 'share_people_between_departments', 'organisation'}
    for role, reason in marks.items():
        found = h.get(role, PATH + '?limit=100')['entries']
        assert {change['section'] for entry in found for change in entry['changes']} >= {'swaps', 'names', 'organisation', 'branding', 'sign_in'}
        both = {marks[near]: near for near in organisation[role]}
        for section, picked in (('branding', None), ('sign_in', None), ('organisation', shared)):
            listed = [entry for entry in found if any(change['section'] == section and (picked is None or change['field'] in picked)
                                                      for change in entry['changes'])]
            # Every save of the organisation, the one from another department named; never the other organisation's.
            assert {entry['reason'] for entry in listed} == set(both), (role, section)
            for entry in listed:
                near = both[entry['reason']]
                assert entry.get('department') == (None if near == role else names[near]), (role, section)
        own = [entry for entry in found if any(change['section'] in {'swaps', 'names'} for change in entry['changes'])]
        assert {entry['reason'] for entry in own} == {reason} and not any('department' in entry for entry in own), role
        # Another department's own save, or anything of another organisation, is no place in any part of this history.
        for stranger in marks.keys() - {role}:
            theirs = [entry for entry in h.get(stranger, PATH + '?limit=100')['entries'] if entry['reason'] == marks[stranger]]
            for entry in theirs:
                shares = stranger in organisation[role] and any(change['section'] in {'branding', 'sign_in'} or change['field'] in shared
                                                                for change in entry['changes'])
                answers = [h.client(role).get(PATH, params={'cursor': on_from({n: entry['id']})}) for n in range(len(settings_history.SOURCES))]
                assert {answer.status_code for answer in answers} <= {200, 422}
                shown = [row['id'] for answer in answers if answer.status_code == 200 for row in answer.json()['entries']]
                assert (entry['id'] in shown) if shares else not shown, (role, stranger)
    # The last save of the name was the far organisation's: nobody else is offered to undo it from their history.
    assert all('undo' not in entry for entry in entries(h, 'admin', 'branding') + entries(h, 'near-admin', 'branding'))


def test_a_shared_name_saved_in_a_sibling_department_can_be_undone_from_here(tenants):
    h, owner, _, sibling = tenants
    with transaction(owner, write=True) as db:
        first = db.get(m.Identity, h.seed['identities']['admin'])
        row = m.Identity(issuer='local-development', subject='near-admin', display_name='Fictional near-admin', password_hash=first.password_hash)
        db.add(row)
        db.flush()
        h.seed['identities']['near-admin'] = row.id
        for identity_id, department in ((row.id, sibling['id']), (first.id, h.seed['department_id'])):
            for role in ('admin', s.INSTALLATION_ADMIN_ROLE, 'operator'):
                if (identity_id, role) != (first.id, 'admin'):
                    db.add(m.RoleBinding(identity_id=identity_id, department_id=department, role=role, starts_on=date(2020, 1, 1)))
    branding = h.get('near-admin', '/api/admin/branding')['branding']
    h.command('near-admin', 'branding.update', {'app_name': 'Synthetic sibling name', 'institution_name': 'Synthetic institution', 'reason': REASON},
              revision=branding['revision'])
    latest = entries(h, 'admin', 'branding')[0]
    assert said(latest)['app_name'][1] == 'Synthetic sibling name' and latest['department']
    redo(h, 'admin', latest['undo'])
    assert h.get('admin', '/api/admin/branding')['branding']['app_name'] == s.BRANDING_DEFAULTS['app_name']


def test_shared_history_goes_with_the_right_to_change_it(tenants):
    """An installation administrator of one of two organisations cannot change the shared settings, nor read their history."""
    h, owner, other, _ = tenants
    revision = h.get('operator', '/api/admin/branding')['branding']['revision']
    h.command('operator', 'branding.update', {'app_name': 'Synthetic shared name', 'institution_name': 'Synthetic institution',
                                              'reason': REASON}, revision=revision)
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    sections = {change['section'] for entry in h.get('admin', PATH + '?limit=100')['entries'] for change in entry['changes']}
    assert not sections & {'branding', 'sign_in'}
    assert 'branding' in {change['section'] for entry in h.get('operator', PATH + '?limit=100')['entries'] for change in entry['changes']}


def test_pages_follow_one_another_without_a_gap_or_a_repeat(h, monkeypatch):
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    monkeypatch.setattr(settings_history, 'SCAN', 5)
    for cap in range(1, 9):
        save(h, swap_open_offer_cap=cap)
        display(h, names_default='short' if cap % 2 else 'full')
    whole, cursor, pages = [], None, 0
    while True:
        page = h.get('admin', f'{PATH}?section=swaps&limit=2' + (f'&cursor={cursor}' if cursor else ''))
        whole += page['entries']
        cursor, pages = page['next_cursor'], pages + 1
        if not cursor:
            break
    assert [said(entry) for entry in whole[:-1]] == [{'swap_open_offer_cap': (cap - 1, cap)} for cap in range(8, 1, -1)]
    assert whole[-1]['first'] and len({entry['id'] for entry in whole}) == len(whole) and pages > 3


def test_a_long_history_takes_the_same_few_queries(h):
    def count():
        seen = []
        listen = lambda *args: seen.append(args[2])
        once_a_minute.listen(h.app.state.engine, listen)
        try:
            h.get('admin', PATH + '?limit=100')
        finally:
            once_a_minute.remove(h.app.state.engine, listen)
        return len(seen)
    for cap in range(1, 4):
        save(h, swap_open_offer_cap=cap)
        display(h, names_default='short' if cap % 2 else 'full')
    few = count()
    for cap in range(4, 14):
        save(h, swap_open_offer_cap=cap)
        display(h, names_default='short' if cap % 2 else 'full')
    assert count() == few


def test_a_connected_agent_reads_no_settings_history(h):
    from dataclasses import replace
    from apps.api.auth import Actor
    with transaction(h.app.state.engine) as db:
        fields = {'identity_id': h.seed['identities']['admin'], 'department_id': h.seed['department_id']}
        actor = Actor(**{**{key: None for key in Actor.__dataclass_fields__}, **fields, 'roles': frozenset({'admin'})})
        assert settings_history.readable(db, actor)
        assert settings_history.readable(db, replace(actor, agent_grant_id='synthetic-grant')) == []


def colleague(h):
    """A second administrator of the same department."""
    if 'colleague' not in h.seed['identities']:
        identity(h, 'colleague', ['admin'])


@pytest.mark.parametrize('section', ['names', 'notifications', 'scheduling_groups', 'auto_schedule'])
def test_an_old_entry_is_undone_safely_after_someone_else_saved(h, section):
    """The list was read, then a colleague saved: the old undo is refused and changes nothing. Read again, the same entry
    offers its values back as a new save, and only the colleague's is the one to undo."""
    colleague(h)
    weights = s.GenerationOptions().model_dump(mode='json')['scoring']['weights']
    people = [h.seed['identities']['coordinator']]
    seen = {'revision': None}

    def write(role, step):
        if section == 'names':
            display(h, role, names_default=('short', 'full', 'short')[step], whereabouts={'area_share': 30 + step, 'max_areas': 2})
        elif section == 'auto_schedule':
            save(h, role, generation_defaults={'scoring': {'weights': {**weights, 'fairness': weights['fairness'] + step + 1}}})
        elif section == 'notifications':
            revision = seen['revision'] or h.get('staff', '/api/me/notification-preferences')['policy_revision']
            seen['revision'] = h.command(role, 'notification.policy.update', {
                'department_id': h.seed['department_id'], 'push_enabled': True, 'reason': REASON,
                'lock_screen_detail': ('event', 'generic', 'event_date')[step]}, revision=revision)['revision']
        else:
            seen['revision'] = h.command(role, 'planning.settings', {'definition': {
                'coordinator_identity_ids': people, 'archive_after_days': 30 + step}, 'reason': REASON}, revision=seen['revision'])['settings']['revision']

    for step in (0, 1):
        write('admin', step)
    before = entries(h, section=section)
    stale, ident = before[0]['undo'], before[0]['id']
    assert stale['latest']
    write('colleague', 2)
    newest = entries(h, section=section)[0]
    answer = h.command('admin', stale['kind'], {**stale['payload'], 'reason': REASON}, stale.get('target_id'), stale['expected_revision'], status=409)
    assert answer['error']['code'] == 'STALE_REVISION'
    listed = entries(h, section=section)
    assert listed[0] == newest and newest['actor'] != before[0]['actor'] and newest['undo']['latest']  # nothing was changed or hidden
    again = next(entry for entry in listed if entry['id'] == ident)
    assert not again['undo']['latest'] and again['undo']['payload']['version_id'] != stale['payload']['version_id']
    redo(h, 'admin', again['undo'])
    # It comes back as it was after that save, on top of the colleague's.
    now, wanted = said(entries(h, section=section)[0]), said(before[0])
    assert {field: sides[1] for field, sides in now.items() if field in wanted} == {field: sides[1] for field, sides in wanted.items()}


def turned(index):
    """One switch turned forth and back."""
    return {'names_default': 'short' if index % 2 else 'full'}


def own_look(index):
    """The same switch, and a value no other save has."""
    return {**turned(index), 'honorifics': [f'S{index}']}


def synthetic_saves(h, count, *, kind, at, step=timedelta(0), look=turned):
    """Older saves written straight into the immutable log, as `count` real ones would have left them; ids are random, so
    they say nothing about the order. Display saves get their version too. Returns the version ids, oldest first."""
    from apps.api.services.common import record
    ids, versions, rows = [str(uuid4()) for _ in range(count)], [], []
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        snapshot = json.loads(json.dumps(record(department), default=str))
        common = {'department_id': department.id, 'actor_id': h.seed['identities']['admin'], 'reason': REASON}
        for index in range(count):
            moment = at + step * index
            style = {**(department.display_settings or {}), **look(index)}
            versions.append({**common, 'id': ids[index], 'revision': index + 1, 'definition': style, 'created_at': moment,
                             'previous_id': ids[index - 1] if index else None})
            rows.append({**common, 'id': str(uuid4()), 'kind': kind, 'object_id': department.id, 'object_revision': index + 1,
                         'snapshot': {**snapshot, 'swap_open_offer_cap': index + 1, 'display_settings': style}, 'created_at': moment + step / 2})
        if kind == 'department_display':
            db.execute(insert(m.DisplaySettingsVersion), versions)
            department.display_settings = versions[-1]['definition']  # the last save is what is in force
        db.execute(insert(m.DefinitionHistory), rows)
        department.revision = count + 1
    return ids


def on_from(saves):
    """A cursor that goes on from one save in each named source (its place in SOURCES); every other source has ended."""
    return '.'.join(saves.get(n, '') for n in range(len(settings_history.SOURCES)))


def every_page(h, section, limit):
    whole, cursor = [], None
    while True:
        page = h.get('admin', f'{PATH}?limit={limit}' + (f'&section={section}' if section else '') + (f'&cursor={cursor}' if cursor else ''))
        whole += page['entries']
        cursor = page['next_cursor']
        if not cursor:
            return whole


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def on_each(request):
    return request.getfixturevalue(request.param)


def test_saves_in_one_instant_keep_the_order_they_were_made_in(on_each, monkeypatch):
    """The revision decides, not the id, within a page and across pages and batches."""
    h = on_each
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    synthetic_saves(h, 20, kind='department_settings', at=datetime(2026, 1, 5, 9, tzinfo=timezone.utc))
    whole = every_page(h, 'swaps', 2)
    assert [said(entry)['swap_open_offer_cap'] for entry in whole if not entry.get('first')] == [(cap - 1, cap) for cap in range(20, 1, -1)]
    assert len({entry['id'] for entry in whole}) == len(whole) == 20


def test_a_clock_set_back_neither_hides_a_save_nor_shows_it_twice(on_each, monkeypatch):
    """24 saves turn by turn in two tables, the clock five minutes back after half of them. However many a page holds,
    every save is there once, and each table's in the order they were made."""
    h, start = on_each, datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    with transaction(h.app.state.engine, write=True) as db:
        home, common = h.seed['department_id'], {'department_id': h.seed['department_id'], 'actor_id': h.seed['identities']['admin']}
        policy = db.scalar(select(m.NotificationPolicyVersion.revision).where(m.NotificationPolicyVersion.department_id == home)
                           .order_by(m.NotificationPolicyVersion.revision.desc()).limit(1)) or 0
        for n in range(-2, 24):  # two before them, so that all 24 say what they changed
            at = start + timedelta(minutes=n) - (timedelta(minutes=5) if n >= 12 else timedelta(0))
            told = {**common, 'created_at': at, 'reason': f'Save {n}'}
            if n % 2:
                db.add(m.NotificationPolicyVersion(**told, revision=policy + 3 + n // 2, effective_from=at, definition=s.NotificationPolicy(
                    push_enabled=bool(n // 2 % 2)).model_dump(mode='json')))
            else:
                db.add(m.DefinitionHistory(**told, kind='department_settings', object_id=home, object_revision=n // 2 + 2,
                                           snapshot={'swap_open_offer_cap': n // 2 + 2}))
    for limit in (1, 2, 3, 5, 7, 30):
        made = [int(entry['reason'][5:]) for entry in every_page(h, None, limit) if entry['reason'].startswith('Save ')]
        made = [n for n in made if n >= 0]
        assert sorted(made) == list(range(24)), (limit, made)
        for table in (0, 1):
            assert [n for n in made if n % 2 == table] == sorted((n for n in made if n % 2 == table), reverse=True), (limit, made)


def restorable_saves(h, section, values, moments, lag=None):
    """Saves of page display or of scoring, one a value, with the version each made in the same instant, or its `lag` before.
    Written straight into the immutable tables, because only there the clock is ours. Returns the version ids, oldest first."""
    from apps.api.services.common import record
    model, kind = {'names': (m.DisplaySettingsVersion, 'department_display'),
                   'display': (m.DisplaySettingsVersion, 'department_display'),
                   'auto_schedule': (m.ScoreSettingsVersion, 'department_settings')}[section]
    ids = []
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        common = {'department_id': department.id, 'actor_id': h.seed['identities']['admin'], 'reason': REASON}
        for n, (value, at) in enumerate(zip(values, moments, strict=True)):
            if section == 'names':
                definition = department.display_settings = {**(department.display_settings or {}), 'names_default': value}
            elif section == 'display':
                definition = department.display_settings = {**(department.display_settings or {}), 'whereabouts': {'area_share': value, 'max_areas': 2}}
            else:
                options = s.GenerationOptions().model_dump(mode='json')
                options['scoring']['weights']['fairness'] = value
                department.generation_defaults = options
                definition = {key: options['scoring'][key] for key in ('weights', 'strengths')}
            department.revision += 1
            ids.append(str(uuid4()))
            db.add(model(**common, id=ids[-1], revision=n + 1, definition=definition, created_at=at, previous_id=ids[-2] if n else None))
            db.flush()
            db.add(m.DefinitionHistory(**common, kind=kind, object_id=department.id, object_revision=department.revision, created_at=at + (lag[n] if lag else timedelta(0)),
                                       snapshot=json.loads(json.dumps(record(department), default=str))))
            db.flush()
    return ids


def in_force(h, section):
    department, _ = me(h)
    if section == 'names':
        return department['display_settings']['names_default']
    return (department['display_settings']['whereabouts']['area_share'] if section == 'display'
            else department['generation_defaults']['scoring']['weights']['fairness'])


def clock_set_back(count):
    """A save a minute, the clock five minutes back after half of them."""
    start = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    return [start + timedelta(minutes=n - (5 if n >= count // 2 else 0)) for n in range(count)]


@pytest.mark.parametrize('section', ['display', 'auto_schedule'])
def test_restore_names_the_version_its_own_save_made_after_the_clock_was_set_back(on_each, section):
    h, values = on_each, list(range(20, 44))
    ids = restorable_saves(h, section, values, clock_set_back(24))
    for limit in (1, 5, 30):
        listed = [entry for entry in every_page(h, section, limit) if not entry.get('first')]
        own = {now: entry['undo'] for entry in listed if (now := next(iter(said(entry).values()))[1]) != values[0]}
        # The latest save goes back to the one before it, every other one comes back itself.
        assert {value: (undo['payload']['version_id'], undo['latest']) for value, undo in own.items()} == {
            value: (ids[22], True) if n == 23 else (ids[n], False) for n, value in enumerate(values) if n}, limit
    # Through the real command: what was in force after that save, not its neighbour's.
    redo(h, 'admin', own[values[10]])
    assert in_force(h, section) == values[10]


@pytest.mark.parametrize('section', ['display', 'auto_schedule'])
def test_saves_that_left_the_same_settings_restore_them_and_only_the_latest_is_undone(on_each, section):
    """One setting turned forth and back, as a switch is: equal versions bring back the same, whichever is named."""
    h, values = on_each, [20 + n % 2 for n in range(12)]
    ids = restorable_saves(h, section, values, clock_set_back(12))
    for limit in (1, 30):
        listed = [entry for entry in every_page(h, section, limit) if not entry.get('first')]
        now = [next(iter(said(entry).values()))[1] for entry in listed]
        # The newest goes back to the one before it; an older one that holds what is in force has nothing to bring back.
        offers = [(undo['latest'], values[ids.index(undo['payload']['version_id'])]) if (undo := entry.get('undo')) else None for entry in listed]
        assert offers == [(True, 20)] + [None if value == values[-1] else (False, value) for value in now[1:]], limit
        assert not any(entry.get('no_restore') for entry in listed), limit


@pytest.mark.parametrize('section', ['display', 'auto_schedule'])
def test_a_save_whose_version_is_not_there_offers_no_neighbour(h, section):
    ids = restorable_saves(h, section, [20, 21, 22, 23], clock_set_back(4))
    model = m.DisplaySettingsVersion if section == 'display' else m.ScoreSettingsVersion
    kept, below = settings_history._Versions.made_by, {'asked': []}

    def without_the_third(self, settings, moment):
        self.held = [(row, held) for row, held in self.held if row.id != ids[2]]
        below['asked'].append(self.model)
        return kept(self, settings, moment)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings_history._Versions, 'made_by', without_the_third)
        patch.setattr(settings_history._Versions, '_near', lambda self, moment: [])
        latest, lost, older = entries(h, section=section)[:3]
    assert set(below['asked']) == {model}
    assert lost['no_restore'] and 'undo' not in lost and said(lost)
    assert latest['undo']['payload']['version_id'] == ids[2] and older['undo']['payload']['version_id'] == ids[1]
    assert 'no_restore' not in latest and 'no_restore' not in older


def test_a_page_reads_only_the_display_versions_it_needs_however_many_there_are(on_each):
    from sqlalchemy import event
    h = on_each
    count = 4000
    ids = synthetic_saves(h, count, kind='department_display', at=datetime(2026, 1, 5, 9, tzinfo=timezone.utc), step=timedelta(seconds=10), look=own_look)
    with transaction(h.app.state.engine) as db:
        rows = db.execute(select(m.DefinitionHistory.id, m.DefinitionHistory.object_revision).where(
            m.DefinitionHistory.kind == 'department_display')).all()
    at_revision = {revision: ident for ident, revision in rows}

    def page(cursor=None):
        asked = []

        def listen(_connection, _cursor, statement, parameters, context, _many):
            if 'FROM display_settings_versions' in statement:
                assert 'LIMIT' in statement  # never the whole table
                asked.append(context.compiled_parameters[0]['param_1'])
        event.listen(h.app.state.engine, 'before_cursor_execute', listen)
        try:
            return h.get('admin', f'{PATH}?section=names&limit=30' + (f'&cursor={cursor}' if cursor else ''))['entries'], asked
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', listen)

    # The newest page, one in the middle and one near the start: each entry has the version its own save made.
    for newest in (count, count // 2, 40):
        found, asked = page(None if newest == count else on_from({0: at_revision[newest]}))
        assert len(found) == 30
        assert [entry['id'] for entry in found] == [at_revision[newest - k] for k in range(30)]
        for k, entry in enumerate(found):
            version = ids[newest - k - 1]
            assert entry['undo']['payload']['version_id'] == (ids[newest - 2] if newest - k == count else version)
        # Two or three batches and, far back, a search by halving (12 one-row reads for 4,000 versions).
        assert sum(asked) <= 3 * settings_history.BATCH + 13 and len(asked) <= 16, asked


def test_an_organisation_of_thousands_of_departments_asks_no_more_of_the_database(on_each):
    """The organisation is a condition in the query, never a list of its departments; only the page's own are named."""
    h = on_each
    grant_branding_editor(h)
    count, engine = 4000, h.app.state.engine
    moment, ident = datetime(2026, 1, 5, 9, tzinfo=timezone.utc), h.seed['organisation_id']

    def shared_save(department, revision, name, before):
        return {'id': str(uuid4()), 'department_id': department, 'actor_id': h.seed['identities']['admin'], 'reason': REASON,
                'kind': 'application_branding', 'object_id': 'application', 'object_revision': revision,
                'snapshot': {'data': {'app_name': name}, 'previous': {'app_name': before}}, 'created_at': moment + timedelta(minutes=revision)}

    def ask(cursor=None):
        seen = []

        def listen(_connection, _cursor, statement, parameters, _context, _many):
            seen.append((statement, len(parameters)))
        once_a_minute.listen(engine, listen)
        try:
            page = h.get('admin', f'{PATH}?section=branding&limit=3' + (f'&cursor={cursor}' if cursor else ''))
        finally:
            once_a_minute.remove(engine, listen)
        return page, seen

    with transaction(engine, write=True) as db:
        db.execute(insert(m.DefinitionHistory), [shared_save(h.seed['department_id'], step, f'Name {step}', f'Name {step - 1}') for step in range(2, 8)])
    _, few = ask()
    with transaction(engine, write=True) as db:
        ids = [str(uuid4()) for _ in range(count)]
        db.execute(insert(m.Department), [{'id': key, 'organisation_id': ident, 'name': f'Synthetic department {index}'} for index, key in enumerate(ids)])
        db.execute(insert(m.DefinitionHistory), [shared_save(ids[step], 10 + step, f'Far {step}', f'Far {step - 1}') for step in range(6)])
    first, many = ask()
    assert [entry['department'] for entry in first['entries']] == [f'Synthetic department {step}' for step in (5, 4, 3)]
    second, further = ask(first['next_cursor'])
    assert [entry['department'] for entry in second['entries']] == [f'Synthetic department {step}' for step in (2, 1, 0)]
    # One read more names the page's departments, one more finds the save the page goes on from; no query carries a list of departments.
    assert len(many) <= len(few) + 1 and len(further) <= len(few) + 3, (len(few), len(many), len(further))
    assert max(bound for _, bound in many + further) <= 20


HISTORY_TABLES = ('definition_history', 'notification_policy_versions', 'planning_settings_versions', 'audit_events')


def history_rows_read(engine, ask):
    """(the answer, rows PostgreSQL read from each history table, the scans that read them), from its own plans."""
    from sqlalchemy import event
    read, scans = dict.fromkeys(HISTORY_TABLES, 0), []

    def bitmap_indexes(node):
        found = []
        for child in node.get('Plans', []):
            if child.get('Node Type') == 'Bitmap Index Scan':
                found.append(child.get('Index Name'))
            elif not child.get('Relation Name'):
                found.extend(bitmap_indexes(child))
        return found

    def walk(node):
        table = node.get('Relation Name')
        if table in read:
            rows = sum(node.get(key, 0) for key in ('Actual Rows', 'Rows Removed by Filter', 'Rows Removed by Index Recheck'))
            read[table] += rows * node['Actual Loops']
            if node['Node Type'] == 'Bitmap Heap Scan':
                for index in bitmap_indexes(node) or [None]:
                    scans.append((table, node['Node Type'], index, rows * node['Actual Loops']))
            else:
                scans.append((table, node['Node Type'], node.get('Index Name'), rows * node['Actual Loops']))
        for child in node.get('Plans', []):
            walk(child)

    def listen(connection, _cursor, statement, parameters, _context, _many):
        if statement.startswith('SELECT') and any(table in statement for table in HISTORY_TABLES):
            with connection.connection.cursor() as cursor:
                cursor.execute('EXPLAIN (ANALYZE, FORMAT JSON) ' + statement, parameters)
                walk(cursor.fetchone()[0][0]['Plan'])
    event.listen(engine, 'before_cursor_execute', listen)
    try:
        return ask(), read, scans
    finally:
        event.remove(engine, 'before_cursor_execute', listen)


@pytest.mark.postgres
def test_a_page_reads_as_little_of_a_long_history_as_of_a_short_one(runtime, pg):  # noqa: F811
    """By rows read, never by time, as the production role: the first page, one in the middle and one near the start."""
    from sqlalchemy import text
    h, engine = runtime, pg.app.state.engine
    grant_branding_editor(pg)
    with transaction(engine, write=True) as db:
        siblings = [m.Department(organisation_id=h.seed['organisation_id'], name=f'Synthetic sibling {n}') for n in range(3)]
        db.add_all(siblings)
        db.flush()
        homes = [h.seed['department_id'], *(row.id for row in siblings)]
    shared = {'d': homes[0], 'o': h.seed['organisation_id'], 'a': h.seed['identities']['admin'], 'r': REASON, 'homes': homes,
              'kinds': [*settings_history.DEPARTMENT_KINDS], 'sign_in': [*settings_history.SIGN_IN_ACTIONS],
              'policy': json.dumps(s.NotificationPolicy().model_dump(mode='json'))}
    # One save a minute, turning through the kinds, and for the shared settings through the departments.
    said_by = ("timestamptz '2020-01-01' + n * interval '1 minute', CAST(:a AS text), CAST(:r AS text) "
               'FROM generate_series(CAST(:first AS int), CAST(:last AS int)) n')
    anywhere = '(CAST(:homes AS text[]))[n % 4 + 1]'
    logged = (
        ('CAST(:d AS text)', '(CAST(:kinds AS text[]))[n % 5 + 1]', 'CAST(:d AS text)',
         "'swap_open_offer_cap', n, 'session_max_hours', n, 'bulk_settings', json_build_object('bulk_direct_max', n), "
         "'display_settings', json_build_object('names_default', n::text)"),
        (anywhere, "'organisation_settings'", 'CAST(:o AS text)', "'name', n::text"),
        (anywhere, "'application_branding'", "'application'",
         "'data', json_build_object('app_name', n::text), 'previous', json_build_object('app_name', (n - 1)::text)"))
    versions = (('notification_policy_versions', 'CAST(:policy AS json)', 'effective_from, ', 'now(), '),
                ('planning_settings_versions', "CAST('{}' AS json)", '', ''))
    found, first = {}, 100
    for last in (1_000, 50_000):
        values = {**shared, 'first': first, 'last': last}
        with transaction(engine, write=True) as db:
            for home, kind, target, snapshot in logged:
                db.execute(text('INSERT INTO definition_history (id, revision, department_id, kind, object_id, object_revision, '
                                'snapshot, created_at, actor_id, reason) SELECT gen_random_uuid()::text, 1, '
                                f'{home}, {kind}, {target}, n, json_build_object({snapshot}), {said_by}'), values)
            for table, definition, column, value in versions:
                db.execute(text(f'INSERT INTO {table} (id, revision, department_id, definition, {column}created_at, actor_id, reason) '
                                f'SELECT gen_random_uuid()::text, n, CAST(:d AS text), {definition}, {value}{said_by}'), values)
            db.execute(text("INSERT INTO audit_events (id, revision, department_id, target_id, action, detail, correlation_id, "
                            "created_at, actor_id, reason) SELECT gen_random_uuid()::text, 1, "
                            f"{anywhere}, 'environment', (CAST(:sign_in AS text[]))[n % 3 + 1], "
                            "json_build_object('changed_fields', json_build_array('remember_me_days'), 'revision', n), "
                            f"'synthetic-' || n::text, {said_by}"), values)
        with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as db:
            for table in HISTORY_TABLES:
                db.execute(text('ANALYZE ' + table))
            def on(n):
                """Every table goes on from its save number n."""
                kept = {kind: ident for kind, ident in db.execute(text('SELECT kind, id FROM definition_history WHERE object_revision = :n'), {'n': n})}
                own = next(ident for kind, ident in kept.items() if kind in settings_history.DEPARTMENT_KINDS)
                policy, planning = (db.scalar(text(f'SELECT id FROM {table} WHERE revision = :n'), {'n': n}) for table, *_ in versions)
                sign_in = db.scalar(text("SELECT id FROM audit_events WHERE target_id = 'environment' AND (detail->>'revision')::int = :n"), {'n': n})
                return on_from({0: own, 1: kept['organisation_settings'], 2: policy, 3: planning, 4: kept['application_branding'], 5: sign_in})
            places = (('first', None), ('middle', on(last // 2)), ('start', on(110)))
        for place, cursor in places:
            page, read, scans = history_rows_read(h.app.state.engine, lambda: h.get('admin', PATH + '?limit=30' + (f'&cursor={cursor}' if cursor else '')))
            assert page['entries'], place
            found[place, last] = read, scans
        first = last + 1
    for place in ('first', 'middle', 'start'):
        (short, _), (long, scans) = found[place, 1_000], found[place, 50_000]
        # Fifty times the saves, and not one row more.
        assert all(long[table] <= short[table] for table in HISTORY_TABLES), (place, short, long)
        assert sum(long.values()) <= 600, (place, long)
        assert max(rows for *_, rows in scans) <= settings_history.BATCH, (place, scans)
        # Down the unique key alone; by its id only the one save a table goes on from.
        by_id = [rows for table, _, index, rows in scans if (table, index) == ('definition_history', 'definition_history_pkey')]
        assert all(rows <= 1 for rows in by_id) and (place != 'first' or not by_id), (place, scans)
        assert {index for table, _, index, _ in scans if table == 'definition_history'} - {'definition_history_pkey'} == {
            'uq_definition_history_department_object_revision'}, (place, scans)
        audit_by_id = [rows for table, _, index, rows in scans if (table, index) == ('audit_events', 'audit_events_pkey')]
        assert all(rows <= 1 for rows in audit_by_id) and (place != 'first' or not audit_by_id), (place, scans)
        audit_indexes = {index for table, _, index, _ in scans if table == 'audit_events'} - {'audit_events_pkey'}
        assert audit_indexes and audit_indexes <= {'ix_audit_events_target_action_at', 'ix_audit_events_department_action_at'}, (place, scans)


def test_audited_history_matches_full_sort_across_ties_actions_targets_and_pages(on_each, monkeypatch):
    """Equal timestamps (larger than a batch), multiple actions/targets/departments, and NULL targets all paginate in
    the exact same `(created_at, seq, id)` descending order as a full sort."""
    h = on_each
    grant_branding_editor(h)
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    start = datetime(2026, 1, 5, 9, tzinfo=UTC)
    tie_at = start + timedelta(minutes=10)
    with transaction(h.app.state.engine, write=True) as db:
        sibling = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic sibling')
        db.add(sibling)
        db.flush()
        provider_a = m.AiProviderProfile(department_id=h.seed['department_id'], name='Synthetic A', kind='openai_chat',
                                         model='synthetic-a', base_url='https://example.com/a', enabled=True,
                                         created_by=h.seed['identities']['operator'])
        provider_b = m.AiProviderProfile(department_id=h.seed['department_id'], name='Synthetic B', kind='openai_chat',
                                         model='synthetic-b', base_url='https://example.com/b', enabled=True,
                                         created_by=h.seed['identities']['operator'])
        db.add_all([provider_a, provider_b])
        db.flush()
        dept_ids = (h.seed['department_id'], sibling.id)
        provider_targets = (provider_a.id, provider_b.id, h.seed['department_id'], None)
        actor_id = h.seed['identities']['admin']

        def add_event(department_id, target_id, action, at, detail):
            row = m.AuditEvent(
                id=str(uuid4()), department_id=department_id, actor_id=actor_id, action=action, target_id=target_id,
                reason=REASON, detail=detail, correlation_id=f'corr-{uuid4().hex[:8]}', created_at=at,
            )
            db.add(row)
            db.flush()

        # 1. Sign-in (shared across sibling departments, 3 actions, tie group of 12 > BATCH=3 plus distinct times).
        for step in range(24):
            at = tie_at if 6 <= step < 18 else start + timedelta(minutes=step)
            dept = dept_ids[step % 2]
            action = settings_history.SIGN_IN_ACTIONS[step % len(settings_history.SIGN_IN_ACTIONS)]
            add_event(dept, 'environment', action, at, {'changed_fields': ['remember_me_days'], 'revision': step + 1})

        # 2. AI provider (multiple targets including None + department_id + profiles, 5 actions, tie group > BATCH).
        ai_actions = tuple(settings_history.AI_FIELDS)
        for step in range(20):
            at = tie_at if 5 <= step < 15 else start + timedelta(minutes=step)
            add_event(h.seed['department_id'], provider_targets[step % len(provider_targets)], ai_actions[step % len(ai_actions)], at, {})

        # 3. Integrations (target_id IS NULL, 2 actions, tie group > BATCH).
        gh_actions = tuple(settings_history.GITHUB_FIELDS)
        for step in range(16):
            at = tie_at if 4 <= step < 12 else start + timedelta(minutes=step)
            add_event(h.seed['department_id'], None, gh_actions[step % len(gh_actions)], at, {})

    def expected_ids(actions, department_ids, targets):
        spot = settings_history._spot(m.AuditEvent)
        with transaction(h.app.state.engine) as db:
            return db.scalars(
                select(m.AuditEvent.id)
                .where(
                    m.AuditEvent.department_id.in_(department_ids),
                    m.AuditEvent.action.in_(actions),
                    settings_history._targets_match(m.AuditEvent.target_id, targets),
                )
                .order_by(*(column.desc() for column in spot))
            ).all()

    cases = (
        ('admin', 'sign_in', settings_history.SIGN_IN_ACTIONS, dept_ids, ('environment',)),
        ('operator', 'ai_provider', tuple(settings_history.AI_FIELDS), (h.seed['department_id'],), provider_targets),
        ('operator', 'integrations', tuple(settings_history.GITHUB_FIELDS), (h.seed['department_id'],), (None,)),
    )
    for role, section, actions, depts, targets in cases:
        want = expected_ids(actions, depts, targets)
        assert len(want) >= 16
        for limit in (1, 2, 3, 5, 30):
            whole, cursor = [], None
            while True:
                page = h.get(role, f'{PATH}?section={section}&limit={limit}' + (f'&cursor={cursor}' if cursor else ''))
                whole += page['entries']
                cursor = page['next_cursor']
                if not cursor:
                    break
            assert [entry['id'] for entry in whole] == want, (section, limit)


def test_audited_history_reads_bounded_index_batches_at_scale(h):
    """Hundreds vs thousands of sign-in and integration audit saves keep page 1 & page 2 bounded on
    `ix_audit_events_target_action_at` with no full-table sort."""
    from sqlalchemy import event
    grant_branding_editor(h)
    engine = h.app.state.engine
    start = datetime(2026, 1, 5, 9, tzinfo=UTC)
    with transaction(engine, write=True) as db:
        siblings = [m.Department(organisation_id=h.seed['organisation_id'], name=f'Synthetic sibling {n}') for n in range(3)]
        db.add_all(siblings)
        db.flush()
        homes = [h.seed['department_id'], *(row.id for row in siblings)]

    def seed_audit(first, last):
        sign_in_rows = [
            {
                'id': str(uuid4()), 'revision': 1, 'department_id': homes[n % len(homes)],
                'actor_id': h.seed['identities']['admin'], 'target_id': 'environment',
                'action': settings_history.SIGN_IN_ACTIONS[n % len(settings_history.SIGN_IN_ACTIONS)],
                'reason': REASON, 'detail': {'changed_fields': ['remember_me_days'], 'revision': n},
                'correlation_id': f'synth-si-{n}', 'created_at': start + timedelta(seconds=n),
            }
            for n in range(first, last)
        ]
        gh_actions = tuple(settings_history.GITHUB_FIELDS)
        gh_rows = [
            {
                'id': str(uuid4()), 'revision': 1, 'department_id': h.seed['department_id'],
                'actor_id': h.seed['identities']['operator'], 'target_id': None,
                'action': gh_actions[n % len(gh_actions)], 'reason': REASON, 'detail': {},
                'correlation_id': f'synth-gh-{n}', 'created_at': start + timedelta(seconds=n),
            }
            for n in range(first, last)
        ]
        with transaction(engine, write=True) as db:
            db.execute(insert(m.AuditEvent), sign_in_rows + gh_rows)

    def inspect_pages(role, section):
        plans = []

        def listen(connection, _cursor, statement, parameters, _context, _many):
            if statement.startswith('SELECT') and 'FROM audit_events' in statement:
                raw = connection.connection.cursor()
                try:
                    plan = [row[3] for row in raw.execute('EXPLAIN QUERY PLAN ' + statement, parameters).fetchall()]
                finally:
                    raw.close()
                plans.append((statement, plan))

        event.listen(engine, 'before_cursor_execute', listen)
        try:
            page1 = h.get(role, f'{PATH}?section={section}&limit=30')
            page2 = h.get(role, f"{PATH}?section={section}&limit=30&cursor={page1['next_cursor']}")
        finally:
            event.remove(engine, 'before_cursor_execute', listen)
        assert len(page1['entries']) == 30 and len(page2['entries']) == 30
        assert not ({e['id'] for e in page1['entries']} & {e['id'] for e in page2['entries']})
        for statement, plan in plans:
            joined = ' | '.join(plan)
            assert any(
                index in joined
                for index in (
                    'ix_audit_events_target_action_at',
                    'ix_audit_events_department_action_at',
                    'sqlite_autoindex_audit_events_1',
                )
            ), (statement, plan)
            if 'created_at=?' not in joined:
                assert 'USE TEMP B-TREE FOR ORDER BY' not in joined, (statement, plan)
        return len(plans)

    seed_audit(0, 200)
    short_si = inspect_pages('admin', 'sign_in')
    short_gh = inspect_pages('operator', 'integrations')
    seed_audit(200, 2000)
    long_si = inspect_pages('admin', 'sign_in')
    long_gh = inspect_pages('operator', 'integrations')
    assert long_si <= short_si and long_gh <= short_gh, (short_si, long_si, short_gh, long_gh)


def stored(h, model):
    with transaction(h.app.state.engine) as db:
        return db.execute(select(model.id, model.revision, model.definition, model.created_at).where(
            model.department_id == h.seed['department_id']).order_by(model.revision)).all()


def saved_by_command(h, values):
    """Real saves as fast as they go, page display and scoring in turn, each with a value of its own: value -> version id."""
    made, scoring = {'display': {}, 'auto_schedule': {}}, s.ScoreSettingsDefinition().model_dump(mode='json')
    for value in values:
        made['display'][value] = display(h, whereabouts={'area_share': value, 'max_areas': 2})['version_id']
        definition = {'strengths': scoring['strengths'], 'weights': {**scoring['weights'], 'fairness': value}}
        latest = stored(h, m.ScoreSettingsVersion)
        made['auto_schedule'][value] = h.command('admin', 'score.settings', {'definition': definition, 'reason': REASON},
                                                 h.seed['department_id'], latest[-1].revision if latest else None)['settings']['id']
    return made


def offered(entry):
    """(what the save set, the version its Restore names or None, whether the row says that there is none)."""
    changes = said(entry)
    value = next(changes[name][1] for name in ('area_share', 'scoring.weights.fairness') if name in changes)
    return value, (entry.get('undo') or {}).get('payload', {}).get('version_id'), entry.get('no_restore', False)


def test_many_quick_saves_keep_the_restore_of_each(on_each, monkeypatch):
    """Commands one after another, more than the versions a page looks through at once: every row names its own."""
    h = on_each
    monkeypatch.setattr(settings_history, 'BATCH', 4)
    made = saved_by_command(h, range(41, 71))
    for section, model in (('display', m.DisplaySettingsVersion), ('auto_schedule', m.ScoreSettingsVersion)):
        versions = stored(h, model)
        assert len(versions) == 31 and len({row.created_at for row in versions}) == 31, 'a version a command, each at its own time'
        own = {**made[section], 70: made[section][69]}  # the latest save goes back to the one before it
        for limit in (1, 7, 100):
            rows = [offered(entry) for entry in every_page(h, section, limit)]
            assert rows == [(value, own[value], False) for value in range(70, 40, -1)], (section, limit)


def test_where_the_clock_went_back_over_many_saves_a_row_says_it_has_no_restore(on_each, monkeypatch):
    """The second half of the saves carries earlier times than the first. A page that starts deep among them may not find
    a save's version in the few it reads: then the row says so. It never names another one."""
    h = on_each
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    made = saved_by_command(h, range(41, 53))
    monkeypatch.setattr(domain_time, '_offset', domain_time._offset - timedelta(minutes=10))
    later = saved_by_command(h, range(53, 65))
    for section in made:
        own = {**made[section], **later[section], 64: later[section][63]}
        whole = [offered(entry) for entry in every_page(h, section, 100)]
        assert whole == [(value, own[value], False) for value in range(64, 40, -1)], section
        deep = [offered(entry) for entry in every_page(h, section, 1)]
        assert [value for value, _, _ in deep] == list(range(64, 40, -1)), section
        assert all((version, lost) in ((own[value], False), (None, True)) for value, version, lost in deep), section
        assert any(lost for _, _, lost in deep), section


WAYS = {'display': ('a', 'b'), 'auto_schedule': (41, 42), 'notifications': ('event', 'generic'), 'scheduling_groups': (31, 32)}


def write(h, section, value):
    """One save of a section, by its own command."""
    if section == 'display':
        return display(h, whereabouts={'area_share': 41 if value == 'a' else 42, 'max_areas': 2})
    if section == 'auto_schedule':
        weights = s.ScoreSettingsDefinition().model_dump(mode='json')['weights']
        return save(h, generation_defaults={'scoring': {'weights': {**weights, 'fairness': value}}})
    if section == 'notifications':
        return h.command('admin', 'notification.policy.update', {'department_id': h.seed['department_id'], 'push_enabled': True,
            'lock_screen_detail': value, 'reason': REASON}, revision=h.get('staff', '/api/me/notification-preferences')['policy_revision'])
    row = h.get('admin', '/api/planning-settings')['settings']
    return h.command('admin', 'planning.settings', {'definition': {'coordinator_identity_ids': [h.seed['identities']['coordinator']],
        'archive_after_days': value}, 'reason': REASON}, revision=row['revision'] if row else None)


def held(h, section):
    """What a section has in force, as its own page reads it."""
    if section in ('display', 'auto_schedule'):
        return in_force(h, section)
    if section == 'notifications':
        return stored(h, m.NotificationPolicyVersion)[-1].definition['lock_screen_detail']
    return h.get('admin', '/api/planning-settings')['settings']['definition']['archive_after_days']


@pytest.mark.parametrize('section', WAYS)
def test_a_way_back_is_offered_only_where_it_changes_something(on_each, section):
    h, (a, b) = on_each, WAYS[section]
    save(h, swap_open_offer_cap=7)
    write(h, section, b)
    values = []
    for value in (a, b, a):
        write(h, section, value)
        values.append(held(h, section))

    def offers():
        return [(undo['latest'] if (undo := entry.get('undo')) else None) for entry in entries(h, section=section) if entry['changes']][:3]
    assert values[0] == values[2] != values[1]
    assert offers() == [True, False, None]  # taken back, brought back, and the oldest already in force
    write(h, section, a)  # the same settings again: a version more, and no change
    assert held(h, section) == values[2] and offers() == [True, False, None]
    undo = next(entry for entry in entries(h, section=section) if entry['changes'])['undo']
    redo(h, 'admin', undo)
    assert held(h, section) == values[1]
    # That was a change of its own: Undo is there now, and both saves of the other value can come back.
    assert offers() == [True, False, None]


def test_page_display_keeps_its_undo_after_other_settings_were_saved_into_its_store(on_each):
    """Print scale and page display share one table. A save of the first is no change of the second: Undo stays with the
    page display save, brings back what was there before it, and leaves the print scale alone."""
    h = on_each
    save(h, swap_open_offer_cap=7)
    write(h, 'display', 'a')
    write(h, 'display', 'b')
    save(h, print_min_scale=0.75)
    newest, older = entries(h, section='display')[:2]
    assert newest['undo']['latest'] and not older['undo']['latest']
    redo(h, 'admin', newest['undo'])
    settings = me(h)[0]['display_settings']
    assert (settings['whereabouts']['area_share'], settings['print_min_scale']) == (41, 0.75)


@pytest.mark.parametrize('limit', [2, 100])
def test_each_page_display_save_finds_its_version_among_many_of_another_page(on_each, monkeypatch, limit):
    h, areas = on_each, (41, 42, 43, 44)
    save(h, swap_open_offer_cap=7)
    made = {}
    for turn, area in enumerate(areas):
        made[area] = display(h, whereabouts={'area_share': area, 'max_areas': 2})['version_id']
        for step in range(8):
            save(h, print_min_scale=round(.6 + (turn * 8 + step) / 100, 2))
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    listed = [entry for entry in every_page(h, 'display', limit) if entry['changes']]
    assert [offered(entry) for entry in listed] == [(44, offered(listed[0])[1], False), *((area, made[area], False) for area in (43, 42, 41))]
    assert listed[0]['undo']['latest']
    redo(h, 'admin', listed[0]['undo'])
    assert in_force(h, 'display') == 43


def migration_0140(db):
    """The migration's own statement that keeps what a department had as its first scoring version."""
    path, = Path(__file__).resolve().parents[1].glob('migrations/versions/0140_*.py')
    spec = importlib.util.spec_from_file_location('migration_0140', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class Filled(Exception):
        pass

    class Op:
        def create_table(self, *_, **__): pass
        def create_index(self, *_, **__): pass

        def execute(self, statement):
            assert statement.startswith('INSERT INTO score_settings_versions')
            db.execute(text(statement))
            raise Filled
    module.op = Op()
    with pytest.raises(Filled):
        module.upgrade()


def test_the_first_scoring_version_of_an_older_department_can_be_restored(on_each):
    """Migration 0140 kept the options whole, not only the scoring: the way back to them reads the scoring out of them."""
    h = on_each
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.generation_defaults = s.GenerationOptions().model_dump(mode='json')
    save(h, reason='Synthetic save from before', print_min_scale=0.9)  # so the next save has one before it to compare with
    assert not stored(h, m.ScoreSettingsVersion)
    with transaction(h.app.state.engine, write=True) as db:
        migration_0140(db)
    first, = stored(h, m.ScoreSettingsVersion)
    assert 'scoring' in first.definition and 'weights' not in first.definition
    was = me(h)[0]['generation_defaults']['scoring']
    save(h, generation_defaults={'scoring': {'weights': {**was['weights'], 'fairness': 41}}})
    undo = entries(h, section='auto_schedule')[0]['undo']
    assert undo['payload']['version_id'] == first.id and undo['latest']
    redo(h, 'admin', undo)
    assert me(h)[0]['generation_defaults']['scoring'] == was
    assert stored(h, m.ScoreSettingsVersion)[-1].definition == {part: was[part] for part in ('weights', 'strengths')}


def test_the_first_scoring_version_without_one_before_offers_nothing(h):
    """v0.1.0 kept no baseline: its first scoring save has no version before it, and it is what is in force."""
    save(h, reason='Synthetic start', print_min_scale=0.9)
    restorable_saves(h, 'auto_schedule', [44], [datetime(2026, 1, 5, 9, tzinfo=timezone.utc)])
    saved = next(entry for entry in entries(h, section='auto_schedule') if 'scoring.weights.fairness' in said(entry))
    assert said(saved)['scoring.weights.fairness'][1] == 44 and not saved.get('undo') and not saved.get('no_restore')


@pytest.mark.parametrize('limit', [3, 30])
def test_a_switch_turned_forth_and_back_offers_no_way_to_what_is_in_force(on_each, limit):
    """The latest save is taken back. An older one that left exactly what is in force offers nothing, on every page."""
    h = on_each
    ids = synthetic_saves(h, 20, kind='department_display', at=datetime(2026, 1, 5, 9, tzinfo=timezone.utc), step=timedelta(seconds=10))
    listed = [entry for entry in every_page(h, 'names', limit) if entry['changes']]
    offers = [(undo['payload']['version_id'], undo['latest']) if (undo := entry.get('undo')) else None for entry in listed]
    assert offers == [(ids[18], True), *((ids[n], False) if n % 2 == 0 else None for n in range(18, 0, -1))]
    assert not any(entry.get('no_restore') for entry in listed)


def test_the_latest_change_far_below_other_saves_keeps_a_way_back(on_each, monkeypatch):
    """Other pages saved into the same store since, more often than the versions one request looks through. Read from the
    top, the save is taken back. A page that starts at it can not tell, and offers its own version: that changes nothing."""
    h = on_each
    save(h, swap_open_offer_cap=7)
    made = [display(h, whereabouts={'area_share': area, 'max_areas': 2})['version_id'] for area in (41, 42)]
    monkeypatch.setattr(settings_history, 'BATCH', 3)

    def offers():
        """The latest page display save as the first page has it, and as a page that starts at it."""
        top = next(entry for entry in entries(h, section='display') if entry['changes'])
        below = h.get('admin', f"{PATH}?section=display&cursor={on_from({0: top['id']})}")['entries'][0]
        assert below['id'] == top['id']
        return [(entry['undo']['payload']['version_id'], entry['undo']['latest']) for entry in (top, below)]
    assert offers() == [(made[0], True)] * 2
    for step in range(5):
        save(h, print_min_scale=round(.6 + step / 100, 2))
    assert offers() == [(made[0], True), (made[1], False)]
    below = h.get('admin', f"{PATH}?section=display&cursor={on_from({0: entries(h, section='display')[0]['id']})}")['entries'][0]
    redo(h, 'admin', below['undo'])
    assert in_force(h, 'display') == 42


@pytest.mark.parametrize('section,model', [('notifications', m.NotificationPolicyVersion), ('scheduling_groups', m.PlanningSettingsVersion)])
def test_a_latest_version_that_names_none_before_it_offers_no_undo(on_each, section, model):
    """Nothing says what to go back to: no Undo, and the page opens."""
    h, (a, b) = on_each, WAYS[section]
    for value in (a, b, a):
        write(h, section, value)
    last, other = stored(h, model)[-1], stored(h, model)[-2].definition
    with transaction(h.app.state.engine, write=True) as db:
        db.add(model(department_id=h.seed['department_id'], actor_id=h.seed['identities']['admin'], reason=REASON,
                     definition=other, revision=last.revision + 1, previous_id=None))
    latest, older = [entry for entry in entries(h, section=section) if entry['changes']][:2]
    assert not latest.get('undo') and (older['undo']['payload']['version_id'], older['undo']['latest']) == (last.id, False)


def latest_offers(h, section):
    """The latest change of a section, as the first page has it and as a page that starts at it."""
    top = next(entry for entry in entries(h, section=section) if entry['changes'])
    below = h.get('admin', f"{PATH}?section={section}&cursor={on_from({0: top['id']})}")['entries'][0]
    assert below['id'] == top['id']
    return [top.get('undo'), below.get('undo')]


@pytest.mark.parametrize('section', ['names', 'display', 'auto_schedule'])
@pytest.mark.parametrize('minutes,delays', [
    pytest.param([0, 0, 0, 0], [0, 0, 0, 0], id='equal'),
    pytest.param([0, 2, 3, 1], [0, 0, 0, 1], id='back-between'),
    pytest.param([0, 1, 2, 3], [0, 0, 0, -2], id='back-inside'),
    pytest.param([0, 1, 2, 3], [0, 2, 0, 0], id='older-record-near-latest'),
    pytest.param([0, 1, 2, 3], [0, 0, 0, 0], id='ordinary'),
])
def test_only_the_latest_repeated_change_has_undo_on_its_own_page(on_each, section, minutes, delays):
    """The same B -> A twice. The swaps save puts the latest change on page two of the combined history."""
    h, start = on_each, datetime(2026, 1, 5, 9, tzinfo=UTC)
    b, a = ('full', 'short') if section == 'names' else (20, 21)
    ids = restorable_saves(h, section, [b, a, b, a], [start + timedelta(minutes=n) for n in minutes],
                           lag=[timedelta(minutes=n) for n in delays])
    save(h, swap_open_offer_cap=20)
    first = h.get('admin', f'{PATH}?limit=1')
    assert 'swap_open_offer_cap' in said(first['entries'][0]) and first['next_cursor']
    page = h.get('admin', f"{PATH}?limit=1&cursor={first['next_cursor']}")
    latest, = page['entries']
    assert {change['section'] for change in latest['changes']} == {section}
    undo = latest.get('undo')
    assert undo and undo['latest'] and undo['payload']['version_id'] == ids[2]
    assert latest_offers(h, section) == [undo, undo]
    following = h.get('admin', f"{PATH}?limit=1&cursor={page['next_cursor']}")
    middle, = following['entries']
    older, = h.get('admin', f"{PATH}?limit=1&cursor={following['next_cursor']}")['entries']
    assert said(older) == said(latest)
    restore = middle['undo']
    assert not restore['latest'] and restore['payload']['version_id'] in (ids[0], ids[2])
    assert 'undo' not in older and 'no_restore' not in older
    redo(h, 'admin', undo)
    assert in_force(h, section) == b


def test_a_unique_score_change_keeps_undo_below_a_full_batch_of_swaps(on_each, monkeypatch):
    h = on_each
    ids = restorable_saves(h, 'auto_schedule', [20, 21], clock_set_back(2))
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    for cap in (11, 12, 13, 14):
        save(h, swap_open_offer_cap=cap)
    for undo in latest_offers(h, 'auto_schedule'):
        assert undo and undo['latest'] and undo['payload']['version_id'] == ids[0]


def swap_saves(h, count, start):
    """Bulk-write consecutive swap-only snapshots, preserving the department settings at each save."""
    from apps.api.services.common import record
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        rows = []
        for n in range(count):
            department.revision += 1
            department.swap_open_offer_cap = 11 + n % 2
            rows.append({'department_id': department.id, 'actor_id': h.seed['identities']['admin'], 'reason': REASON,
                         'kind': 'department_settings', 'object_id': department.id, 'object_revision': department.revision,
                         'snapshot': json.loads(json.dumps(record(department), default=str)), 'created_at': start + timedelta(minutes=n)})
        db.execute(insert(m.DefinitionHistory), rows)


@pytest.mark.parametrize('section', ['auto_schedule', 'display'])
@pytest.mark.parametrize('count,step', [(50, 1), (101, 0), (151, -1)])
def test_repeated_change_keeps_undo_across_full_pages_of_swaps(on_each, section, count, step):
    h, start = on_each, datetime(2026, 1, 5, 9, tzinfo=UTC)
    ids = restorable_saves(h, section, [20, 21, 20, 21], [start + timedelta(minutes=n * step) for n in range(4)])
    swap_saves(h, count, start + timedelta(hours=1))
    cursor = None
    for offset in range(0, count, 50):
        limit = min(count - offset, 50)
        page = h.get('admin', f'{PATH}?limit={limit}' + (f'&cursor={cursor}' if cursor else ''))
        assert len(page['entries']) == limit
        assert all('swap_open_offer_cap' in said(row) for row in page['entries'])
        cursor = page['next_cursor']
        assert cursor
    page = h.get('admin', f'{PATH}?limit=1&cursor={cursor}')
    latest, = page['entries']
    undo = latest.get('undo')
    assert undo and undo['latest'] and undo['payload']['version_id'] == ids[2]
    assert latest_offers(h, section) == [undo, undo]  # includes the older, id-only cursor format
    middle = h.get('admin', f"{PATH}?limit=1&cursor={page['next_cursor']}")
    older, = entries(h, limit=1, cursor=middle['next_cursor'])
    assert said(older) == said(latest) and 'undo' not in older


def test_score_undo_survives_pages_that_scan_only_unrelated_saves(h, monkeypatch):
    monkeypatch.setattr(settings_history, 'SCAN', 20)
    start = datetime(2026, 1, 5, 9, tzinfo=UTC)
    ids = restorable_saves(h, 'auto_schedule', [20, 21, 20, 21], [start] * 4)
    swap_saves(h, 60, start + timedelta(hours=1))
    cursor = None
    for cap in (13, 14, 15):
        page = h.get('admin', f'{PATH}?section=auto_schedule' + (f'&cursor={cursor}' if cursor else ''))
        cursor = page['next_cursor']
        assert not page['entries'] and cursor
        save(h, swap_open_offer_cap=cap)  # neither consuming nor appending a swap changes the latest score
    latest, middle, older, *_ = entries(h, section='auto_schedule', cursor=cursor)
    assert latest['undo']['latest'] and latest['undo']['payload']['version_id'] == ids[2]
    assert not middle['undo']['latest'] and 'undo' not in older
    # An id alone cannot prove the same transition beyond the scan budget was the latest one.
    jumped, = entries(h, section='auto_schedule', limit=1, cursor=on_from({0: older['id']}))
    assert jumped['id'] == older['id'] and 'undo' not in jumped


def test_score_cursor_cannot_give_undo_to_an_older_repeat_after_a_jump_or_a_new_save(h):
    start = datetime(2026, 1, 5, 9, tzinfo=UTC)
    restorable_saves(h, 'auto_schedule', [20, 21, 20, 21], [start] * 4)
    swap_saves(h, 1, start + timedelta(hours=1))
    cursor = h.get('admin', f'{PATH}?limit=1')['next_cursor']
    latest, _, older = entries(h, cursor=cursor, limit=3)
    assert latest['undo']['latest'] and said(latest) == said(older)
    moved = cursor.replace(latest['id'], older['id'])
    jumped, = entries(h, cursor=moved, limit=1)
    assert jumped['id'] == older['id'] and 'undo' not in jumped
    for weight in (20, 21):
        write(h, 'auto_schedule', weight)
    stale, = entries(h, cursor=cursor, limit=1)
    assert stale['id'] == latest['id'] and 'undo' not in stale


@pytest.mark.parametrize('section', ['display', 'auto_schedule'])
def test_undo_brings_back_what_the_latest_save_found_when_its_value_was_there_before(on_each, section):
    """80, 90, then 70 others; the clock a day back; 85, then 90 again. By the clock the first 90 is the nearer one."""
    h, start = on_each, datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    values = [80, 90, *range(1, 71), 85, 90]
    ids = restorable_saves(h, section, values, [start + timedelta(minutes=n) - timedelta(days=n >= 72) for n in range(74)])
    for undo in latest_offers(h, section):
        assert (undo['payload']['version_id'], undo['latest']) == (ids[72], True)
    redo(h, 'admin', undo)
    assert in_force(h, section) == 85


def test_a_way_back_below_many_other_saves_never_names_what_was_before_an_older_save(on_each):
    """The same, and then the clock is right again and other pages save into the store more often than one look reaches:
    the latest change is taken back to what it found, or its own settings are offered, which changes nothing."""
    h, start = on_each, datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    ids = restorable_saves(h, 'display', [80, 90, *range(1, 71), 85, 90], [start + timedelta(minutes=n) - timedelta(days=n >= 72) for n in range(74)])
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        for n in range(55):
            ids.append(str(uuid4()))
            department.display_settings = {**department.display_settings, 'print_min_scale': round(.6 + n % 40 / 100, 2)}
            db.add(m.DisplaySettingsVersion(id=ids[-1], department_id=department.id, actor_id=h.seed['identities']['admin'], reason=REASON,
                                            revision=75 + n, previous_id=ids[-2], definition=department.display_settings,
                                            created_at=start + timedelta(hours=2, minutes=n)))
            db.flush()
    shares = {row.id: row.definition['whereabouts']['area_share'] for row in stored(h, m.DisplaySettingsVersion)}
    for undo in latest_offers(h, 'display'):
        assert shares[undo['payload']['version_id']] == (85 if undo['latest'] else 90)


@pytest.mark.parametrize('section', ['display', 'auto_schedule'])
def test_two_equal_saves_in_a_moment_take_back_the_change_not_each_other(on_each, section):
    """The second save changed nothing. Its version stands nearer to the record of the first than the first one's own."""
    h, start, ms = on_each, datetime(2026, 1, 5, 9, tzinfo=timezone.utc), timedelta(milliseconds=1)
    ids = restorable_saves(h, section, [19, 20, 21, 21], [start, start + timedelta(minutes=1), start + timedelta(minutes=2), start + timedelta(minutes=2) + 4 * ms], lag=[3 * ms] * 4)
    for undo in latest_offers(h, section):
        assert (undo['payload']['version_id'], undo['latest']) == (ids[1], True)


@pytest.mark.parametrize('section', ['display', 'auto_schedule'])
def test_an_older_save_of_the_same_value_offers_no_undo_however_long_it_took(on_each, section):
    """10, 11 and 10 again within a second. The first 10 took so long that the version of the last one stands nearer to
    its record. A page that starts at it still offers nothing: it is not the latest change."""
    h, start, ms = on_each, datetime(2026, 1, 5, 9, tzinfo=timezone.utc), timedelta(milliseconds=1)
    ids = restorable_saves(h, section, [5, 6, 10, 11, 10], [start, start + timedelta(minutes=1), *(start + timedelta(minutes=2) + n * ms for n in (0, 810, 830))],
                           lag=[ms, ms, 800 * ms, ms, ms])
    for limit in (1, 2, 30):
        listed = [entry for entry in every_page(h, section, limit) if entry['changes']]
        offers = [(undo['payload']['version_id'], undo['latest']) if (undo := entry.get('undo')) else None for entry in listed]
        assert offers == [(ids[3], True), (ids[3], False), None, (ids[1], False)], limit


def test_settings_in_force_without_a_version_of_their_own_close_no_history(on_each):
    """No version says how they came: no Undo, and the page opens."""
    from apps.api.services.common import record
    h, start = on_each, datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    restorable_saves(h, 'display', [20, 21, 22], [start + timedelta(minutes=n) for n in range(3)])
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.display_settings = {**department.display_settings, 'whereabouts': {'area_share': 21, 'max_areas': 2}}
        department.revision += 1
        db.add(m.DefinitionHistory(department_id=department.id, actor_id=h.seed['identities']['admin'], reason=REASON, kind='department_display',
                                   object_id=department.id, object_revision=department.revision, created_at=start + timedelta(minutes=5),
                                   snapshot=json.loads(json.dumps(record(department), default=str))))
    assert latest_offers(h, 'display') == [None, None]


@pytest.mark.parametrize('section,model,spoil', [
    ('notifications', m.NotificationPolicyVersion, {'event_defaults': {'synthetic.retired': {'push': 'on', 'email': 'off'}}}),
    ('scheduling_groups', m.PlanningSettingsVersion, {'archive_after_days': 0}),
])
def test_a_version_that_is_not_valid_today_closes_no_history(on_each, section, model, spoil):
    """An older release may have stored what is refused today. Its row says "changed", without values and without a way
    back to it; so does the next one, which has nothing to compare with. Every other row says what it said."""
    h, (a, b) = on_each, WAYS[section]
    for value in (a, b, a):
        write(h, section, value)
    before = [entry for entry in entries(h, section=section) if entry['changes']]
    last, valid = stored(h, model)[-1], stored(h, model)[-2].definition
    with transaction(h.app.state.engine, write=True) as db:
        previous = last.id
        for step, definition in enumerate(({**valid, **spoil}, valid), 1):
            row = model(department_id=h.seed['department_id'], actor_id=h.seed['identities']['admin'], reason=REASON, definition=definition,
                        previous_id=previous, revision=last.revision + step, created_at=last.created_at + timedelta(seconds=step))
            db.add(row)
            db.flush()
            previous = row.id
    after = [entry for entry in entries(h, section=section) if entry['changes']]
    assert [said(entry) for entry in after[:2]] == [{section: 'changed'}] * 2
    assert not after[0].get('undo') and not after[1].get('undo')  # the latest would go back to the one that is not valid
    assert len(before) > 1 and [(entry['id'], entry['changes']) for entry in after[2:]] == [(entry['id'], entry['changes']) for entry in before]
    assert after[2]['undo'] and not after[2]['undo']['latest']  # the last valid one before it can come back
    redo(h, 'admin', after[2]['undo'])
    assert held(h, section) == a
    assert {entry['id'] for entry in after[:2]} <= {entry['id'] for entry in entries(h)}


def test_notification_settings_come_back_by_the_rule_of_a_save(on_each):
    """Email alerts are refused without department email, whether they are saved or brought back."""
    h = on_each
    event = next(row['id'] for row in s.PWA_NOTIFICATION_EVENTS if not row['required'] and row['id'] != s.DUTY_REMINDER_EVENT_ID)

    def email(ready):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).email_settings = s.EmailSettings(smtp_enabled=True,
                sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json') if ready else {}

    def policy(channel, status=200):
        return h.command('admin', 'notification.policy.update', {'department_id': h.seed['department_id'], 'push_enabled': True,
            'event_defaults': {event: {'push': 'inherit', 'email': channel}}, 'reason': REASON},
            revision=h.get('staff', '/api/me/notification-preferences')['policy_revision'], status=status)
    email(True)
    policy('off')
    policy('on')
    policy('off')
    email(False)
    turned_on = [entry for entry in entries(h, section='notifications') if entry['changes']][1]
    saved = policy('on', status=409)
    back = h.command('admin', turned_on['undo']['kind'], {**turned_on['undo']['payload'], 'reason': REASON},
                     turned_on['undo']['target_id'], turned_on['undo']['expected_revision'], status=409)
    assert back['error'] == saved['error'] and back['error']['code'] == 'EMAIL_NOT_CONFIGURED'
    assert stored(h, m.NotificationPolicyVersion)[-1].definition['event_defaults'][event]['email'] == 'off'


@pytest.mark.parametrize('options', [{}, {'search_minutes': 7}, {'mode': 'fill_gaps', 'scoring': {'wish_budget_points': 9}}])
def test_a_score_setting_changes_priorities_and_strengths_only(on_each, options):
    """Saved or brought back: every other stored option is as it was, and one left open stays open."""
    h = on_each
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).generation_defaults = options

    def rest():
        with transaction(h.app.state.engine) as db:
            kept = db.get(m.Department, h.seed['department_id']).generation_defaults
        parts = set(s.ScoreSettingsDefinition.model_fields)
        return ({key: value for key, value in kept.items() if key != 'scoring'},
                {key: value for key, value in kept['scoring'].items() if key not in parts}), kept['scoring']['weights']['fairness']
    expected = {key: value for key, value in options.items() if key != 'scoring'}, options.get('scoring', {})
    usual = s.ScoreSettingsDefinition().model_dump(mode='json')
    done = h.command('admin', 'score.settings', {'definition': {**usual, 'weights': {**usual['weights'], 'fairness': 41}}, 'reason': REASON},
                     h.seed['department_id'], None)
    assert rest() == (expected, 41)
    redo(h, 'admin', done['undo'])
    assert rest() == (expected, usual['weights']['fairness'])
