"""The one way a feature records an audit event, and who finds an event that changes the whole organisation."""
from datetime import UTC, date, datetime
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import audit_log
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE, AUDIT_GROUP_ACTIONS


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def tenant(request):
    return request.getfixturevalue('h' if request.param == 'sqlite' else 'pg')


def actor(h, department_id=None, role='admin'):
    return SimpleNamespace(department_id=department_id or h.seed['department_id'], identity_id=h.seed['identities'][role])


def department(db, organisation_id, name):
    row = m.Department(organisation_id=organisation_id, name=name)
    db.add(row)
    db.flush()
    return row.id


def test_an_event_keeps_only_what_changed_in_the_callers_transaction(h):
    with transaction(h.app.state.engine, write=True) as db:
        event = audit_log.record_event(db, actor(h), 'feature_flag.update', reason='Pilot', target_label='pilot',
            changes={'enabled': (False, True), 'note': ('same', 'same')}, detail={'flag_key': 'pilot'})
        assert event in db.new
    shown = h.get('auditor', '/api/audit?group=organisation')['events'][0]
    assert shown['summary'] == 'changed a feature flag: pilot' and shown['actor_id'] == h.seed['identities']['admin']
    assert shown['detail']['changes'] == [{'field': 'enabled', 'before': False, 'after': True}]
    assert 'enabled: false -> true' in h.client('auditor').get('/api/audit.csv?group=organisation').text


def test_attribution_is_trusted_and_private_even_in_legacy_changes(monkeypatch):
    from apps.api.serialization import record

    saved = []
    db = SimpleNamespace(info={}, add=saved.append)
    operator = SimpleNamespace(organisation_id=m.uid(), department_id=m.uid(), identity_id=m.uid(),
                               support_grant_id=m.uid(), impersonator_id=m.uid())
    attribution = {"support_grant_id": operator.support_grant_id, "impersonator_id": operator.impersonator_id}
    transport = {"request_id": "forged", "trace_id": "forged", "ip_address": "203.0.113.1", "user_agent": "forged"}
    detail = {"revision": 2, "support_grant_id": "forged", "_audit_attribution": {"impersonator_id": "forged"},
              "nested": [{"impersonator_id": "forged", "other": True, **transport}]}
    row = audit_log.record_event(db, operator, "auth.session.rotate", reason="Rotated", detail=detail)
    assert saved == [row]
    assert row.organisation_id == operator.organisation_id
    assert row.impersonator_id == row.actor_id == operator.identity_id != operator.impersonator_id
    assert row.support_grant_id == operator.support_grant_id
    assert row.outcome == "success"
    assert row.detail == record(row)["detail"] == {"revision": 2, "nested": [{"other": True}]}
    assert attribution.keys().isdisjoint(audit_log.public_event(row))
    assert detail["support_grant_id"] == "forged"

    legacy = m.AuditEvent(id=m.uid(), department_id=operator.department_id, actor_id=operator.identity_id,
                          created_at=datetime(2026, 1, 1, tzinfo=UTC), action="auth.session.rotate",
                          detail={**attribution, "_audit_attribution": attribution, **transport, "changes": [
                              {"field": "impersonator_id", "before": None, "after": operator.impersonator_id},
                              {"field": "revision", "before": {"value": 1, **attribution}, "after": {"value": 2}},
                          ]})
    expected = {"changes": [{"field": "revision", "before": {"value": 1}, "after": {"value": 2}}]}
    assert record(legacy)["detail"] == expected
    assert audit_log.values_text(audit_log.export_event(legacy, "Operator")["detail"]) == 'revision: {"value": 1} -> {"value": 2}'
    monkeypatch.setattr(audit_log, "subjects", lambda db, dept, events: events[0].update(summary="Rotated"))
    line, = audit_log.siem_lines(db, operator, [(legacy, "Operator", None, "Rotated")])
    assert json.loads(line)["detail"] == expected
    assert legacy.detail["changes"][1]["before"]["support_grant_id"] == operator.support_grant_id


def test_grant_audit_records_one_scoped_event_per_action_with_trusted_outcomes():
    from apps.api.services.agent_grants import grant_audit

    saved = []
    db = SimpleNamespace(info={"request_id": "synthetic-request", "trace_id": "synthetic-trace"}, add=saved.append)
    grant = m.AgentGrant(id=m.uid(), organisation_id=m.uid(), department_id=m.uid(), identity_id=m.uid(),
                         client_id="https://agent.example.test/client", scopes=["employee.read"])
    admin = m.uid()
    grant_audit(db, grant, "reuse", correlation_id="synthetic-reuse")
    grant_audit(db, grant, "revoke", acted_by=admin, reason="Synthetic revocation")
    reuse, revoked = saved
    assert (reuse.action, reuse.actor_id, reuse.outcome) == ("agent_grant.reuse", grant.identity_id, "failure")
    assert reuse.correlation_id == "synthetic-reuse"
    assert (revoked.action, revoked.actor_id, revoked.outcome) == ("agent_grant.revoke", admin, "success")
    assert revoked.reason == "Synthetic revocation"
    for row in saved:
        assert row.organisation_id == grant.organisation_id and row.department_id == grant.department_id
        assert row.target_id == grant.id and row.target_type == "agent_grant"
        assert row.detail == {"client_id": grant.client_id, "scopes": grant.scopes}
        assert row.request_id == "synthetic-request" and row.trace_id == "synthetic-trace"


def test_support_grant_targets_are_private_but_other_targets_remain_visible():
    from apps.api.serialization import record

    grant_id, other_id = m.uid(), m.uid()
    support = m.AuditEvent(action="support.open", target_id=grant_id, detail={"hours": 2})
    other = m.AuditEvent(action="agent_grant.create", target_id=other_id, detail={"scopes": ["employee.read"]})
    for row, expected in ((support, None), (other, other_id)):
        assert record(row)["target_id"] == expected
        assert record(row, exclude=("detail", "reason"))["target_id"] == expected
        assert audit_log.export_event(row, "Operator")["target_id"] == expected
        assert record(row)["detail"] == row.detail
    assert support.target_id == grant_id


def test_audit_readers_cannot_recover_attribution_by_search_or_export(tenant):
    h = tenant
    operator = actor(h)
    operator.support_grant_id, operator.impersonator_id = m.uid(), m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        row = audit_log.record_event(db, operator, "auth.session.rotate", reason="Synthetic rotation",
                                     detail={"revision": 2, "impersonator_id": operator.impersonator_id})
        assert row.impersonator_id == operator.identity_id and row.support_grant_id == operator.support_grant_id
        assert row.detail == {"revision": 2}
        db.add(m.AuditEvent(
            department_id=operator.department_id, actor_id=operator.identity_id, action="support.open",
            reason="Synthetic legacy support", correlation_id=m.uid(), target_id=operator.support_grant_id,
            detail={"target_label": {"support_grant_id": operator.support_grant_id},
                    "nested": [{"impersonator_id": operator.impersonator_id}]},
        ))
        db.flush()
        event_id = row.id
    client = h.client("auditor")
    for query in ("", "&fold=true"):
        events = h.get("auditor", "/api/audit?q=Synthetic%20rotation" + query)["events"]
        assert [(event["id"], event["detail"]) for event in events] == [(event_id, {"revision": 2})]
    assert h.get("auditor", f"/api/audit/{event_id}")["detail"] == {"revision": 2}
    for private in (operator.support_grant_id, operator.impersonator_id):
        assert h.get("auditor", f"/api/audit?q={private}")["events"] == []
    for suffix in ("csv", "jsonl"):
        response = client.get(f"/api/audit.{suffix}?q=Synthetic")
        assert response.status_code == 200 and "Synthetic rotation" in response.text
        assert "Synthetic legacy support" in response.text
        assert operator.support_grant_id not in response.text
        assert operator.impersonator_id not in response.text


def test_an_unregistered_action_or_a_secret_value_is_never_recorded(h):
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(ValueError, match='Register'):
            audit_log.record_event(db, actor(h), 'invented.action', reason='x')
        for field in ('client_secret', 'password', 'api_key', 'monitor_token', 'password_hash'):
            with pytest.raises(ValueError, match='secret'):
                audit_log.record_event(db, actor(h), 'feature_flag.update', reason='x', changes={field: ('a', 'b')})
        audit_log.change_list({'token_limit_days': (1, 2)})
        assert not db.new


def test_a_command_handler_notes_the_values_its_event_carries(h, monkeypatch):
    from apps.api import commands
    dispatch = commands.dispatch

    def noting(db, *args, **kwargs):
        audit_log.note_changes(db, {'limit': (None, 4)})
        return dispatch(db, *args, **kwargs)
    for name, handler in (('Fictional one', noting), ('Fictional two', dispatch)):
        monkeypatch.setattr(commands, 'dispatch', handler)
        h.command('admin', 'catalogue.create', {'catalogue': 'people', 'value': {'display_name': name}, 'reason': name})
    events = {e['reason']: e for e in h.get('auditor', '/api/audit')['events'] if e['action'] == 'catalogue.create'}
    assert events['Fictional one']['detail']['changes'] == [{'field': 'limit', 'before': None, 'after': 4}]
    assert 'changes' not in events['Fictional two']['detail']  # never carried over to the next command
    with transaction(h.app.state.engine) as db:
        changed = db.get(m.AuditEvent, events['Fictional one']['id'])
        unchanged = db.get(m.AuditEvent, events['Fictional two']['id'])
        assert changed.before_summary == changed.after_summary == {'fields': ['limit']}
        assert unchanged.before_summary is None and unchanged.after_summary is None
        assert changed.impersonator_id is None and changed.support_grant_id is None


def test_organisation_events_are_found_from_every_department_and_no_other_organisation(tenant):
    h = tenant
    with transaction(h.app.state.engine, write=True) as db:
        sibling = department(db, h.seed['organisation_id'], 'Sibling department')
        other = m.Organisation(name='Other organisation', timezone='Etc/GMT-2')
        db.add(other)
        db.flush()
        foreign = department(db, other.id, 'Foreign department')
        for place in (sibling, foreign):
            for action in ('feature_flag.update', 'tag.members'):
                audit_log.record_event(db, actor(h, place), action, reason=f'{action} in {place}')
    ours, theirs = f'feature_flag.update in {sibling}', f'feature_flag.update in {foreign}'
    for role in ('admin', 'auditor'):
        page = h.get(role, '/api/audit?group=organisation')
        assert [(e['reason'], e['department']) for e in page['events']] == [(ours, 'Sibling department')]
        assert [p['id'] for p in page['people']] == [h.seed['identities']['admin']]
        folded = h.get(role, '/api/audit?group=organisation&fold=true')['events']
        assert [e['reason'] for e in folded] == [ours]
        for path in ('/api/audit.csv', '/api/audit.jsonl'):
            text = h.client(role).get(path + '?group=organisation').text
            assert ours in text and theirs not in text and 'tag.members in' not in text
        # Every other event, and the unfiltered log, stays in its own department.
        for query in ('', '?group=config'):
            assert not [e for e in h.get(role, '/api/audit' + query)['events'] if sibling in e['reason'] or foreign in e['reason']]
    h.get('staff', '/api/audit?group=organisation', status=403)


def test_a_group_filter_is_the_catalogues_own_and_an_unknown_one_is_refused(h):
    h.command('admin', 'catalogue.create', {'catalogue': 'people', 'value': {'display_name': 'Fictional'}, 'reason': 'Config change'})
    config = h.get('auditor', '/api/audit?group=config')['events']
    assert config and all(AUDIT_ACTION_CATALOGUE[e['action']]['group'] == 'config' for e in config)
    assert sorted(a for actions in AUDIT_GROUP_ACTIONS.values() for a in actions) == sorted(AUDIT_ACTION_CATALOGUE)
    assert h.client('auditor').get('/api/audit?group=invented').status_code == 422


def test_an_admin_reads_the_log_and_nobody_can_change_it(h):
    from sqlalchemy.exc import DBAPIError
    assert h.get('admin', '/api/audit')['events'] is not None
    assert h.client('admin').get('/api/audit.csv').status_code == 200
    with transaction(h.app.state.engine, write=True) as db:
        audit_log.record_event(db, actor(h), 'feature_flag.update', reason='Kept')
    for change in (lambda db, e: setattr(e, 'reason', 'Rewritten'), lambda db, e: db.delete(e)):
        with pytest.raises(DBAPIError, match='immutable evidence'):
            with transaction(h.app.state.engine, write=True) as db:
                change(db, db.scalar(select(m.AuditEvent).where(m.AuditEvent.reason == 'Kept')))
                db.flush()


def test_a_secret_is_found_at_any_depth_and_in_any_spelling():
    for name in ('clientSecret', 'access_key', 'webhook_url', 'smtp_pass', 'API-Key', 'accessToken'):
        for before in ({name: 'fake-value'}, [{'provider': {name: 'fake-value'}}]):
            with pytest.raises(ValueError, match='secret') as refused:
                audit_log.change_list({'settings': (before, None)})
            assert 'fake-value' not in str(refused.value)
    assert audit_log.change_list({'settings': ({'pass_mark': 1, 'keyboard': 'on', 'passed': True}, None)})


def test_a_change_every_department_shares_is_found_from_its_siblings(tenant):
    """Renaming the organisation is saved with one department's settings, and every department's log says so."""
    h = tenant
    with transaction(h.app.state.engine, write=True) as db:
        sibling = department(db, h.seed['organisation_id'], 'Sibling department')
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                             role='installation_admin', starts_on=date(2020, 1, 1)))
    base = h.get('admin', '/api/me')
    settings = {'department_name': base['department']['name'], 'organisation_name': 'Renamed organisation',
                'timezone': base['organisation']['timezone'], 'week_start': base['organisation']['week_start'],
                'department_revision': base['department']['revision'], 'reason': 'New name'}
    h.command('admin', 'department.settings', settings, base['department']['id'], base['organisation']['revision'])
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(
            audit_log.event_scope(SimpleNamespace(department_id=sibling, organisation_id=h.seed['organisation_id']), 'organisation'))))
        assert [(event.action, event.detail['changes']) for event in events] == [('organisation.settings', [
            {'field': 'name', 'before': base['organisation']['name'], 'after': 'Renamed organisation'}])]
    assert h.get('admin', '/api/audit?group=organisation')['events'][0]['action'] == 'organisation.settings'


def test_what_the_organisation_wide_filter_covers():
    """An action added here is read by every department's audit readers: including its reason, so it must not be about one person."""
    assert set(AUDIT_GROUP_ACTIONS['organisation']) == {'auth.config.update', 'auth.config.undo', 'auth.config.reset',
        'billing.details.save', 'billing.plan.choose', 'billing.subscription.end', 'billing.subscription.resume',
        'branding.update', 'branding.undo', 'branding.image_upload', 'department.create', 'feature_flag.update', 'organisation.settings',
        'organisation.create', 'organisation.payment.record', 'organisation.pause', 'organisation.reactivate',
        *('organisation.compliance_floor.' + verb for verb in ('propose', 'activate', 'retire', 'restore')),
        *('organisation.policy_blueprint.' + verb for verb in ('create', 'update', 'publish', 'archive', 'adopt', 'resync')),
        *('support.' + verb for verb in ('request', 'approve', 'decline', 'end', 'open', 'leave'))}


def test_standard_audit_envelope_uses_request_context_and_redacts_values(h):
    from apps.api.request_context import RequestContext, reset_request_context, set_request_context
    token = set_request_context(RequestContext(
        request_id='req-normal', trace_id='trace-normal', ip_address='203.0.113.10', user_agent='synthetic-agent',
    ))
    try:
        with transaction(h.app.state.engine, write=True) as db:
            event = audit_log.record_event(
                db, SimpleNamespace(department_id=h.seed['department_id'], organisation_id=h.seed['organisation_id'],
                                    identity_id=h.seed['identities']['admin']),
                'feature_flag.update', reason='Synthetic change', target_id=h.seed['department_id'],
                changes={'enabled': (False, True), 'private_note': ('secret before', 'secret after')},
                outcome='success',
            )
            assert event.organisation_id == h.seed['organisation_id']
            assert event.request_id == 'req-normal' and event.trace_id == 'trace-normal'
            assert event.before_summary == {'fields': ['enabled', 'private_note']}
            assert event.after_summary == {'fields': ['enabled', 'private_note']}
            assert 'secret before' not in str(event.before_summary)
            assert event.ip_address == '203.0.113.10' and event.user_agent == 'synthetic-agent'
    finally:
        reset_request_context(token)


def test_standard_audit_envelope_support_and_outcomes(h):
    from apps.api.request_context import RequestContext, reset_request_context, set_request_context
    token = set_request_context(RequestContext(request_id='req-support', trace_id='trace-support'))
    try:
        with transaction(h.app.state.engine, write=True) as db:
            grant = m.SupportGrant(department_id=h.seed['department_id'], requested_by=h.seed['identities']['admin'],
                                   reason='Synthetic support', hours=1)
            db.add(grant)
            db.flush()
            event = audit_log.record_event(
                db, SimpleNamespace(department_id=h.seed['department_id'], organisation_id=h.seed['organisation_id'],
                                    identity_id=h.seed['identities']['admin'], support_grant_id=grant.id),
                'feature_flag.update', reason='Denied synthetic action', outcome='denied', target_id='target-synthetic',
            )
            assert event.outcome == 'denied' and event.support_grant_id == grant.id
            assert event.impersonator_id == grant.requested_by
            assert event.target_type == 'feature_flag'
            with pytest.raises(ValueError, match='outcome'):
                audit_log.record_event(db, actor(h), 'feature_flag.update', reason='bad', outcome='unknown')
            with pytest.raises(ValueError, match='Register'):
                audit_log.record_event(db, actor(h), 'unregistered.direct_action', reason='bad')
    finally:
        reset_request_context(token)


def test_transport_metadata_stays_in_storage_across_audit_readers(h):
    from apps.api.request_context import RequestContext, reset_request_context, set_request_context
    from apps.api.serialization import records_many

    context = RequestContext('synthetic-request', 'synthetic-trace', '203.0.113.42', 'SyntheticAuditAgent')
    token = set_request_context(context)
    try:
        with transaction(h.app.state.engine, write=True) as db:
            row = audit_log.record_event(db, actor(h), 'catalogue.create', reason='Synthetic audit change',
                                         correlation_id='public-correlation')
            db.flush()
            ident = row.id
    finally:
        reset_request_context(token)

    private = {'ip_address', 'user_agent', 'request_id', 'trace_id'}
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.AuditEvent, ident)
        assert all(getattr(stored, key) == getattr(context, key) for key in private)
        [projected] = records_many(db, {'events': (m.AuditEvent, m.AuditEvent.id == ident)})['events']
        assert private.isdisjoint(projected)
    for path in ('/api/audit', '/api/audit?fold=true', '/api/home', f'/api/audit/{ident}',
                 '/api/audit.jsonl', '/api/audit.csv'):
        response = h.client('operator').get(path)
        assert response.status_code == 200 and 'public-correlation' in response.text, path
        for key in private:
            assert key not in response.text and getattr(context, key) not in response.text, path


def test_command_event_enrichment_does_not_flush_a_pending_legacy_writer(h):
    flushes = []

    def before_flush(*_args):
        flushes.append(True)

    event.listen(Session, 'before_flush', before_flush)
    try:
        with transaction(h.app.state.engine, write=True) as db:
            department = db.get(m.Department, h.seed['department_id'])
            department.revision += 1
            before = len(flushes)
            audit_log.command_event(
                db, 'workspace.create', {}, department_id=department.id,
                actor_id=h.seed['identities']['admin'], target_id=None,
                reason='Synthetic draft', correlation_id='synthetic-correlation', detail={},
            )
            assert len(flushes) == before
            assert not db.new
    finally:
        event.remove(Session, 'before_flush', before_flush)


def test_command_events_use_registered_actions_and_standard_envelopes(h):
    from apps.api.request_context import RequestContext, reset_request_context, set_request_context
    actions = ('calendar.protection.propose', 'person.workload.activate', 'rule.catalogue.decline', 'workspace.create')
    token = set_request_context(RequestContext(request_id='req-command', trace_id='trace-command'))
    try:
        with transaction(h.app.state.engine, write=True) as db:
            events = [audit_log.command_event(
                db, action, {}, department_id=h.seed['department_id'], actor_id=h.seed['identities']['admin'],
                target_id=None, reason='Synthetic command event', correlation_id='command-correlation', detail={},
            ) for action in actions]
            assert [event.action for event in events] == list(actions)
            assert all(event.schema_version == 1 for event in events)
            assert all(event.request_id == 'req-command' and event.trace_id == 'trace-command' for event in events)
    finally:
        reset_request_context(token)
