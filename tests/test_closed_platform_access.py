"""Retained and empty closed tenants remain visible, but cannot confer authority."""
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from apps.api import auth, models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import auth_configuration, platform_organisations
from scripts import manage

from .closed_organisation_support import CLOSED_REASON, PAUSE_REASON, mark_closed, seed_closed_organisations
from .governance_support import identity
from .test_billing_invoices import payment
from .test_platform_organisations import (  # noqa: F401 (fixtures)
    PATH, REASON, harbour, listed, owner_engine, platform, post, refusal, runtime, value,
)
from .test_support_access import OURS, ask, code, decide, enter, inside  # noqa: F401 (fixture)


def test_closed_list_detail_and_history_agree_without_exposing_retained_authority(platform):
    h = platform
    retained, empty = seed_closed_organisations(h)
    rows = listed(h)
    live = rows[h.seed['organisation_id']]
    assert live['closed'] is False and live['own'] and live['sign_ins'] > 0
    for organisation, departments in ((retained, 2), (empty, 0)):
        row = rows[organisation]
        detail = h.get('operator', f'{PATH}/{organisation}')
        assert detail['organisation'] == row and detail['department_admins'] is None
        assert row['departments'] == departments and row['closed'] is True
        assert (row['sign_ins'], row['last_sign_in_at'], row['first_admin']) == (0, None, None)
        assert row['paused_reason'] is None and 'closed_reason' not in row and 'closed_at' not in row
        assert CLOSED_REASON not in str(detail) and PAUSE_REASON not in str(detail)
        assert [event['action'] for event in detail['events']] == (['organisation.create'] if departments else [])
        assert all(event['actor'] is None and event['reason'] is None for event in detail['events'])
        assert h.client('staff').get(f'{PATH}/{organisation}').status_code == 403
    assert not h.get('operator', f'{PATH}/{empty}/support')['grants']


def test_closed_support_can_only_be_ended_or_withdrawn_by_its_requester(platform, owner_engine):
    h = platform
    organisation, empty = seed_closed_organisations(h)
    path = f'/{organisation}/support'
    operator = h.client('operator')
    token = operator.cookies['rota_session']
    grants = h.get('operator', PATH + path)['grants']
    assert sorted(row['state'] for row in grants) == ['active', 'pending']
    identity(h, 'other_operator', ['operator'])
    for grant in grants:
        assert grant['mine'] and all(grant[key] is None for key in ('reason', 'requested_by', 'decided_by'))
        target = f"{path}/{grant['id']}"
        assert refusal(h, target + '/end', role='other_operator', status=404) == 'NOT_FOUND'
        assert refusal(h, f"/{empty}/support/{grant['id']}/end", status=404) == 'NOT_FOUND'
        if grant['state'] == 'active':
            assert code(operator.post(PATH + target + '/open'), 409) == 'ORGANISATION_CLOSED'
            assert operator.cookies['rota_session'] == token
            assert h.get('operator', '/api/me')['organisation']['id'] == h.seed['organisation_id']
        ended = post(h, target + '/end')['grants'][0]
        assert ended['state'] == 'ended' and ended['id'] == grant['id']
        assert all(ended[key] is None for key in ('reason', 'requested_by', 'decided_by'))
    with transaction(owner_engine) as db:
        ids = {grant['id'] for grant in grants}
        assert set(db.scalars(select(m.AuditEvent.target_id).where(
            m.AuditEvent.action == 'support.end', m.AuditEvent.organisation_id == organisation,
            m.AuditEvent.actor_id == h.seed['identities']['operator']))) == ids
        assert db.scalar(select(m.Session.id).where(m.Session.support_grant_id.in_(ids))) is None


@pytest.mark.parametrize('paused', [True, False])
def test_no_closed_write_can_replace_an_invite_resume_bill_or_request_support(platform, owner_engine, paused):
    h, request = platform, value()
    organisation = request['id']
    first = post(h, body=request)
    assert first['organisation']['closed'] is False and first['one_time_link']
    base = f'/{organisation}'
    department = h.get('operator', PATH + base + '/support')['departments'][0]['id']
    assert post(h, base + '/invitation')['one_time_link']
    with transaction(owner_engine, write=True) as db:
        mark_closed(db, organisation, paused=paused)
        empty = m.Organisation(name='No departments (test)', closed_at=m.now(), paused_at=m.now() if paused else None)
        db.add(empty)
        db.flush()
        empty_id = empty.id

    def stored():
        with transaction(owner_engine) as db:
            return [db.execute(stmt).all() for stmt in (
                select(m.Organisation.id, m.Organisation.closed_at, m.Organisation.paused_at,
                       m.Organisation.paused_reason, m.Organisation.pause_billed).order_by(m.Organisation.id),
                select(m.AccountLink.id, m.AccountLink.revoked_at).order_by(m.AccountLink.id),
                select(m.SupportGrant.id), select(m.BillingPayment.id),
                select(m.AuditEvent.id).where(m.AuditEvent.department_id == department,
                    m.AuditEvent.outcome.is_distinct_from('denied')).order_by(m.AuditEvent.id),
            )]

    before = stored()
    again = post(h, body=request)
    assert again['organisation']['closed'] and again['one_time_link'] is None
    assert again['organisation']['first_admin'] is None and again['organisation']['paused_reason'] is None
    for target in (organisation, empty_id):
        for action, body in (
            ('pause', None), ('reactivate', None), ('invitation', None),
            ('payments', payment(h, 100, organisation=target)),
            ('support', {'department_id': department, 'reason': REASON, 'hours': 1}),
        ):
            assert refusal(h, f'/{target}/{action}', body, status=409) == 'ORGANISATION_CLOSED'
        with pytest.raises(Problem) as refused:
            manage.reactivate_organisation(h.settings.database_url, target, REASON)
        assert refused.value.code == 'ORGANISATION_CLOSED'
    assert stored() == before
    assert h.get('operator', '/api/me')['organisation']['id'] == h.seed['organisation_id']


def test_locked_writer_refreshes_an_already_loaded_organisation(h):
    org = h.seed['organisation_id']
    with transaction(h.app.state.engine, write=True) as db:
        stale = db.get(m.Organisation, org)
        db.execute(update(m.Organisation).where(m.Organisation.id == org).values(
            closed_at=m.now()).execution_options(synchronize_session=False))
        assert stale.closed_at is None
        with pytest.raises(Problem) as refused:
            platform_organisations.change_state(db, h.seed['identities']['operator'], org, True, REASON, m.uid())
        assert refused.value.code == 'ORGANISATION_CLOSED'
        assert stale.closed_at is not None and stale.paused_at is None


def test_paused_is_still_reversible_and_keeps_its_existing_support_rules(harbour):
    h, org, admin = harbour
    grant = decide(admin, ask(h, org))
    paused = post(h, f'/{org}/pause')['organisation']
    assert not paused['closed'] and paused['paused_at']
    assert code(h.client('operator').post(f"{PATH}/{org}/support/{grant['id']}/open"), 409) == 'ORGANISATION_STATE'
    assert not post(h, f'/{org}/reactivate')['organisation']['closed']
    assert enter(h, org, grant).post(OURS + '/leave').status_code == 200


@pytest.mark.parametrize('closed_home', [True, False])
@pytest.mark.parametrize('exit_path', [OURS + '/leave', '/auth/logout'])
def test_support_loses_authority_but_can_revoke_on_either_side_of_closure(inside, owner_engine, closed_home, exit_path):
    h, destination, _, grant, client = inside
    token = client.cookies['rota_session']
    with transaction(owner_engine, write=True) as db:
        mark_closed(db, h.seed['organisation_id'] if closed_home else destination)
    denied = 'SUPPORT_ENDED' if closed_home else 'ORGANISATION_CLOSED'
    assert code(client.get('/api/audit'), 401) == denied
    assert code(client.post(exit_path, headers={'x-csrf-token': 'wrong'}), 403) == 'CSRF_FAILED'
    with transaction(owner_engine) as db:
        assert not db.scalar(select(m.Session.revoked).where(m.Session.token_hash == auth.digest(token)))
    response = client.post(exit_path)
    if exit_path == '/auth/logout':
        assert response.json()['signed_out'] and 'rota_session' not in client.cookies
    else:
        assert code(response, 401) == denied
    with transaction(owner_engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == auth.digest(token)))
        assert session.revoked and session.support_grant_id == grant['id']
        assert db.scalar(select(m.Session.id).where(
            m.Session.identity_id == session.identity_id, m.Session.revoked.is_(False))) is None


def test_support_can_return_to_a_separate_live_operator_home(inside, owner_engine):
    h, _, _, _, client = inside
    with transaction(owner_engine, write=True) as db:
        mark_closed(db, h.seed['organisation_id'])
        live = m.Organisation(name='Other operator home (test)')
        db.add(live)
        db.flush()
        department = m.Department(organisation_id=live.id, name='Office (test)')
        db.add(department)
        db.flush()
        db.add(m.RoleBinding(identity_id=h.seed['identities']['operator'], role='operator',
                             department_id=department.id, starts_on=m.now().date() - timedelta(days=1)))
        home = live.id
    assert client.post(OURS + '/leave').status_code == 200
    assert client.get('/api/me').json()['organisation']['id'] == home


@pytest.mark.parametrize('bindings', ['live', 'revoked', 'expired'])
def test_closed_regular_signout_never_restores_authority(harbour, owner_engine, bindings):
    _, org, client = harbour
    token = client.cookies['rota_session']
    me = client.get('/api/me')
    assert me.status_code == 200 and me.json()['organisation']['id'] == org
    session_id = me.headers['x-session-id']
    with transaction(owner_engine, write=True) as db:
        mark_closed(db, org, paused=True)
        session = db.get(m.Session, session_id)
        grants = db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == session.identity_id,
                            m.RoleBinding.department_id == session.department_id)).all()
        assert grants
        for grant in grants:
            if bindings == 'revoked':
                grant.revoked = True
            elif bindings == 'expired':
                grant.ends_on = session.created_at.date() - timedelta(days=1)
                grant.starts_on = grant.ends_on - timedelta(days=1)
    assert code(client.get('/api/me'), 401) == 'ORGANISATION_CLOSED'
    assert code(client.post(OURS + '/leave'), 401) == 'ORGANISATION_CLOSED'
    assert code(client.post('/auth/logout', headers={'x-csrf-token': 'wrong'}), 403) == 'CSRF_FAILED'
    assert code(client.post('/auth/logout', headers={'x-session-id': m.uid()}), 401) == 'ORGANISATION_CLOSED'
    assert client.cookies['rota_session'] == token and client.cookies['rota_csrf'] == client.headers['x-csrf-token']
    with transaction(owner_engine) as db:
        assert db.scalar(select(m.Session.revoked).where(m.Session.token_hash == auth.digest(token))) is False
    response = client.post('/auth/logout', headers={'x-session-id': session_id})
    assert response.status_code == 200 and response.json()['signed_out'] is True
    assert not {'rota_session', 'rota_csrf'} & set(client.cookies)
    with transaction(owner_engine) as db:
        assert db.scalar(select(m.Session.revoked).where(m.Session.token_hash == auth.digest(token))) is True


def test_closed_indefinite_admin_cannot_lend_duration_to_a_live_temporary_admin(harbour, owner_engine):
    h, org, admin = harbour
    identity_id = admin.get('/api/me').json()['identity_id']
    today = m.now().date()
    with transaction(owner_engine, write=True) as db:
        db.execute(update(m.RoleBinding).where(m.RoleBinding.role == 'admin',
                   m.RoleBinding.identity_id != identity_id).values(revoked=True))
        db.add(m.RoleBinding(identity_id=identity_id, department_id=h.seed['department_id'], role='admin',
                             starts_on=today - timedelta(days=1), ends_on=today + timedelta(days=2)))
        db.flush()
        assert auth_configuration.has_break_glass(db, h.settings)
        h.users.write_text('invalid: [', encoding='utf-8')
        assert not auth_configuration.has_break_glass(db, h.settings)
        assert auth_configuration.has_break_glass(db, h.settings, outage_affected=set())
        assert not auth_configuration.has_break_glass(db, h.settings, outage_affected={identity_id})
        mark_closed(db, org)
        db.flush()
        assert auth.admin_departments(auth.active_department_roles(db, identity_id)[0]) == {h.seed['department_id']}
        assert auth_configuration.local_password_admin(db, db.get(m.Identity, identity_id), settings=None)
        assert not auth_configuration.has_break_glass(db, None)
        assert not auth_configuration.has_break_glass(db, h.settings, outage_affected=set())


@pytest.mark.parametrize('scenario', ['retained', 'empty', 'mixed', 'bootstrap', 'live_binding'])
def test_operator_bootstrap_never_redirects_an_unbound_account_to_another_tenant(h, tmp_path, scenario):
    engine = h.app.state.engine
    user = 'synthetic-bootstrap'
    target = identity(h, user, ['admin'] if scenario in {'live_binding', 'retained', 'mixed'} else [])
    with transaction(engine, write=True) as db:
        db.add(m.Account(identity_id=target, username=user, email='bootstrap@example.test', accepted_at=m.now()))
        if scenario == 'bootstrap':
            db.add(m.AuditEvent(actor_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                                action='identity.bind', target_id=target, reason=REASON, detail={}, correlation_id=m.uid()))
        if scenario in {'empty', 'live_binding'}:
            db.add(m.Organisation(name='Empty former tenant', closed_at=m.now()))
        if scenario in {'retained', 'mixed'}:
            mark_closed(db, h.seed['organisation_id'])
        if scenario == 'mixed':
            other = m.Organisation(name='Separate live tenant')
            db.add(other)
            db.flush()
            db.add(m.Department(name='Unrelated department', organisation_id=other.id))
    directory = tmp_path / 'private'
    directory.mkdir(mode=0o700)
    output = directory / 'receipt'

    def stored():
        with transaction(engine) as db:
            return (db.scalars(select(m.RoleBinding.department_id).where(
                        m.RoleBinding.role == 'operator', m.RoleBinding.identity_id == target)).all(),
                    db.scalars(select(m.AuditEvent.id).where(m.AuditEvent.action == 'role.grant',
                                                            m.AuditEvent.target_id == target)).all(),
                    db.scalars(select(m.CommandReceipt.id).order_by(m.CommandReceipt.id)).all(),
                    db.scalars(select(m.AccountLink.id).order_by(m.AccountLink.id)).all())

    def grant():
        return manage.grant_operator(h.settings.database_url, user, REASON, output)

    before = stored()
    if scenario in {'bootstrap', 'live_binding'}:
        assert grant() and output.exists()
        assert not grant()
        departments, events, receipts, links = stored()
        assert departments == [h.seed['department_id']] and len(events) == 1
        assert len(receipts) == len(before[2]) + 1 and links == before[3]
    else:
        if scenario == 'retained':
            with pytest.raises(Problem) as denied:
                grant()
            assert denied.value.code == 'ORGANISATION_CLOSED'
        else:
            with pytest.raises(RuntimeError, match='single organisation'):
                grant()
        assert not list(directory.iterdir())
        assert stored() == before
