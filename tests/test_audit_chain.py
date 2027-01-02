"""Synthetic persisted values. The two fixed digests were checked with sha256sum."""
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib

import pytest
from sqlalchemy.engine import result_tuple

from apps.api.models import AuditEvent
from apps.api.services.audit_chain import (
    EVENT_FIELDS, AuditChainError, AuditHead, AuditLink, verify_audit_chain,
)

pytestmark = pytest.mark.unit

FIRST_HASH = '0280265d8f340eebe0bd7f1a1f43b93a4119668ffe358fcb0f3dfcbd59331637'
SECOND_HASH = 'a535c84bd2f31fc30cfa237097cb33fd445a69816ff74e3290549da7e26114ba'
LEGACY = AuditLink('tenant', 'd1', 'e1', 1, 1, None, FIRST_HASH, 'tenant', {
    'id': 'e1', 'revision': 1, 'created_at': datetime(2026, 11, 2, 1, 2, 3, 4),
    'department_id': 'd1', 'actor_id': 'a1', 'action': 'open', 'target_id': None,
    'reason': '', 'detail': '{}', 'correlation_id': 'c1',
    'organisation_id': None, 'impersonator_id': None, 'support_grant_id': None,
    'target_type': None, 'outcome': None, 'ip_address': None, 'user_agent': None,
    'request_id': None, 'trace_id': None, 'schema_version': None,
    'before_summary': None, 'after_summary': None,
})
CURRENT = AuditLink('tenant', 'd2', 'e2', 1, 2, FIRST_HASH, SECOND_HASH, 'tenant', {
    'id': 'e2', 'revision': 2, 'created_at': datetime.fromisoformat('2026-11-02T05:29:58.654321+05:30'),
    'department_id': 'd2', 'actor_id': 'a2', 'action': 'edit', 'target_id': 't2',
    'reason': 'é:|🌙', 'detail': r'{"z":[{"a":true},null], "b":"\u00e9"}', 'correlation_id': 'c2',
    'organisation_id': 'tenant', 'impersonator_id': 'i2', 'support_grant_id': 'g2',
    'target_type': 'thing', 'outcome': 'success', 'ip_address': '192.0.2.1', 'user_agent': 'bot',
    'request_id': 'r2', 'trace_id': 'x2', 'schema_version': 1,
    'before_summary': 'null', 'after_summary': '{"a":"ø"}',
})
HEAD = AuditHead('tenant', 1, 2, SECOND_HASH)


def test_hand_framed_vectors_include_every_stored_column_in_chain_order():
    columns = AuditEvent.__table__.columns
    assert sorted(EVENT_FIELDS) == sorted(columns.keys())
    assert {key for key, value in LEGACY.event.items() if value is None} == {c.name for c in columns if c.nullable}
    first = ('shiftez.audit.v1|6:tenant1:1-:2:e11:126:2026-11-02 01:02:03.0000042:d12:a14:open-:0:2:{}2:c1'
             '-:-:-:-:-:-:-:-:-:-:-:-:')
    second = (f'shiftez.audit.v1|6:tenant1:264:{FIRST_HASH}2:e21:226:2026-11-01 23:59:58.6543212:d22:a24:edit2:t28:é:|🌙'
              r'37:{"z":[{"a":true},null], "b":"\u00e9"}2:c26:tenant2:i22:g25:thing7:success9:192.0.2.1'
              '3:bot2:r22:x21:14:null10:{"a":"ø"}')
    assert hashlib.sha256(first.encode()).hexdigest() == FIRST_HASH
    assert hashlib.sha256(second.encode()).hexdigest() == SECOND_HASH
    assert verify_audit_chain('tenant', iter((LEGACY, CURRENT)), HEAD) == 2
    # SQLite reads back naive UTC with all six fractional digits.
    stored = {**CURRENT.event, 'created_at': datetime(2026, 11, 1, 23, 59, 58, 654321)}
    assert verify_audit_chain('tenant', (LEGACY, replace(CURRENT, event=stored)), HEAD) == 2


@pytest.mark.parametrize('field', EVENT_FIELDS)
def test_changing_any_stored_column_breaks_the_digest_even_when_join_keys_match(field):
    changes = {
        'revision': 3, 'created_at': CURRENT.event['created_at'] + timedelta(microseconds=1),
        'detail': CURRENT.event['detail'].replace(', ', ','), 'before_summary': None,
        'after_summary': r'{"a":"\u00f8"}', 'organisation_id': None, 'schema_version': None,
    }
    event = {**CURRENT.event, field: changes.get(field, 'changed')}
    changed = replace(CURRENT, event=event, event_id=event['id'], department_id=event['department_id'])
    with pytest.raises(AuditChainError, match='^hash_mismatch at position 2$'):
        verify_audit_chain('tenant', [LEGACY, changed], HEAD)


def test_even_a_null_envelope_binds_the_resolved_organisation():
    remapped = replace(LEGACY, organisation_id='other', department_organisation_id='other')
    with pytest.raises(AuditChainError, match='^hash_mismatch at position 1$'):
        verify_audit_chain('other', [remapped], AuditHead('other', 1, 1, FIRST_HASH))


def test_raw_sqlalchemy_row_mapping_uses_format_order_independent_of_query_order():
    fields = tuple(reversed(EVENT_FIELDS))
    row = result_tuple(fields)(tuple(CURRENT.event[key] for key in fields))
    assert verify_audit_chain('tenant', [LEGACY, replace(CURRENT, event=row._mapping)], HEAD) == 2


@pytest.mark.parametrize(('change', 'code'), [
    ({'hash_version': 2}, 'unsupported_version'), ({'hash_version': True}, 'unsupported_version'),
    ({'position': True}, 'position_mismatch'), ({'position': 1.0}, 'position_mismatch'),
    ({'previous_hash': ''}, 'predecessor_mismatch'), ({'entry_hash': FIRST_HASH.upper()}, 'hash_mismatch'),
    ({'event_id': 'other'}, 'source_mismatch'), ({'department_id': 'other'}, 'source_mismatch'),
    ({'organisation_id': 'other'}, 'organisation_mismatch'),
    ({'department_organisation_id': None}, 'organisation_mismatch'),
    ({'department_organisation_id': 'other'}, 'organisation_mismatch'),
    ({'event': {**LEGACY.event, 'organisation_id': 'other'}}, 'organisation_mismatch'),
    ({'event': None}, 'invalid_source'),
    ({'event': {k: v for k, v in LEGACY.event.items() if k != 'before_summary'}}, 'invalid_source'),
    ({'event': {**LEGACY.event, 'seq': 10}}, 'invalid_source'),
    ({'event': {**LEGACY.event, 'schema_version': 2}}, 'unsupported_envelope'),
])
def test_bad_first_link_stops_the_stream_immediately(change, code):
    def stream():
        yield replace(LEGACY, **change)
        pytest.fail('read beyond first error')

    with pytest.raises(AuditChainError) as caught:
        verify_audit_chain('tenant', stream(), HEAD)
    assert (caught.value.code, caught.value.position) == (code, 1)


@pytest.mark.parametrize('change', [
    {'actor_id': None}, {'action': ''}, {'correlation_id': ' '}, {'detail': {}},
    {'detail': '{"synthetic": NaN}'}, {'detail': 'null'}, {'before_summary': '[]'},
    {'after_summary': 'synthetic-invalid-json'}, {'revision': True}, {'schema_version': 1.0},
    {'created_at': '2026-11-02 01:02:03.000004'}, {'reason': 'synthetic\ud800'},
])
def test_malformed_values_have_safe_diagnostics(change, caplog):
    link = replace(LEGACY, event={**LEGACY.event, **change})
    with pytest.raises(AuditChainError) as caught:
        verify_audit_chain('tenant', [link], HEAD)
    assert str(caught.value) == 'invalid_source at position 1'
    assert 'synthetic' not in repr(link) + repr(caught.value) + caplog.text
    assert FIRST_HASH not in repr(link) + repr(caught.value) + caplog.text


@pytest.mark.parametrize(('links', 'code'), [
    ([None], 'missing_link'), ([CURRENT], 'position_mismatch'), ([CURRENT, LEGACY], 'position_mismatch'),
    ([LEGACY, LEGACY], 'position_mismatch'), ([LEGACY, replace(CURRENT, position=3)], 'position_mismatch'),
    ([LEGACY, replace(CURRENT, previous_hash=None)], 'predecessor_mismatch'),
    ([LEGACY, replace(CURRENT, previous_hash=SECOND_HASH)], 'predecessor_mismatch'),
    ([LEGACY, replace(CURRENT, organisation_id='other')], 'organisation_mismatch'),
    ([LEGACY], 'head_mismatch'), ([], 'head_mismatch'),
])
def test_missing_reordered_disconnected_or_mixed_links(links, code):
    with pytest.raises(AuditChainError) as caught:
        verify_audit_chain('tenant', links, HEAD)
    assert caught.value.code == code


@pytest.mark.parametrize('head', [
    None, replace(HEAD, organisation_id='other'), replace(HEAD, hash_version='1'),
    replace(HEAD, hash_version=2), replace(HEAD, position=2.0), replace(HEAD, position=1),
    replace(HEAD, entry_hash=FIRST_HASH), replace(HEAD, entry_hash=None),
])
def test_the_exact_tenant_head_is_required(head):
    with pytest.raises(AuditChainError):
        verify_audit_chain('tenant', [LEGACY, CURRENT], head)


def test_an_empty_stream_requires_an_explicit_empty_head_and_tenant():
    head = AuditHead('tenant', 1, 0, None)
    assert verify_audit_chain('tenant', [], head) == 0
    for invalid in (None, replace(head, position=False), replace(head, entry_hash='')):
        with pytest.raises(AuditChainError):
            verify_audit_chain('tenant', [], invalid)
    with pytest.raises(AuditChainError):
        verify_audit_chain('', [], replace(head, organisation_id=''))
    with pytest.raises(AuditChainError):
        verify_audit_chain('tenant', None, head)
