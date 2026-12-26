"""One settings history: who may read which section, nothing from elsewhere, no secret, and no value it was not told."""
from datetime import date, datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest
from sqlalchemy import insert, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import github_integrations, settings_history
from packages.contracts import schemas as s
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
    monkeypatch.setattr(github_integrations, 'check_repository', lambda repo, token: (True, None))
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
    from sqlalchemy import event
    def count():
        seen = []
        listen = lambda *args: seen.append(args[2])
        event.listen(h.app.state.engine, 'before_cursor_execute', listen)
        try:
            h.get('admin', PATH + '?limit=100')
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', listen)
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


def synthetic_saves(h, count, *, kind, at, step=timedelta(0)):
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
            style = {**(department.display_settings or {}), 'names_default': 'short' if index % 2 else 'full'}
            versions.append({**common, 'id': ids[index], 'revision': index + 1, 'definition': style, 'created_at': moment,
                             'previous_id': ids[index - 1] if index else None})
            rows.append({**common, 'id': str(uuid4()), 'kind': kind, 'object_id': department.id, 'object_revision': index + 1,
                         'snapshot': {**snapshot, 'swap_open_offer_cap': index + 1, 'display_settings': style}, 'created_at': moment + step / 2})
        if kind == 'department_display':
            db.execute(insert(m.DisplaySettingsVersion), versions)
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


@pytest.mark.parametrize('section', ['display', 'auto_schedule'])
@pytest.mark.parametrize('clock_back', [False, True])
def test_latest_undo_survives_a_page_boundary_when_save_times_are_equal_or_go_back(h, section, clock_back):
    """A, B, A keeps the latest Undo when its page starts at that row, with equal or backward save times."""
    if section == 'display':
        display(h, names_default='short')
        display(h, names_default='full')
        display(h, names_default='short')
        history_kind, version_model = 'department_display', m.DisplaySettingsVersion
    else:
        weights = s.GenerationOptions().model_dump(mode='json')['scoring']['weights']
        for fairness in (10, 20, 10):
            save(h, generation_defaults={'scoring': {'weights': {**weights, 'fairness': fairness}}})
        history_kind, version_model = 'department_settings', m.ScoreSettingsVersion
    moment = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    with transaction(h.app.state.engine, write=True) as db:
        histories = list(db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.department_id == h.seed['department_id'], m.DefinitionHistory.kind == history_kind
        ).order_by(m.DefinitionHistory.object_revision.desc()).limit(3)))
        versions = list(db.scalars(select(version_model).where(
            version_model.department_id == h.seed['department_id']
        ).order_by(version_model.revision.desc()).limit(3)))
        for index, row in enumerate((*histories, *versions)):
            row.created_at = moment - timedelta(hours=1) if clock_back and index in (0, 3) else moment
    top = entries(h, section=section)[0]
    later = h.get('admin', f'{PATH}?section={section}&cursor={on_from({0: top["id"]})}')['entries'][0]
    assert later['id'] == top['id'] and top['undo']['latest'] and later['undo']['latest']


def test_a_display_save_far_below_other_display_versions_offers_undo_or_explains_why(h, monkeypatch):
    """A page never leaves a distant display save silent when unrelated display versions fill the bounded scan."""
    monkeypatch.setattr(settings_history, 'BATCH', 3)
    monkeypatch.setattr(settings_history, 'SCAN', 5)
    display(h, names_default='short')
    for step in range(8):
        save(h, print_min_scale=round(.6 + step / 100, 2))
    listed = entries(h, section='names')
    assert listed and (listed[0].get('undo') or listed[0].get('no_restore'))


def test_a_page_reads_only_the_display_versions_it_needs_however_many_there_are(on_each):
    from sqlalchemy import event
    h = on_each
    count = 4000
    ids = synthetic_saves(h, count, kind='department_display', at=datetime(2026, 1, 5, 9, tzinfo=timezone.utc), step=timedelta(seconds=10))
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
    from sqlalchemy import event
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
        event.listen(engine, 'before_cursor_execute', listen)
        try:
            page = h.get('admin', f'{PATH}?section=branding&limit=3' + (f'&cursor={cursor}' if cursor else ''))
        finally:
            event.remove(engine, 'before_cursor_execute', listen)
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


HISTORY_TABLES = ('definition_history', 'notification_policy_versions', 'planning_settings_versions')


def history_rows_read(engine, ask):
    """(the answer, rows PostgreSQL read from each history table, the scans that read them), from its own plans."""
    from sqlalchemy import event
    read, scans = dict.fromkeys(HISTORY_TABLES, 0), []

    def walk(node):
        table = node.get('Relation Name')
        if table in read:
            rows = sum(node.get(key, 0) for key in ('Actual Rows', 'Rows Removed by Filter', 'Rows Removed by Index Recheck'))
            read[table] += rows * node['Actual Loops']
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
              'kinds': [*settings_history.DEPARTMENT_KINDS], 'policy': json.dumps(s.NotificationPolicy().model_dump(mode='json'))}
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
        with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as db:
            for table in HISTORY_TABLES:
                db.execute(text('ANALYZE ' + table))
            def on(n):
                """Every table goes on from its save number n."""
                kept = {kind: ident for kind, ident in db.execute(text('SELECT kind, id FROM definition_history WHERE object_revision = :n'), {'n': n})}
                own = next(ident for kind, ident in kept.items() if kind in settings_history.DEPARTMENT_KINDS)
                policy, planning = (db.scalar(text(f'SELECT id FROM {table} WHERE revision = :n'), {'n': n}) for table, *_ in versions)
                return on_from({0: own, 1: kept['organisation_settings'], 2: policy, 3: planning, 4: kept['application_branding']})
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
