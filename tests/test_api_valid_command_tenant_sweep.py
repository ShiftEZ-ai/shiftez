"""Every command kind, with a request that is valid: refused for everyone who may not make it, then accepted (Refs #109).

One case per kind and database, each on its own copy, so CI can spread them. A case sends the same request (kind,
target, revision and payload) as
1. nobody, a sign-in without the CSRF token, a former member and every role outside the reviewed table;
2. the same role in another organisation and in a sibling department;
3. a colleague with the same role, when the request belongs to one member of staff;
4. its rightful actor, against another and then the current revision.
Everything up to the last request leaves every stored record unchanged; the last one succeeds, which proves that
the refusals were about who asked, and changes nothing in the other organisation or the sibling department.
"""
import pytest

from packages.contracts import schemas as s
from .api_command_cases import CASES
from .api_command_world import LOCAL, NONMEMBER
from .api_refusal_sweep import Expected, headers, older, outcome, prepared, refuse_then_accept, worlds  # noqa: F401
from .api_security_support import db_digest, enumerate_command_kinds
from .test_api_write_and_command_sweep import COMMAND_ROLE_EXPECTATIONS

# Kinds without a valid request here, each with its reason. A kind in neither list fails the first test below.
UNEXERCISED_COMMAND_KINDS = {}
# What each case answers where that is not the usual refusal (see Expected). Every entry was read against the handler.
EXPECTED = {}


def wire(name):
    return name.partition(':')[0]


def request_body(name, change):
    return {'kind': wire(name), 'payload': change.payload, 'target_id': change.target, 'expected_revision': change.revision,
            **({'expected_fingerprint': change.fingerprint} if change.fingerprint else {})}


def test_every_command_kind_has_a_valid_request_or_a_reason():
    kinds, exercised = enumerate_command_kinds(), {wire(name) for name in CASES}
    assert not exercised & set(UNEXERCISED_COMMAND_KINDS), 'a kind with a valid request needs no reason'
    assert not kinds - exercised - set(UNEXERCISED_COMMAND_KINDS), 'add a case to api_command_cases.py, or a reason'
    assert not (exercised | set(UNEXERCISED_COMMAND_KINDS)) - kinds, 'no such command kind'
    assert all(len(reason) > 20 for reason in UNEXERCISED_COMMAND_KINDS.values())
    assert set(EXPECTED) <= set(CASES), 'an expectation without its case'


@pytest.mark.parametrize('name', sorted(CASES))
def test_valid_command_is_refused_for_everyone_else_then_accepted(prepared, name):
    world, change = prepared(CASES[name], name)
    body = request_body(name, change)

    def send(client, value, csrf):
        return client.post('/api/commands', headers=headers(world, client, csrf), json=value)

    refuse_then_accept(world, change.role, body, older(body) if older(body) != body else None, send,
                       Expected(change.allowed or COMMAND_ROLE_EXPECTATIONS[wire(name)], **EXPECTED.get(name, {})))
