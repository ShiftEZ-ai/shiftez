"""In-memory closure checks at the platform write, projection and exit boundaries."""
from datetime import UTC, datetime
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
    assert 'FOR UPDATE' in str(locked.compile(dialect=postgresql.dialect()))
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
    assert 'closed_at' not in result and 'closed_reason' not in result
    if closed:
        assert result['paused_reason'] is None and result['first_admin'] is None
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
