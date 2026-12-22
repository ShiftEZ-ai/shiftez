"""Deterministic ordering proof for reminder handoff over fake push, SMTP and Graph (no database or network).

What these tests prove, what they only assume and what is unenforceable is listed in tests/duty_reminder_handoff_model.py.
Every oracle reads the fake transports' irreversible events, never a database mark."""
from datetime import timedelta
from itertools import combinations

import pytest

from packages.contracts import duty_reminder_settings as contract
from .duty_reminder_handoff_model import (ACCEPTED, AUTHORITY, BLOCKED, EPOCH, LEASE, REAL_FENCING, REJECTED,
                                          SERVER_ERROR, TIMEOUT, TRANSPORTS, Authority, FakeTransport, Store, deliver,
                                          run, violations)

RECIPIENT = 'staff-a'


def setup(transport, *outcomes, authority=None):
    """authority: None, 'fenced' (the transport checks the token at the byte) or 'unfenced' (real providers)."""
    store = Store(authority=Authority() if authority else None)
    store.activate()
    store.set_consent(RECIPIENT, 'on')
    key = store.create(RECIPIENT, 'duty-1', transport, EPOCH)
    assert key is not None
    fence = store.authority if authority == 'fenced' else None
    transports = {name: FakeTransport(name, authority=fence) for name in TRANSPORTS}
    transports[transport].outcomes.extend(outcomes)
    return store, transports, key


def sends(transports):
    return [key for transport in transports.values() for key in transport.sent]


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_off_first_leaves_nothing_to_claim(transport):
    store, transports, key = setup(transport)
    reply = store.set_consent(RECIPIENT, 'off')
    assert reply['possibly_on_the_way'] == 0
    assert run(deliver(store, 'worker-1', transports)) == 'idle'
    assert sends(transports) == [] and store.children[key].last_error == contract.OFF_CANCELLED


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('at', ['after_claim', 'after_preparation', 'before_io'])
def test_an_off_committed_at_or_before_before_io_yields_zero_sends(transport, at):
    store, transports, key = setup(transport)
    replies = []
    result = run(deliver(store, 'worker-1', transports), at, lambda: replies.append(store.set_consent(RECIPIENT, 'off')))
    assert result == 'fenced'
    assert sends(transports) == [] and violations(store, transports) == []
    assert replies[0]['possibly_on_the_way'] == 0


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_an_off_after_the_irreversible_event_is_reported_as_possibly_on_the_way(transport):
    store, transports, key = setup(transport)
    replies = []
    run(deliver(store, 'worker-1', transports), 'after_io', lambda: replies.append(store.set_consent(RECIPIENT, 'off')))
    assert sends(transports) == [key] and violations(store, transports) == []
    assert replies[0]['possibly_on_the_way'] == 1


# Negative controls: each insufficient design lets an off committed at the named barrier be followed by a send, and
# the transport-event oracle reports it. 'handoff_before_io' is the design this model replaced.
@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('protocol, at', [('handoff_before_io', 'before_io'), ('final_read', 'before_io'),
                                          ('claim_only', 'after_preparation'), ('claim_only', 'before_io'),
                                          ('authority_unfenced', 'checked')])
def test_negative_controls_let_a_send_follow_a_committed_off(transport, protocol, at):
    store, transports, key = setup(transport, authority='unfenced' if protocol in AUTHORITY else None)
    run(deliver(store, 'worker-1', transports, protocol=protocol), at, lambda: store.set_consent(RECIPIENT, 'off'))
    assert sends(transports) == [key]
    assert ('sent after a committed off', key) in violations(store, transports)


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_limitation_an_off_between_the_arm_and_a_real_transport_byte_is_not_prevented(transport):
    """L1, unenforceable: kept visible, never claimed. The oracle reports it; the off reply says it may be on its way."""
    store, transports, key = setup(transport)
    replies = []
    run(deliver(store, 'worker-1', transports, protocol='split_arm'), 'armed',
        lambda: replies.append(store.set_consent(RECIPIENT, 'off')))
    assert sends(transports) == [key] and replies[0]['possibly_on_the_way'] == 1
    assert violations(store, transports) == [('sent after a committed off', key)]


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('at', ['after_claim', 'after_preparation', 'before_io'])
def test_a_stale_detached_worker_cannot_emit_after_another_worker_reclaims(transport, at):
    store, transports, key = setup(transport)
    stale = deliver(store, 'worker-1', transports)
    while next(stale) != at:
        pass
    store.now += LEASE + timedelta(seconds=1)
    assert run(deliver(store, 'worker-2', transports)) == ACCEPTED
    assert run(stale) == 'fenced'
    assert sends(transports) == [key] and violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_a_stale_worker_cannot_emit_after_an_off_and_a_fresh_opt_in(transport):
    store, transports, key = setup(transport)
    stale = deliver(store, 'worker-1', transports)
    while next(stale) != 'before_io':
        pass
    store.set_consent(RECIPIENT, 'off')
    store.set_consent(RECIPIENT, 'on')  # a new revision; the stale worker's child was cancelled by the off
    store.now += LEASE + timedelta(seconds=1)
    assert run(stale) == 'fenced'
    assert sends(transports) == [] and violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('crash', ['after_claim', 'after_preparation', 'before_io'])
def test_a_lost_worker_before_the_arm_is_replaced_once_after_its_lease(transport, crash):
    store, transports, key = setup(transport)
    assert run(deliver(store, 'worker-1', transports, crash=crash)) == 'crashed'
    assert run(deliver(store, 'worker-2', transports)) == 'idle'  # the lease still holds
    store.now += LEASE + timedelta(seconds=1)
    assert run(deliver(store, 'worker-2', transports)) == ACCEPTED
    assert sends(transports) == [key] and violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('lose_ack', [('handoff', 'before'), ('handoff', 'after'), ('arm', 'before')])
def test_session_loss_before_the_arm_applies_never_emits_and_sends_once_after_the_lease(transport, lose_ack):
    store, transports, key = setup(transport)
    assert run(deliver(store, 'worker-1', transports, lose_ack=lose_ack)) == 'unknown'
    assert sends(transports) == []
    store.now += LEASE + timedelta(seconds=1)
    assert run(deliver(store, 'worker-2', transports)) == ACCEPTED
    assert sends(transports) == [key] and violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('lose_ack', [('handoff', 'before'), ('handoff', 'after'), ('arm', 'before')])
def test_session_loss_then_an_off_yields_zero_sends(transport, lose_ack):
    store, transports, key = setup(transport)
    assert run(deliver(store, 'worker-1', transports, lose_ack=lose_ack)) == 'unknown'
    store.set_consent(RECIPIENT, 'off')
    store.now += LEASE + timedelta(seconds=1)
    assert run(deliver(store, 'worker-2', transports)) == 'idle'
    assert sends(transports) == [] and violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('case', ['after_io', TIMEOUT, SERVER_ERROR, 'arm_ack_lost'])
def test_an_uncertain_outcome_is_suppressed_across_restart_and_refuses_retry(transport, case):
    store, transports, key = setup(transport, *([case] if case in (TIMEOUT, SERVER_ERROR) else []))
    options = ({'crash': case} if case == 'after_io' else {'lose_ack': ('arm', 'after')} if case == 'arm_ack_lost'
               else {})
    run(deliver(store, 'worker-1', transports, **options))
    store.now += LEASE * 10  # restart long after every lease
    assert run(deliver(store, 'worker-2', transports)) == 'idle'
    child = store.children[key]
    assert (child.state, child.last_error) == ('unconfirmed', contract.UNCONFIRMED)
    assert store.operator_retry(key) is False
    # L4: a lost arm acknowledgement loses the reminder; it never duplicates it.
    assert sends(transports) == ([] if case == 'arm_ack_lost' else [key])
    assert violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_only_a_definitive_rejection_returns_to_retry_and_a_later_off_still_wins(transport):
    store, transports, key = setup(transport, REJECTED)
    assert run(deliver(store, 'worker-1', transports)) == REJECTED
    assert store.children[key].state == 'retry'
    store.set_consent(RECIPIENT, 'off')
    assert run(deliver(store, 'worker-2', transports)) == 'idle'
    assert sends(transports) == [key]  # the rejected attempt only
    assert violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_a_lost_off_reply_is_durable_and_repeating_the_off_is_harmless(transport):
    store, transports, key = setup(transport)
    store.set_consent(RECIPIENT, 'off')  # the user's session ends before the reply arrives
    again = store.set_consent(RECIPIENT, 'off')
    assert again == {'revision': 3, 'possibly_on_the_way': 0}
    assert run(deliver(store, 'worker-1', transports)) == 'idle' and sends(transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('at', ['after_claim', 'after_preparation', 'before_io', 'armed'])
def test_authority_an_off_at_any_barrier_up_to_the_byte_yields_zero_sends(transport, at):
    """The post-arm, pre-byte barrier stays open; the token the fake transport checks at the byte closes it."""
    store, transports, key = setup(transport, authority='fenced')
    replies = []
    result = run(deliver(store, 'worker-1', transports, protocol='authority'), at,
                 lambda: replies.append(store.set_consent(RECIPIENT, 'off')))
    assert result == 'fenced'
    assert sends(transports) == [] and violations(store, transports) == []
    # Conservative reply: an armed child counts as possibly on the way although the fence stopped it.
    assert replies[0]['possibly_on_the_way'] == (1 if at == 'armed' else 0)
    assert transports[transport].refused == ([key] if at == 'armed' else [])


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_authority_an_off_after_the_event_is_reported_as_possibly_on_the_way(transport):
    store, transports, key = setup(transport, authority='fenced')
    replies = []
    assert run(deliver(store, 'worker-1', transports, protocol='authority'), 'after_io',
               lambda: replies.append(store.set_consent(RECIPIENT, 'off'))) == ACCEPTED
    assert sends(transports) == [key] and violations(store, transports) == []
    assert replies[0]['possibly_on_the_way'] == 1


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('takeover', [False, True], ids=['lease expiry alone', 'another holder'])
def test_authority_a_stale_armed_worker_loses_authority_and_cannot_emit(transport, takeover):
    store, transports, key = setup(transport, authority='fenced')
    stale = deliver(store, 'worker-1', transports, protocol='authority')
    while next(stale) != 'armed':
        pass
    store.now += LEASE + timedelta(seconds=1)
    expected = []
    if takeover:
        expected = [store.create(RECIPIENT, 'duty-2', transport, store.now)]
        assert run(deliver(store, 'worker-2', transports, protocol='authority')) == ACCEPTED
    assert run(stale) == 'fenced'
    assert sends(transports) == expected and violations(store, transports) == []
    # L4: the stale worker's armed child is lost, never duplicated or retried.
    assert store.children[key].state == 'unconfirmed' and store.operator_retry(key) is False


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('crash', ['before_io', 'armed', 'after_io'])
def test_authority_crash_and_restart_send_at_most_once(transport, crash):
    store, transports, key = setup(transport, authority='fenced')
    assert run(deliver(store, 'worker-1', transports, protocol='authority', crash=crash)) == 'crashed'
    assert run(deliver(store, 'worker-2', transports, protocol='authority')) == 'idle'  # the lease still holds
    store.now += LEASE + timedelta(seconds=1)  # restart after every lease; the authority never reissues a token
    restarted = run(deliver(store, 'worker-2', transports, protocol='authority'))
    assert restarted == (ACCEPTED if crash == 'before_io' else 'idle')
    assert sends(transports) == ([] if crash == 'armed' else [key])
    assert violations(store, transports) == []
    if crash != 'before_io':
        assert store.children[key].state == 'unconfirmed' and store.operator_retry(key) is False


def test_no_real_transport_offers_an_enforceable_fence_so_every_channel_is_blocked():
    """L6: the authority proofs above hold only for a transport that checks the token at its byte. Unverified against
    current provider documentation; a channel leaves BLOCKED only with a shown, enforceable fence."""
    assert REAL_FENCING == {name: None for name in TRANSPORTS} and BLOCKED == TRANSPORTS


def test_the_fake_transports_refuse_io_inside_a_transaction():
    store, transports, key = setup('smtp')
    for name in TRANSPORTS:
        with store._txn('held'), pytest.raises(AssertionError):
            transports[name].send(store, key, 1)


def _merges(first, second):
    """Every order of `first` steps of worker 0 and `second` steps of worker 1."""
    for positions in combinations(range(first + second), first):
        chosen = set(positions)
        yield [0 if step in chosen else 1 for step in range(first + second)]


@pytest.mark.parametrize('protocol, steps', [('fenced', 5), ('authority', 6)])
@pytest.mark.parametrize('pair', [('push', 'smtp'), ('push', 'graph'), ('smtp', 'graph')])
def test_every_interleaving_of_two_channels_and_one_off_keeps_the_ordering(pair, protocol, steps):
    """Push and email for one recipient, each worker paused at every barrier, the off committed at every step.
    Steps: claim, preparation, handoff, (authority: acquire and arm, then the byte) arm and emit, finish."""
    for order in _merges(steps, steps):
        for off_at in range(len(order) + 1):
            store = Store(authority=Authority() if protocol == 'authority' else None)
            store.activate()
            store.set_consent(RECIPIENT, 'on')
            keys = [store.create(RECIPIENT, 'duty-1', name, EPOCH) for name in pair]
            transports = {name: FakeTransport(name, authority=store.authority) for name in TRANSPORTS}
            workers = [deliver(store, f'worker-{name}', transports, protocol=protocol, transport=name)
                       for name in pair]
            emitted = set()
            for step, index in enumerate(order + [None]):
                if step == off_at:
                    emitted = set(sends(transports))
                    reply = store.set_consent(RECIPIENT, 'off')
                    assert reply['possibly_on_the_way'] == sum(store.children[key].state == 'unconfirmed'
                                                               for key in keys)
                if index is not None:
                    next(workers[index], None)
            assert violations(store, transports) == [], (order, off_at)
            assert set(sends(transports)) == emitted, (order, off_at)  # nothing emitted after the off


@pytest.mark.parametrize('transport', TRANSPORTS)
@pytest.mark.parametrize('at', ['after_preparation', 'before_io'])
@pytest.mark.parametrize('off_in_b', [False, True], ids=['consent kept', 'off in B'])
def test_c_b_c_never_replays_and_needs_a_fresh_activation_cutoff(transport, at, off_in_b):
    store, transports, key = setup(transport)
    old = deliver(store, 'c-worker-1', transports)
    while next(old) != at:
        pass
    store.deactivate()  # C -> B: one commit cancels pending work, including a handing child
    if off_in_b:
        store.set_consent(RECIPIENT, 'off')
    store.now += timedelta(minutes=1)
    if off_in_b:
        store.set_consent(RECIPIENT, 'on')
    store.activate()  # B -> C: a fresh activation after the duty-1 reminder was due
    assert run(old) == 'fenced'  # the old C worker resumes and cannot emit
    assert store.create(RECIPIENT, 'duty-1', transport, EPOCH) is None  # due before the activation: no replay, no grace
    store.now = EPOCH + timedelta(minutes=10)
    fresh = store.create(RECIPIENT, 'duty-2', transport, store.now)
    assert run(deliver(store, 'c-worker-2', transports)) == ACCEPTED
    assert sends(transports) == [fresh] and violations(store, transports) == []


@pytest.mark.parametrize('transport', TRANSPORTS)
def test_work_due_in_a_rollback_gap_never_returns(transport):
    store, transports, key = setup(transport)
    store.deactivate()  # B ran while it was due; consent never changed
    store.now = EPOCH + timedelta(seconds=1)
    store.activate()
    assert store.create(RECIPIENT, 'duty-1', transport, EPOCH) is None
    assert run(deliver(store, 'c-worker', transports)) == 'idle'
    assert sends(transports) == [] and violations(store, transports) == []


def _ever_opted_in(store):
    return any(current.on for _, _, current in store.consent_log)


def test_c_to_a_is_forbidden_directly_and_through_b_once_any_opt_in_was_committed():
    store, transports, key = setup('push')
    assert _ever_opted_in(store) and not contract.transition_allowed('C', 'A', ever_opted_in=True)
    assert contract.transition_allowed('C', 'B', ever_opted_in=True)
    store.deactivate()  # C -> B
    store.set_consent(RECIPIENT, 'off')
    assert _ever_opted_in(store)  # the committed history keeps the opt-in after the off
    assert not contract.transition_allowed('B', 'A', ever_opted_in=_ever_opted_in(store))
    assert run(deliver(store, 'b-worker', transports)) == 'idle' and sends(transports) == []


def test_b_a_b_before_any_opt_in_keeps_the_explicit_off():
    store = Store()
    store.set_consent(RECIPIENT, 'off')  # B: an explicit off; nobody ever opted in
    assert not _ever_opted_in(store) and contract.transition_allowed('B', 'A', ever_opted_in=False)
    log = list(store.consent_log)  # A writes no reminder state
    assert contract.transition_allowed('A', 'B', ever_opted_in=_ever_opted_in(store))
    assert store.consent_log == log and store.consent[RECIPIENT].state == 'off'
    assert store.create(RECIPIENT, 'duty-1', 'push', EPOCH) is None


def test_release_transitions_allow_b_a_b_only_before_live_opt_ins_and_never_c_to_a():
    allowed = contract.transition_allowed
    assert allowed('A', 'B', ever_opted_in=False) and allowed('B', 'C', ever_opted_in=True)
    assert allowed('C', 'B', ever_opted_in=True) and allowed('B', 'C', ever_opted_in=True)  # C -> B -> C
    assert allowed('B', 'A', ever_opted_in=False)  # B -> A -> B before any live opt-in
    for ever in (True, None, 0, 'no'):
        assert not allowed('B', 'A', ever_opted_in=ever)  # C -> B -> A, or unknown: refused
    for ever in (False, True):
        assert not allowed('C', 'A', ever_opted_in=ever)
        assert not allowed('A', 'C', ever_opted_in=ever)
