"""The organisation's own settings: who may change them, what they do, how they go back, and that each organisation has its own."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.organisation_settings import effective
from apps.api.services.email_settings import effective as effective_email
from packages.contracts import schemas as s
from .conftest import grant_branding_editor
from .test_accounts import acc  # noqa: F401 (managed sign-ins)
from .test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401 (two organisations and a sibling department)

REASON = 'Synthetic organisation change'


def organisation(h, role='admin'):
    return h.get(role, '/api/me')['organisation']


def save(h, role='admin', status=200, **payload):
    row = organisation(h, role)
    return h.command(role, 'organisation.settings', {'reason': REASON, **payload}, row['id'], row['revision'], status=status)


def stored(h):
    with transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.OrganisationSettings).where(m.OrganisationSettings.organisation_id == h.seed['organisation_id']))
        return row and row.values


def test_only_an_organisation_admin_reads_and_changes_them(h):
    before = organisation(h)
    for role in ('admin', 'coordinator', 'staff'):
        assert save(h, role, status=403, week_start=1)['error']['code'] in {'FORBIDDEN', 'ORGANISATION_ADMIN_REQUIRED'}
        assert h.client(role).get('/api/organisation').status_code == 403
    assert organisation(h) == before
    grant_branding_editor(h)
    assert save(h, week_start=1)['organisation']['week_start'] == 1
    view = h.get('admin', '/api/organisation')
    assert view['settings'] == s.OrganisationSettings().model_dump()
    own = next(row for row in view['departments'] if row['id'] == h.seed['department_id'])
    assert own['admins'] and own['people'] > 0


def test_a_save_changes_only_what_it_names_and_undo_puts_it_back(h):
    grant_branding_editor(h)
    before = organisation(h)
    saved = save(h, organisation_name='Renamed organisation', settings={'invitation_days': 7})
    assert saved['organisation']['name'] == 'Renamed organisation' and saved['organisation']['timezone'] == before['timezone']
    assert 'settings' not in h.get('staff', '/api/me')['organisation']
    assert stored(h) == {'invitation_days': 7}
    entry = h.get('admin', '/api/settings/history?section=organisation')['entries'][0]
    assert entry['reason'] == REASON
    again = save(h, settings={'password_reset_hours': 48})
    entry = h.get('admin', '/api/settings/history?section=organisation')['entries'][0]
    assert [(c['field'], c.get('was'), c['now']) for c in entry['changes']] == [('password_reset_hours', None, 48)]
    save(h, **again['previous'])
    assert stored(h) == {'invitation_days': 7}
    save(h, **{**saved['previous']})
    assert stored(h) == {} and organisation(h)['name'] == before['name']


def test_the_department_page_keeps_the_organisations_other_settings_in_the_history(h):
    grant_branding_editor(h)
    save(h, settings={'invitation_days': 7})
    me = h.get('admin', '/api/me')
    department, row = me['department'], me['organisation']
    h.command('admin', 'department.settings', {'department_name': department['name'], 'department_revision': department['revision'],
        'organisation_name': 'Renamed by the older command', 'timezone': row['timezone'], 'week_start': row['week_start'],
        'reason': REASON}, department['id'], row['revision'])
    entry = h.get('admin', '/api/settings/history?section=organisation')['entries'][0]
    assert [c['field'] for c in entry['changes']] == ['organisation_name']


def test_organisation_email_sender_is_shared_and_department_settings_remain_the_fallback(h):
    grant_branding_editor(h)
    configured = {**s.EmailSettings().model_dump(mode='json'), 'sender_name': 'Synthetic organisation sender'}
    save(h, settings={'email_settings': configured})
    with transaction(h.app.state.engine) as db:
        assert effective_email(db, h.seed['department_id']).sender_name == 'Synthetic organisation sender'
        row = db.scalar(select(m.OrganisationSettings).where(
            m.OrganisationSettings.organisation_id == h.seed['organisation_id']))
        assert row.values['email_settings']['sender_name'] == 'Synthetic organisation sender'
    status = h.get('admin', '/api/email/settings')
    assert status['organisation_configured'] is True
    assert status['value']['sender_name'] == 'Synthetic organisation sender'


def test_settings_that_rotas_do_not_read_leave_them_current(h):
    grant_branding_editor(h)
    before = organisation(h)
    after = save(h, settings={'invitation_days': 7})['organisation']
    assert (after['revision'], after['input_revision']) == (before['revision'] + 1, before['input_revision'])
    unchanged = save(h, week_start=before['week_start'], settings={'invitation_days': 7})['organisation']
    assert unchanged == after


@pytest.mark.parametrize('payload', [
    {'timezone': 'Unknown/Zone'}, {'week_start': 7}, {'settings': {'invitation_days': 0}}, {'settings': {'invitation_days': 31}},
    {'settings': {'invitation_email_domains': ['*.example.org']}}, {'settings': {'min_rest': 1}}, {'settings': {'unknown': None}}])
def test_a_value_out_of_bounds_or_unknown_is_refused(h, payload):
    grant_branding_editor(h)
    save(h, status=422, **payload)
    assert stored(h) is None


def test_another_organisation_or_a_stale_page_is_refused(h):
    grant_branding_editor(h)
    row = organisation(h)
    h.command('admin', 'organisation.settings', {'week_start': 1, 'reason': REASON}, h.seed['department_id'], row['revision'], status=404)
    save(h, week_start=1)
    h.command('admin', 'organisation.settings', {'week_start': 2, 'reason': REASON}, row['id'], row['revision'], status=409)


def invite(h, username, email, status=200):
    return h.command('admin', 'account.invite', {'display_name': 'Synthetic Member', 'email': email, 'username': username,
                                                 'roles': ['staff'], 'reason': REASON}, status=status)


def test_invitations_follow_the_domains_and_lifetimes(acc):  # noqa: F811
    grant_branding_editor(acc)
    invite(acc, 'before', 'someone@elsewhere.example')
    save(acc, settings={'invitation_email_domains': [' Example.ORG '], 'invitation_days': 10})
    assert stored(acc)['invitation_email_domains'] == ['example.org']
    for number, email in enumerate(('a@elsewhere.example', 'a@sub.example.org', 'a@notexample.org')):
        assert invite(acc, f'refused{number}', email, status=409)['error']['code'] == 'INVITATION_DOMAIN'
    link = invite(acc, 'allowed', 'a@EXAMPLE.org')['link']
    with transaction(acc.app.state.engine) as db:
        row = db.get(m.AccountLink, link['id'])
        assert abs(row.expires_at - row.created_at - timedelta(days=10)) < timedelta(minutes=1)


def test_each_organisation_has_its_own(tenants):  # noqa: F811
    h, owner, other, *_ = tenants
    grant_branding_editor(h)
    save(h, settings={'invitation_days': 9})
    with transaction(owner) as db:
        assert effective(db, h.seed['organisation_id']).invitation_days == 9
        assert effective(db, other['organisation_id']).invitation_days == s.OrganisationSettings().invitation_days
    names = {row['id'] for row in h.get('admin', '/api/organisation')['departments']}
    assert h.seed['department_id'] in names and other['department_id'] not in names


def grant(h, department_id, identity_id, role='coordinator', status=200, who='admin'):
    return h.command(who, 'role.grant', {'identity_id': identity_id, 'department_id': department_id, 'role': role,
                     'starts_on': '2020-01-01', 'reason': REASON}, status=status)


def test_members_and_roles_are_managed_across_the_organisations_departments(tenants):  # noqa: F811
    h, owner, other, sibling = tenants
    staff, foreign = h.seed['identities']['staff'], next(iter(other['identities'].values()))
    with transaction(owner, write=True) as db:
        loose = m.Identity(issuer='local-development', subject='synthetic-unplaced', display_name='Synthetic unplaced')
        db.add(loose)
        db.flush()
        unplaced = loose.id
    # A department's own admin reaches no other department and no list of the organisation.
    assert grant(h, sibling['id'], staff, status=404)['error']['code'] == 'NOT_FOUND'
    assert h.client('admin').get('/api/organisation/members').status_code == 403

    grant_branding_editor(h)
    listed = {row['id']: row for row in h.get('admin', '/api/organisation/members')['members']}
    assert staff in listed and not {unplaced, *other['identities'].values()} & set(listed)
    given = grant(h, sibling['id'], staff)['record']
    assert given['department_id'] == sibling['id']
    member = next(row for row in h.get('admin', '/api/organisation/members')['members'] if row['id'] == staff)
    assert (sibling['id'], 'coordinator') in {(role['department_id'], role['role']) for role in member['roles']}
    with transaction(owner) as db:  # the change is on that department's record, not on the admin's own
        assert [row.department_id for row in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'role.grant',
                                                                                 m.AuditEvent.target_id == given['id']))] == [sibling['id']]
        assert [row.department_id for row in db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.object_id == given['id']))] == [sibling['id']]
        lone = db.scalar(select(m.RoleBinding).where(m.RoleBinding.department_id == sibling['id'], m.RoleBinding.role == 'admin'))
        lone_id, lone_revision = lone.id, lone.revision
        outside = db.scalar(select(m.RoleBinding).where(m.RoleBinding.department_id == other['department_id'], m.RoleBinding.role == 'admin'))
        outside_id, outside_revision = outside.id, outside.revision

    # Another organisation, its people and an unplaced sign-in stay out of reach; Developer stays with Developers.
    for department, identity in ((other['department_id'], staff), (sibling['id'], foreign), (sibling['id'], unplaced)):
        assert grant(h, department, identity, status=404)['error']['code'] == 'NOT_FOUND'
    h.command('admin', 'role.revoke', {'reason': REASON}, outside_id, outside_revision, status=404)
    assert grant(h, sibling['id'], staff, 'operator', status=403)['error']['code'] == 'SYSTEM_ROLE_GRANT'
    refused = h.command('admin', 'role.revoke', {'reason': REASON}, lone_id, lone_revision, status=409)
    assert refused['error']['code'] == 'LAST_ADMIN'

    gone = h.command('admin', 'role.revoke', {'reason': REASON}, given['id'], given['revision'])['record']
    back = h.command('admin', 'role.restore', {'reason': REASON}, gone['id'], gone['revision'])['record']
    assert (gone['revoked'], back['revoked'], back['department_id']) == (True, False, sibling['id'])


def test_a_role_in_another_department_leaves_the_sign_in_manageable(acc):  # noqa: F811
    from .test_organisation_isolation import create_sibling_department
    reason = {'reason': REASON}
    sibling = create_sibling_department(acc)
    signins = {name: invite(acc, name, f'{name}@example.org')['record']['id'] for name in ('undone', 'both')}
    grant_branding_editor(acc)
    given = {name: grant(acc, sibling['id'], identity)['record'] for name, identity in signins.items()}
    acc.command('admin', 'role.revoke', reason, given['undone']['id'], given['undone']['revision'])
    with transaction(acc.app.state.engine, write=True) as db:  # a plain admin of the home department from here
        wide = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == acc.seed['identities']['admin'],
                                                     m.RoleBinding.role == s.INSTALLATION_ADMIN_ROLE))
        wide.revoked = True
        wide_id = wide.id

    def manage(name, status=200):
        identity = signins[name]
        acc.command('admin', 'account.resend', reason, identity, status=status)
        acc.command('admin', 'account.end_sessions', reason, identity, status=status)
        with transaction(acc.app.state.engine) as db:
            revision = db.get(m.Identity, identity).revision
        off = acc.command('admin', 'identity.disable', reason, identity, revision, status=status)
        if status == 200:
            acc.command('admin', 'identity.enable', reason, identity, off['record']['revision'])

    manage('undone')  # the role was taken back: the home department's admin manages the sign-in as before
    manage('both', status=403)  # it still holds a role elsewhere: only an admin of the whole organisation does
    with transaction(acc.app.state.engine, write=True) as db:
        db.get(m.RoleBinding, wide_id).revoked = False
        for identity in signins.values():
            db.scalar(select(m.Account).where(m.Account.identity_id == identity)).accepted_at = None
    manage('both')
    with transaction(acc.app.state.engine, write=True) as db:
        for identity in signins.values():
            db.scalar(select(m.Account).where(m.Account.identity_id == identity)).accepted_at = m.now()
    for identity in signins.values():
        acc.command('admin', 'account.reset_link', reason, identity)

    # The only admin of the other department cannot be switched off from here, nor a Developer's link issued.
    with transaction(acc.app.state.engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.department_id == sibling['id'], m.RoleBinding.role == 'admin')).revoked = True
        db.get(m.RoleBinding, given['both']['id']).role = 'admin'
        revision = db.get(m.Identity, signins['both']).revision
    refused = acc.command('admin', 'identity.disable', reason, signins['both'], revision, status=409)
    assert refused['error']['code'] == 'LAST_ADMIN'
    with transaction(acc.app.state.engine, write=True) as db:
        db.get(m.RoleBinding, given['both']['id']).role = 'operator'
        db.add(m.RoleBinding(identity_id=acc.seed['identities']['admin'], department_id=acc.seed['department_id'],
                             role='operator', starts_on=wide_day(db)))
    assert acc.command('admin', 'account.reset_link', reason, signins['both'], status=403)['error']['code'] == 'FORBIDDEN'


def wide_day(db):
    return db.scalar(select(m.RoleBinding.starts_on).where(m.RoleBinding.role == s.INSTALLATION_ADMIN_ROLE).limit(1))


def test_a_setting_of_a_newer_release_is_kept_and_ignored(acc):  # noqa: F811
    grant_branding_editor(acc)
    with transaction(acc.app.state.engine, write=True) as db:
        db.add(m.OrganisationSettings(organisation_id=acc.seed['organisation_id'], values={'from_a_newer_release': 1}))
    invite(acc, 'still', 'still@example.org')
    save(acc, settings={'invitation_days': 7})
    assert stored(acc) == {'from_a_newer_release': 1, 'invitation_days': 7}


def test_a_pending_invitation_outside_the_domains_is_not_sent_again(acc):  # noqa: F811
    grant_branding_editor(acc)
    identity = invite(acc, 'outside', 'outside@elsewhere.example')['record']['id']
    save(acc, settings={'invitation_email_domains': ['example.org']})
    refused = acc.command('admin', 'account.resend', {'reason': REASON}, identity, status=409)
    assert refused['error']['code'] == 'INVITATION_DOMAIN'


def test_the_history_names_only_what_a_save_changed_after_an_older_release(h):
    grant_branding_editor(h)
    save(h, settings={'invitation_days': 7})
    with transaction(h.app.state.engine, write=True) as db:  # as an older release writes it, during a rolling update
        row = db.get(m.Organisation, h.seed['organisation_id'])
        row.revision += 1
        db.add(m.DefinitionHistory(department_id=h.seed['department_id'], kind='organisation_settings', object_id=row.id,
            object_revision=row.revision, actor_id=h.seed['identities']['admin'], reason=REASON,
            snapshot={'name': row.name, 'timezone': row.timezone, 'week_start': row.week_start,
                      'share_people_between_departments': row.share_people_between_departments}))
    save(h, week_start=(organisation(h)['week_start'] + 1) % 7)
    entry = h.get('admin', '/api/settings/history?section=organisation')['entries'][0]
    assert [change['field'] for change in entry['changes']] == ['week_start']


def test_a_save_is_one_audit_event_with_its_values(h):
    grant_branding_editor(h)
    before = organisation(h)
    save(h, organisation_name='Renamed organisation', settings={'password_reset_hours': 48, 'invitation_email_domains': ['example.org']})
    with transaction(h.app.state.engine) as db:
        [event] = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'organisation.settings'))
        assert {row['field']: (row['before'], row['after']) for row in event.detail['changes']} == {
            'name': (before['name'], 'Renamed organisation'), 'password_reset_hours': (24, 48),
            'invitation_email_domains': ([], ['example.org'])}


def test_a_revoked_role_in_another_organisation_keeps_the_sign_in_out_of_reach(tenants):  # noqa: F811
    h, owner, other, *_ = tenants
    staff = h.seed['identities']['staff']
    with transaction(owner, write=True) as db:
        first = db.scalar(select(m.RoleBinding.starts_on).where(m.RoleBinding.identity_id == staff).limit(1))
        db.add(m.RoleBinding(identity_id=staff, department_id=other['department_id'], role='staff', starts_on=first, revoked=True))
        revision = db.get(m.Identity, staff).revision
    for wide in (False, True):
        if wide:
            grant_branding_editor(h)
        refused = h.command('admin', 'identity.disable', {'reason': REASON}, staff, revision, status=404)
        assert refused['error']['code'] == 'NOT_FOUND'
        h.command('admin', 'account.end_sessions', {'reason': REASON}, staff, status=404)
