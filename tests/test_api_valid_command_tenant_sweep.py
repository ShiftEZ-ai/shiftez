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
from .api_refusal_sweep import (ATTEMPT_RECORDS, Expected, changed, headers, older, outcome, prepared, refuse_then_accept,  # noqa: F401
                                stored, worlds)
from .api_security_support import enumerate_command_kinds
from .test_api_write_and_command_sweep import COMMAND_ROLE_EXPECTATIONS

# Kinds without a valid request here, each with its reason. A kind in neither list fails the first test below.
UNEXERCISED_COMMAND_KINDS = {
    'import.reference_preview': 'Reads a column mapping that only a deployment holds; without it no source row is found',
    **dict.fromkeys(('score_import.upload', 'score_import.add_files', 'score_check.upload'),
                    'Files come as multipart forms: proven at /api/score-imports in test_api_valid_write_route_sweep.py'),
}

ELSEWHERE = {'own_scope': {}}  # names no stored record; the same request works in the neighbour's own department
INSTALLATION = {'installation': True}
FORBIDDEN, OPERATOR = (403, 'FORBIDDEN'), (403, 'OPERATOR_REQUIRED')
OWN_ONLY = {'colleague': FORBIDDEN}
# One organisation shares its sign-ins, so a sibling department is told who may change one instead of NOT_FOUND.
SHARED_SIGN_IN = {'neighbours': {'sibling': OPERATOR}}


def neighbours(answer, **more):
    return {'neighbours': {'organisation': answer, 'sibling': answer}, **more}


# What a case answers where that is not the usual refusal (see Expected). Every entry was read against the handler.
EXPECTED = {
    **dict.fromkeys(('absence_report.settings', 'catalogue.create', 'catalogue.create:people', 'event_types.import_defaults',
                     'email.microsoft.connect', 'email.microsoft.disconnect', 'integration.github.connect',
                     'policy.create', 'rule.propose', 'rule.unacknowledge', 'review_route.create',
                     'staff_import.preview', 'table_view.create', 'workspace.create', 'workspace.archive_due'), ELSEWHERE),
    # They carry a stamp of this department's rules, which no other department's rules match.
    **dict.fromkeys(('rule.catalogue.check',), {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'STALE_INPUTS'))}),
    'rule.migrate_to_catalogue': {'own_scope': {'organisation': (409, 'STALE_INPUTS'), 'sibling': (409, 'NOTHING_TO_MOVE')}},
    'rule.acknowledge': {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'ISSUE_CHANGED'))},
    'ai_provider.enabled': {'own_scope': {}},
    # A browser subscription belongs to the one account that registered it.
    'push.subscribe': {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'PUSH_ENDPOINT_OWNED'))},
    **dict.fromkeys(('integration.github.test', 'integration.github.disconnect'),
                    {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'INTEGRATION_NOT_CONNECTED'))}),
    # Each person's own sessions, feed, inbox and reports.
    **dict.fromkeys(('account.end_other_sessions', 'calendar_feed.create', 'calendar_feed.revoke', 'feedback.create',
                     'notification.ack_all'), ELSEWHERE),
    **dict.fromkeys(('branding.update', 'branding.undo', 'pwa.system.update', 'pwa.provider.resume'), INSTALLATION),
    **dict.fromkeys(('account.end_sessions', 'account.resend', 'account.reset_link', 'account.revoke_invite',
                     'account.test_classification', 'identity.link_person'), SHARED_SIGN_IN),
    **dict.fromkeys(('identity.disable', 'identity.enable'), neighbours(OPERATOR)),
    **dict.fromkeys(('agent_grant.revoke', 'availability_pattern.end', 'availability_pattern.propose',
                     'availability_pattern.restore', 'request.create', 'request.edit', 'request.undo_edit',
                     'request.decide:withdraw', 'wish.create', 'wish.restore', 'wish.update', 'wish.withdraw', 'rotation.request_change'), OWN_ONLY),
    'notification.preferences.update': {'colleague': (409, 'STALE_REVISION')},  # it only ever writes the caller's own
    'policy.group': neighbours((409, 'GROUP_CHANGED')),
    **dict.fromkeys(('planning_group.create', 'planning.settings'), neighbours((422, 'PLANNING_EDITOR_ACCESS'))),
    # A programme lead acts only in the programmes they lead; an administrator is told that the programme does not exist.
    'catalogue.create:programme_memberships': {'neighbours': {'organisation': FORBIDDEN, 'sibling': FORBIDDEN,
        'organisation:admin': (404, 'NOT_FOUND'), 'sibling:admin': (404, 'NOT_FOUND')}},
    # A feed belongs to a person: the administrators here have no person record.
    'calendar_feed.settings': {'neighbours': {'organisation:admin': (409, 'PERSON_REQUIRED'), 'sibling:admin': (409, 'PERSON_REQUIRED')}},
    'department.leave_balance_settings': neighbours((404, 'LEAVE_TYPE_NOT_FOUND')),
    # The other department's operator serves the same organisation: only the review stamp is not theirs.
    'department.create': {'neighbours': {'sibling': (409, 'STALE_PREVIEW')}},
    'bulk.apply': neighbours((409, 'NOT_FOUND')),
    # Staging only keeps the caller's own unapplied draft; bulk.apply refuses the foreign person when it is used.
    'bulk.stage': {**ELSEWHERE, 'keeps_text': True},
    # Unknown notices are skipped without a word; a colleague is part of the same audience.
    'department_content.seen': neighbours((200, None), colleague=None),
    'event.rsvp': {'colleague': None},
    # Undo of a creation and removal keep a record that has changed since, and say so in a successful answer.
    **dict.fromkeys(('eligibility.undo_create', 'grant.undo_create', 'rotation.undo_plan',
                     'rotation.remove'), {'stale': (200, None)}),
    # Only a person on the rota can offer a duty, so an administrator is turned away for that first.
    'swap.offer': {'colleague': (404, 'SWAP_ASSIGNMENT_NOT_FOUND'), 'neighbours': {
        'organisation:admin': (403, 'STAFF_BINDING_REQUIRED'), 'sibling:admin': (403, 'STAFF_BINDING_REQUIRED')}},
    **dict.fromkeys(('workspace.baseline.refresh.preview', 'workspace.input.preview'), {'reads': True, 'stale': None}),
    'feedback.export_github': {'reads': True},  # the text to paste; creating the issue is a separate choice
}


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


@pytest.mark.parametrize('kind', sorted(UNEXERCISED_COMMAND_KINDS))
def test_command_without_a_valid_request_here_still_asks_who_sent_it(worlds, kind):  # noqa: F811
    body = {'kind': kind, 'payload': {}}
    with worlds() as world:
        before = stored(world)
        actors = {'signed out': (world.anonymous, (401, 'AUTH_REQUIRED')), 'former member': (world.client(NONMEMBER), FORBIDDEN),
                  **{role: (world.client(LOCAL + role), FORBIDDEN) for role in s.ROLE_NAMES if role not in COMMAND_ROLE_EXPECTATIONS[kind]}}
        for who, (client, refusal) in actors.items():
            if kind.endswith(('.upload', '.add_files')):  # refused before anything is read about the sender
                refusal = (422, 'UPLOAD_MULTIPART')
            assert outcome(client.post('/api/commands', headers=headers(world, client), json=body)) == refusal, who
        assert changed(before, stored(world), ATTEMPT_RECORDS) == []
