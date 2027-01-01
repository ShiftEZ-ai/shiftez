"""The organisation's own settings: who may change them, what they do, how they go back, and that each organisation has its own."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, event, insert, select, update
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services.access import SWAP_AUTOMATION_ISSUER, live_role_holder
from apps.api.services.independence import today
from apps.api.services.organisation_settings import change, effective, overview
from packages.contracts import schemas as s
from scripts.system_command import MAINTENANCE_ISSUER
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


def test_effective_settings_reuses_the_sparse_row_within_a_read_transaction(h):
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith('SELECT'):
            statements.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', capture)
    try:
        with transaction(h.app.state.engine) as db:
            first = effective(db, h.seed['organisation_id'])
            second = effective(db, h.seed['organisation_id'])
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', capture)

    assert first == second
    assert len(statements) == 1


def _org_admin_actor(h):
    return Actor(
        identity_id=h.seed['identities']['admin'],
        department_id=h.seed['department_id'],
        organisation_id=h.seed['organisation_id'],
        display_name='Synthetic Admin',
        roles=frozenset({'admin', s.INSTALLATION_ADMIN_ROLE}),
        person_id=None,
        session_id='synthetic-session',
    )


def test_effective_settings_isolates_cached_copies_from_caller_mutation(h):
    grant_branding_editor(h)
    save(h, settings={'invitation_email_domains': ['example.org'], 'invitation_days': 7})
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith('SELECT'):
            statements.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', capture)
    try:
        with transaction(h.app.state.engine) as db:
            first = effective(db, h.seed['organisation_id'])
            first.invitation_email_domains.append('mutated.example')
            first.invitation_days = 1

            second = effective(db, h.seed['organisation_id'])
            assert second is not first
            assert second.invitation_email_domains == ['example.org']
            assert second.invitation_days == 7
            second.invitation_email_domains.append('mutated-again.example')

            third = effective(db, h.seed['organisation_id'])
            assert third.invitation_email_domains == ['example.org']
            assert third.invitation_days == 7
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', capture)

    assert len(statements) == 1


def test_effective_settings_clears_cache_on_savepoint_rollback(h):
    grant_branding_editor(h)
    org_id = h.seed['organisation_id']
    default_days = s.OrganisationSettings().invitation_days
    actor = _org_admin_actor(h)

    with transaction(h.app.state.engine, write=True) as db:
        assert effective(db, org_id).invitation_days == default_days

        org = db.get(m.Organisation, org_id)
        savepoint = db.begin_nested()
        change(db, actor, SimpleNamespace(
            target_id=org_id,
            expected_revision=org.revision,
            payload={'settings': {'invitation_days': 11}, 'reason': REASON},
        ))
        assert effective(db, org_id).invitation_days == 11
        savepoint.rollback()
        assert effective(db, org_id).invitation_days == default_days

        direct_savepoint = db.begin_nested()
        db.add(m.OrganisationSettings(organisation_id=org_id, values={'invitation_days': 12}))
        db.flush()
        assert effective(db, org_id).invitation_days == 12
        direct_savepoint.rollback()
        assert effective(db, org_id).invitation_days == default_days

        row = m.OrganisationSettings(organisation_id=org_id, values={'invitation_days': 6})
        db.add(row)
        db.flush()
        assert effective(db, org_id).invitation_days == 6
        core_savepoint = db.begin_nested()
        table = m.OrganisationSettings.__table__
        db.execute(update(table).where(table.c.organisation_id == org_id).values(values={'invitation_days': 13}))
        assert effective(db, org_id).invitation_days == 13
        core_savepoint.rollback()
        assert effective(db, org_id).invitation_days == 6


def test_effective_settings_clears_cache_across_session_commit_and_rollback(h):
    grant_branding_editor(h)
    org_id = h.seed['organisation_id']
    default_days = s.OrganisationSettings().invitation_days

    with Session(h.app.state.engine, expire_on_commit=False) as session:
        assert effective(session, org_id).invitation_days == default_days
        session.commit()

        save(h, settings={'invitation_days': 9})
        assert effective(session, org_id).invitation_days == 9
        session.rollback()

        save(h, settings={'invitation_days': 14})
        assert effective(session, org_id).invitation_days == 14


def test_effective_settings_clears_cache_on_direct_orm_flush_and_core_dml(h):
    org_id = h.seed['organisation_id']
    default_days = s.OrganisationSettings().invitation_days
    table = m.OrganisationSettings.__table__

    with transaction(h.app.state.engine, write=True) as db:
        assert effective(db, org_id).invitation_days == default_days

        row = m.OrganisationSettings(organisation_id=org_id, values={'invitation_days': 8})
        db.add(row)
        db.flush()
        assert effective(db, org_id).invitation_days == 8

        row.values = {'invitation_days': 10}
        db.flush()
        assert effective(db, org_id).invitation_days == 10

        db.execute(update(table).where(table.c.organisation_id == org_id).values(values={'invitation_days': 15}))
        assert effective(db, org_id).invitation_days == 15

        db.execute(update(m.OrganisationSettings).where(m.OrganisationSettings.organisation_id == org_id)
                   .values(values={'invitation_days': 17}))
        assert effective(db, org_id).invitation_days == 17

        db.execute(delete(table).where(table.c.organisation_id == org_id))
        assert effective(db, org_id).invitation_days == default_days

        db.execute(insert(table).values(id=m.uid(), organisation_id=org_id, values={'invitation_days': 19}))
        assert effective(db, org_id).invitation_days == 19


def test_overview_live_admins_match_live_role_holder_rules(h):
    grant_branding_editor(h)
    department_id = h.seed['department_id']
    actor = _org_admin_actor(h)

    with transaction(h.app.state.engine, write=True) as db:
        current_day = today(db, department_id)
        yesterday = current_day - timedelta(days=1)
        tomorrow = current_day + timedelta(days=1)

        def add_admin(subject, display_name, *, issuer='local-development', disabled=False,
                      starts_on=yesterday, ends_on=None, revoked=False, managed=False, accepted=False):
            identity = m.Identity(issuer=issuer, subject=subject, display_name=display_name, disabled=disabled)
            db.add(identity)
            db.flush()
            if managed:
                db.add(m.Account(
                    identity_id=identity.id,
                    username=subject,
                    email=f'{subject}@example.org',
                    accepted_at=m.now() if accepted else None,
                ))
            db.add(m.RoleBinding(
                identity_id=identity.id,
                department_id=department_id,
                role='admin',
                starts_on=starts_on,
                ends_on=ends_on,
                revoked=revoked,
            ))

        add_admin('live-unmanaged-admin', 'Alpha Live Admin')
        add_admin('live-managed-admin', 'Beta Accepted Managed Admin', managed=True, accepted=True)
        add_admin('pending-managed-admin', 'Gamma Pending Managed Admin', managed=True, accepted=False)
        add_admin('disabled-admin', 'Delta Disabled Admin', disabled=True)
        add_admin('swap-system-admin', 'Epsilon Swap Bot Admin', issuer=SWAP_AUTOMATION_ISSUER)
        add_admin('maint-system-admin', 'Zeta Maintenance Admin', issuer=MAINTENANCE_ISSUER)
        add_admin('future-admin', 'Eta Future Admin', starts_on=tomorrow)
        add_admin('ended-today-admin', 'Theta Ended Today Admin', starts_on=yesterday, ends_on=current_day)
        add_admin('ended-past-admin', 'Iota Ended Past Admin',
                  starts_on=current_day - timedelta(days=5), ends_on=yesterday)
        add_admin('revoked-admin', 'Kappa Revoked Admin', revoked=True)
        db.flush()

        result = overview(db, actor)
        own = next(row for row in result['departments'] if row['id'] == department_id)

        expected_admins = {}
        for binding, name in db.execute(
            select(m.RoleBinding, m.Identity.display_name)
            .join(m.Identity, m.Identity.id == m.RoleBinding.identity_id)
            .where(m.RoleBinding.department_id == department_id, m.RoleBinding.role == 'admin',
                   m.RoleBinding.revoked.is_(False))
            .order_by(m.Identity.display_name)
        ):
            if live_role_holder(db, binding, current_day):
                expected_admins[binding.identity_id] = name

    assert own['admins'] == list(expected_admins.values())
    assert 'Alpha Live Admin' in own['admins']
    assert 'Beta Accepted Managed Admin' in own['admins']
    for excluded in (
        'Gamma Pending Managed Admin',
        'Delta Disabled Admin',
        'Epsilon Swap Bot Admin',
        'Zeta Maintenance Admin',
        'Eta Future Admin',
        'Theta Ended Today Admin',
        'Iota Ended Past Admin',
        'Kappa Revoked Admin',
    ):
        assert excluded not in own['admins']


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


WINDOW = 'open_window_min_mode'
EAGER = 'eager_proportional_pacing'
CARRY = s.DEFAULT_OPEN_WINDOW_MIN_MODE


def test_quota_settings_are_sparse_audited_and_isolated(tenants):  # noqa: F811
    from .test_staff_wishes import department_settings

    h, owner, other, sibling = tenants
    org = organisation(h)
    dept_id = h.seed['department_id']
    payload = {**department_settings(h), WINDOW: CARRY}
    save(h, settings={WINDOW: EAGER}, status=403)
    h.command('staff', 'department.settings', payload, dept_id, org['revision'], status=403)
    grant_branding_editor(h)
    for target in (sibling['id'], other['department_id']):
        h.command('admin', 'department.settings', payload, target, org['revision'], status=404)
    h.command('admin', 'organisation.settings', {'reason': REASON, 'settings': {WINDOW: EAGER}},
              other['organisation_id'], org['revision'], status=404)
    with transaction(owner) as db:
        foreign_revision = db.get(m.Organisation, other['organisation_id']).input_revision
    # The first history entry need not have a predecessor. Establish one at each level.
    save(h, settings={'invitation_days': 6})
    from .test_settings_history import save as department_save
    department_save(h, print_min_scale=.8)
    before = organisation(h)
    changed = save(h, settings={WINDOW: EAGER})
    assert changed['organisation']['input_revision'] == before['input_revision'] + 1
    assert changed['previous'] == {'settings': {WINDOW: None}}
    assert save(h, settings={WINDOW: EAGER})['organisation'] == changed['organisation']
    assert h.get('admin', '/api/organisation')['settings'][WINDOW] == EAGER
    assert save(h, settings={'invitation_days': 8})['organisation']['input_revision'] == before['input_revision'] + 1
    saved = department_save(h, open_window_min_mode=CARRY)
    assert saved['previous'][WINDOW] is None
    assert saved['organisation']['input_revision'] == before['input_revision'] + 2
    assert department_save(h, open_window_min_mode=CARRY)['department'] == saved['department']
    again = department_save(h, print_min_scale=.9)
    assert again['department']['display_settings'][WINDOW] == CARRY
    assert again['organisation']['input_revision'] == before['input_revision'] + 2
    assert stored(h) == {WINDOW: EAGER, 'invitation_days': 8}
    with transaction(owner) as db:
        assert effective(db, other['organisation_id']).open_window_min_mode is None
        assert db.get(m.Organisation, other['organisation_id']).input_revision == foreign_revision
        for target in (sibling['id'], other['department_id']):
            assert WINDOW not in (db.get(m.Department, target).display_settings or {})
        events = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.department_id == dept_id, m.AuditEvent.action.in_(['department.settings', 'organisation.settings'])))
        changes = [(event.action, item['before'], item['after']) for event in events
                   for item in event.detail.get('changes', []) if item['field'] == WINDOW]
        assert sorted(changes) == [('department.settings', None, CARRY), ('organisation.settings', None, EAGER)]
    for section, mode in (('organisation', EAGER), ('department', CARRY)):
        history = h.get('admin', f'/api/settings/history?section={section}')['entries']
        assert [c['now'] for entry in history for c in entry['changes'] if c['field'] == WINDOW] == [mode]
    cleared = department_save(h, open_window_min_mode=None)
    assert cleared['previous'][WINDOW] == CARRY
    assert WINDOW not in cleared['department']['display_settings']
    assert cleared['organisation']['input_revision'] == before['input_revision'] + 3
    assert save(h, **changed['previous'])['organisation']['input_revision'] == before['input_revision'] + 4
    assert stored(h) == {'invitation_days': 8}


@pytest.mark.parametrize('initial', [None, EAGER])
def test_published_quota_defaults_do_not_follow_later_saves(h, initial):
    from .test_settings_history import save as department_save

    grant_branding_editor(h)
    if initial:
        save(h, settings={WINDOW: initial})
        department_save(h, open_window_min_mode=CARRY)
    published = h.shift(h.workspace())['workspace']
    h.publish(published)
    save(h, settings={WINDOW: None if initial else EAGER})
    department_save(h, open_window_min_mode=None if initial else CARRY)
    issued = h.snapshot(published)
    assert issued['organisation'].get(WINDOW) == initial
    assert issued['department'].get(WINDOW) == (CARRY if initial else None)
    current = h.snapshot(h.workspace('Subsequent draft', start='2026-10-11', end='2026-10-18'))
    assert current['organisation'].get(WINDOW) == (None if initial else EAGER)
    assert current['department'].get(WINDOW) == (None if initial else CARRY)


def test_department_quota_override_is_reviewable_before_refresh(h):
    from .test_settings_history import save as department_save

    grant_branding_editor(h)
    draft = h.workspace()
    save(h, settings={WINDOW: EAGER})
    department_save(h, open_window_min_mode=CARRY)
    data = h.snapshot(draft)
    assert data['organisation'][WINDOW] == EAGER and WINDOW not in data['department']
    preview = h.get('coordinator', f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [entry] = [change for change in preview['changes'] if change['source'] == 'display']
    [field] = [row for row in entry['settings_changes'] if row['field'] == f'display_settings.{WINDOW}']
    assert field['department'] == CARRY and field['baseline'] is None
    assert h.snapshot(h.refresh_draft_baseline(draft))['department'][WINDOW] == CARRY


def test_direct_settings_writes_stamp_only_scheduling_changes(h):
    table = m.OrganisationSettings.__table__
    org_id = h.seed['organisation_id']
    before = organisation(h)['input_revision']
    for statement, delta in (
        (insert(table).values(id=m.uid(), organisation_id=org_id, values={'invitation_days': 6}), 0),
        (update(table).where(table.c.organisation_id == org_id).values(values={WINDOW: EAGER}), 1),
        (update(table).where(table.c.organisation_id == org_id).values(values={WINDOW: EAGER, 'invitation_days': 8}), 1),
        (delete(table).where(table.c.organisation_id == org_id), 2),
    ):
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(statement)
        assert organisation(h)['input_revision'] == before + delta
