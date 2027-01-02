"""In-memory closure checks at the platform write, projection and exit boundaries."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from apps.api import auth, models as m
from apps.api.errors import Problem
from apps.api.services import platform_organisations as platform
from packages.contracts import schemas as s

MOMENT = datetime(2026, 10, 4, tzinfo=UTC)


@pytest.mark.parametrize('paused', [False, True])
def test_state_change_checks_fresh_locked_organisation_before_department_or_billing(monkeypatch, paused):
    db = Mock()
    row = m.Organisation(id=m.uid(), name='Synthetic closed', closed_at=MOMENT,
                         paused_at=None if paused else MOMENT, paused_reason='Private pause')
    db.scalar.side_effect = [row, m.Department(id=m.uid(), organisation_id=row.id)]
    db.scalars.return_value = []
    resume = Mock()
    monkeypatch.setattr(platform.billing, 'resume', resume)
    with pytest.raises(Problem) as refused:
        platform.change_state(db, m.uid(), row.id, paused, 'Synthetic reason', m.uid())
    assert (refused.value.status, refused.value.code) == (409, 'ORGANISATION_CLOSED')
    db.scalar.assert_called_once()
    locked = db.scalar.call_args.args[0]
    sql = str(locked.compile(dialect=postgresql.dialect()))
    assert 'FOR UPDATE' in sql and 'paused_reason' not in sql
    assert locked.get_execution_options()['populate_existing'] is True
    resume.assert_not_called()
    db.add.assert_not_called()
    assert row.closed_at == MOMENT and row.paused_reason == 'Private pause'


@pytest.mark.parametrize('closed,paused', [(True, True), (True, False), (False, True), (False, False)])
def test_platform_status_requires_explicit_closure_even_on_a_change_receipt(closed, paused):
    row = m.Organisation(id=m.uid(), name='Synthetic organisation', timezone='UTC', week_start=0,
                         created_at=MOMENT, closed_at=MOMENT if closed else None,
                         closed_reason='Private closure' if closed else None, paused_at=MOMENT if paused else None,
                         paused_reason='Private pause' if paused else None)
    db = MagicMock(info={})
    result = platform._changed(db, SimpleNamespace(organisation_id=row.id), row)['organisation'].model_dump()
    assert result['closed'] is closed
    assert result['paused_reason'] is None
    assert 'closed_at' not in result and 'closed_reason' not in result
    if closed:
        assert result['first_admin'] is None
    del result['closed']
    with pytest.raises(ValidationError) as missing:
        s.PlatformOrganisation.model_validate(result)
    assert [error['loc'] for error in missing.value.errors()] == [('closed',)]


def test_closed_detail_cannot_offer_a_new_department_even_to_a_former_home_operator(monkeypatch):
    row = m.Organisation(id=m.uid(), name='Synthetic home', timezone='UTC', week_start=0, created_at=MOMENT,
                         closed_at=MOMENT, pause_billed=False)
    actor = SimpleNamespace(organisation_id=row.id, permits=lambda *_: True)
    db = MagicMock()
    db.scalar.return_value = row
    settings = SimpleNamespace(environment='test', deployment='test')
    choices = Mock(return_value=[])
    monkeypatch.setattr(platform, 'possible_first_admins', choices)
    assert platform.detail(db, actor, row.id, settings)['department_admins'] is None
    choices.assert_not_called()
    row.closed_at = None
    assert platform.detail(db, actor, row.id, settings)['department_admins'] == []
    choices.assert_called_once()


@pytest.mark.parametrize('loss', ['revoked', 'expired'])
@pytest.mark.parametrize('paused_at', [None, MOMENT])
def test_closed_signout_reaches_the_revocation_fallback_without_a_live_role(monkeypatch, loss, paused_at):
    department = m.Department(id=m.uid(), organisation_id=m.uid())
    identity = m.Identity(id=m.uid(), disabled=False)
    session = m.Session(id=m.uid(), department_id=department.id, identity_id=identity.id, revoked=False,
                        csrf_hash=auth.digest('csrf'), created_at=MOMENT, expires_at=MOMENT + timedelta(hours=1))
    binding = m.RoleBinding(department_id=department.id, identity_id=identity.id, role='admin',
                            starts_on=MOMENT.date() - timedelta(days=1), revoked=False)
    row = SimpleNamespace(Session=session, Department=department, Identity=identity, last_active_at=None,
                          closed_at=None, paused_at=paused_at)
    db = Mock(info={})
    db.execute.return_value.first.return_value = row
    db.execute.return_value.all.return_value = [(binding, None)]
    monkeypatch.setattr(auth, '_session_lookup', lambda *_: object())
    monkeypatch.setattr(auth, 'now', lambda: MOMENT)
    monkeypatch.setattr(auth, '_local_today', lambda *_: MOMENT.date())
    settings = SimpleNamespace(session_idle_minutes=30, session_hours=1, publish_test_people_only=False)

    def authorize(csrf='csrf'):
        return auth._authorize_session(db, 'token', csrf, True, settings, paused_too=True)[0]

    assert authorize().session_id == session.id
    binding.revoked = loss == 'revoked'
    binding.ends_on = MOMENT.date() if loss == 'expired' else None
    with pytest.raises(Problem) as forbidden:
        authorize()
    assert (forbidden.value.status, forbidden.value.code) == (403, 'FORBIDDEN')
    row.closed_at = MOMENT
    with pytest.raises(Problem) as invalid:
        authorize('wrong')
    assert (invalid.value.status, invalid.value.code) == (403, 'CSRF_FAILED')
    with pytest.raises(Problem) as closed:
        authorize()
    assert (closed.value.status, closed.value.code) == (401, 'ORGANISATION_CLOSED')
    assert not session.revoked


def test_closed_signout_can_only_revoke_the_presented_session(monkeypatch):
    session = m.Session(id=m.uid(), csrf_hash=auth.digest('synthetic-csrf'), revision=1, revoked=False)
    db = Mock()
    monkeypatch.setattr(auth, '_session_lookup', lambda *_: object())
    db.execute.return_value.first.return_value = SimpleNamespace(Session=session, closed_at=MOMENT)
    assert auth.ended_session(db, 'synthetic', 'synthetic-csrf', m.uid()) is None
    assert auth.ended_session(db, 'synthetic', 'synthetic-csrf', support_only=True) is None
    with pytest.raises(Problem) as invalid:
        auth.ended_session(db, 'synthetic', 'wrong', session.id)
    assert invalid.value.code == 'CSRF_FAILED' and not session.revoked
    assert auth.ended_session(db, 'synthetic', 'synthetic-csrf', session.id) is session
    assert session.revoked and session.revision == 2
