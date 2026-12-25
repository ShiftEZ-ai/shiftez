"""The organisation's own settings: who may change them, what they do, how they go back, and that each organisation has its own."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.organisation_settings import effective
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
