"""Release A contract and fixture suite: the retained B/C read shapes, without storage, app code or later writer tests.

Imports only pytest, the contract (packages/contracts/duty_reminder_settings.py) and its synthetic fixtures
(tests/duty_reminder_retained_shapes.py), so it extracts with A unchanged."""
from copy import deepcopy
from datetime import timedelta

import pytest

from packages.contracts import duty_reminder_settings as contract
from . import duty_reminder_retained_shapes as shapes

DEPT, STAFF = shapes.DEPARTMENT, shapes.STAFF
PUSH, EMAIL, AMBIGUOUS = contract.PUSH, contract.EMAIL, contract.AMBIGUOUS


def index(*groups):
    return contract.RetainedIndex([record for group in groups for record in group])


def read(*groups):
    return contract.consent(index(*groups), DEPT, STAFF)


def test_minutes_alone_pause_and_only_explicit_readable_consent_is_on():
    assert read() == contract.Consent('unset', None, 0, None)
    paused = read(shapes.minutes_only(45))
    assert (paused.state, paused.minutes, paused.on) == ('paused', 45, False)
    on = read(shapes.c_on(minutes=45, revision=3))
    assert (on.state, on.minutes, on.revision, on.changed_at) == ('on', 45, 3, shapes.CHANGED_AT)
    off = read(shapes.c_on(), shapes.b_off(revision=2))
    assert (off.state, off.minutes, off.revision) == ('off', 30, 2)
    # An opt-in without a lead pauses: neither on nor an explicit off.
    no_lead = read([shapes.setting(contract.CONSENT, 1, 'on')])
    assert (no_lead.state, no_lead.revision) == ('paused', 1)
    assert contract.consented_minutes(off, shapes.DEFAULT_RANGE) is None
    assert contract.consented_minutes(on, shapes.DEFAULT_RANGE) == 45
    assert contract.consented_minutes(on, {'minimum': 10, 'maximum': 40}) is None
    assert contract.consented_minutes(on, None) is None


@pytest.mark.parametrize('value, revision', shapes.UNREADABLE_CONSENT)
def test_an_unreadable_consent_record_reads_ambiguous_not_off_and_blocks_b_to_a(value, revision):
    built = index([shapes.setting(contract.CONSENT, revision, value)], shapes.minutes_only())
    current = contract.consent(built, DEPT, STAFF)
    assert (current.state, current.on, current.revision) == (AMBIGUOUS, False, 0)
    assert built.unreadable(DEPT, STAFF, contract.CONSENT) and contract.lead_minutes(built, DEPT, STAFF) is None
    assert built.ever_opted_in() and not contract.transition_allowed('B', 'A', ever_opted_in=built.ever_opted_in())


@pytest.mark.parametrize('minutes', shapes.UNREADABLE_MINUTES)
def test_unreadable_minutes_read_ambiguous_unless_consent_is_an_explicit_off(minutes):
    broken = [shapes.setting(contract.MINUTES, 1, minutes)]
    assert read(broken).state == AMBIGUOUS
    assert read([shapes.setting(contract.CONSENT, 1, 'on')], broken).state == AMBIGUOUS
    off = read([shapes.setting(contract.CONSENT, 1, 'off')], broken)
    assert (off.state, off.minutes) == ('off', None)


def test_a_repeated_revision_makes_the_scope_ambiguous_not_the_latest_write():
    assert read([shapes.setting(contract.CONSENT, 2, 'off'), shapes.setting(contract.CONSENT, 2, 'on')],
                shapes.minutes_only()).state == AMBIGUOUS
    repeated = [shapes.setting(contract.CHANNEL[PUSH], 1, 'on'), shapes.setting(contract.CHANNEL[PUSH], 1, 'off')]
    assert contract.channel(index(repeated), DEPT, STAFF, PUSH).state == AMBIGUOUS


def test_per_setting_scopes_and_revisions_are_independent():
    # Consent at revision 5 and minutes at revision 2: neither revision fences the other.
    records = [shapes.setting(contract.CONSENT, 5, 'on'), shapes.setting(contract.MINUTES, 1, 20),
               shapes.setting(contract.MINUTES, 2, 25), *shapes.department_range(10, 60)]
    built = contract.RetainedIndex(records)
    assert (read(records).revision, read(records).minutes) == (5, 25)
    assert built.current(DEPT, None, contract.RANGE).value == (10, 60)
    # A department setting naming an identity, a personal one naming none, or a naive time is unreadable.
    wrong = [contract.RetainedSetting(DEPT, STAFF, contract.RANGE, 1, (10, 60), shapes.CHANGED_AT),
             contract.RetainedSetting(DEPT, None, contract.CONSENT, 1, 'on', shapes.CHANGED_AT),
             contract.RetainedSetting(DEPT, None, contract.CHANNEL[EMAIL], 1, 'on', shapes.CHANGED_AT),
             contract.RetainedSetting(DEPT, STAFF, contract.DEFAULT[EMAIL], 1, 'on', shapes.CHANGED_AT),
             contract.RetainedSetting(DEPT, shapes.OTHER, contract.CONSENT, 1, 'on',
                                      shapes.CHANGED_AT.replace(tzinfo=None))]
    built = contract.RetainedIndex(wrong)
    assert all(built.unreadable(*record.scope) for record in wrong)


def test_range_absent_explicit_or_ambiguous_and_timing():
    on = shapes.c_on(minutes=30)
    absent = contract.department_range(index(on), DEPT)
    assert (absent.state, absent.limits, absent.revision) == ('default', shapes.DEFAULT_RANGE, 0)
    assert contract.lead_minutes(index(on), DEPT, STAFF) == 30
    # An explicit range equal to the default stays explicit: absent and explicit are distinct reads.
    explicit = contract.department_range(index(shapes.department_range(*contract.DEFAULT_RANGE)), DEPT)
    assert (explicit.state, explicit.limits, explicit.revision) == ('explicit', shapes.DEFAULT_RANGE, 1)
    assert contract.lead_minutes(index(on, shapes.department_range(10, 60)), DEPT, STAFF) == 30
    paused = index(on, shapes.department_range(40, 60))
    assert contract.consent(paused, DEPT, STAFF).on and contract.lead_minutes(paused, DEPT, STAFF) is None
    newer = index(on, shapes.department_range(40, 60), shapes.department_range(10, 60, revision=2))
    assert contract.lead_minutes(newer, DEPT, STAFF) == 30
    for value in shapes.UNREADABLE_RANGE:
        broken = index(on, [shapes.setting(contract.RANGE, 1, value)])
        assert contract.department_range(broken, DEPT) == contract.Range(AMBIGUOUS, None, 0), value
        assert contract.lead_minutes(broken, DEPT, STAFF) is None, value  # never widened to the default
    start = shapes.CHANGED_AT + timedelta(hours=2)
    assert contract.due_at(start, 30) == start - timedelta(minutes=30)


@pytest.mark.parametrize('name', contract.CHANNELS)
def test_each_channel_resolves_personal_then_department_then_fallback_and_never_implies_consent(name):
    other = EMAIL if name == PUSH else PUSH
    fallback = contract.FALLBACK[name]

    def state(*groups):
        found = contract.channel(index(*groups), DEPT, STAFF, name)
        return found.state, found.source, found.inherited

    def personal(value):
        return shapes.channels(**{name: value})

    def department(value):
        return shapes.defaults(**{name: value})

    assert state() == (fallback, 'fallback', False)
    assert state(personal('inherit')) == (fallback, 'fallback', True)  # explicit inherit is read, not absent
    assert state(department('inherit')) == (fallback, 'fallback', True)
    assert state(department('off')) == ('off', 'department', False)
    assert state(personal('inherit'), department('on')) == ('on', 'department', True)
    assert state(personal('off'), department('on')) == ('off', 'personal', False)
    assert state(personal('on'), department('off')) == ('on', 'personal', False)
    assert state(shapes.channels(**{other: 'on'}), shapes.defaults(**{other: 'off'})) == (fallback, 'fallback', False)
    # Channels never imply consent: on everywhere, yet nothing, minutes alone or an off never sends.
    loud = personal('on') + department('on')
    for chosen in ([], shapes.minutes_only(), shapes.c_on() + shapes.b_off()):
        assert not contract.would_send(index(loud, chosen), DEPT, STAFF, name)
    assert contract.would_send(index(loud, shapes.c_on()), DEPT, STAFF, name)
    assert not contract.would_send(index(shapes.c_on(), personal('off')), DEPT, STAFF, name)


@pytest.mark.parametrize('value', shapes.UNREADABLE_CHANNEL)
@pytest.mark.parametrize('scope', ['personal', 'department'])
def test_an_unreadable_channel_scope_reads_ambiguous_and_never_sends(value, scope):
    setting = contract.CHANNEL[PUSH] if scope == 'personal' else contract.DEFAULT[PUSH]
    built = index(shapes.c_on(), [shapes.setting(setting, 1, value)])
    assert contract.channel(built, DEPT, STAFF, PUSH).state == AMBIGUOUS
    assert not contract.would_send(built, DEPT, STAFF, PUSH)
    assert contract.channel(built, DEPT, STAFF, EMAIL).state == contract.FALLBACK[EMAIL]  # other channel unaffected


def test_opt_out_undo_and_a_fresh_opt_in_each_read_their_own_revision():
    history = shapes.c_on(revision=1) + shapes.b_off(revision=2)
    assert read(history).state == 'off'
    again = read(history, shapes.c_reopt_in(revision=3))
    assert (again.state, again.revision, again.changed_at) == ('on', 3, shapes.c_reopt_in()[0].changed_at)
    assert again.changed_at > shapes.CHANGED_AT  # a new cutoff: work due before it never delivers
    undone = index(shapes.undo_history())
    assert contract.consent(undone, DEPT, STAFF).minutes == 30
    assert undone.current(DEPT, STAFF, contract.MINUTES).revision == 3
    # An opt-out keeps the lead and channels in their own scopes; none of them reads as consent.
    kept = index(shapes.c_on(minutes=45), shapes.b_off(), shapes.channels(push='on', email='on'))
    assert contract.consent(kept, DEPT, STAFF).minutes == 45 and contract.lead_minutes(kept, DEPT, STAFF) is None
    assert not any(contract.would_send(kept, DEPT, STAFF, name) for name in contract.CHANNELS)


def test_records_of_another_department_or_identity_never_count():
    built = index(shapes.cross_tenant(), shapes.minutes_only(identity_id=shapes.OTHER))
    assert contract.consent(built, DEPT, STAFF).state == 'unset'
    assert contract.department_range(built, DEPT).state == 'default'
    assert {name: contract.channel(built, DEPT, STAFF, name).source for name in contract.CHANNELS} == {
        PUSH: 'fallback', EMAIL: 'fallback'}
    assert contract.lead_minutes(built, shapes.OTHER_DEPARTMENT, STAFF) == 15
    assert contract.consent(built, DEPT, shapes.OTHER).state == 'paused'
    sent = shapes.work('sent', delivered=True, department_id=shapes.OTHER_DEPARTMENT)
    assert contract.works([sent], DEPT, [sent.event_key]) == {sent.event_key: 'absent'}


@pytest.mark.parametrize('edit', sorted(shapes.VERSION_EDITS))
def test_version_json_edits_omitted_maps_and_undo_targets_never_reach_retained_state(edit):
    definition = shapes.VERSION_EDITS[edit]
    undo_target = shapes.legacy_with_reminder(definition)
    policy = shapes.legacy_policy_with_reminder({}, shapes.DEFAULT_RANGE)
    before = deepcopy((definition, undo_target, policy))
    for source in (definition, undo_target):
        assert shapes.hidden(contract.PREFERENCE, contract.strip(contract.PREFERENCE, source)) == {}
    assert shapes.hidden(contract.POLICY, contract.strip(contract.POLICY, policy)) == {}
    assert (definition, undo_target, policy) == before  # strip copies; inputs untouched
    records = shapes.c_on() + shapes.channels(push='off')
    readings = contract.readings(contract.RetainedIndex(records), DEPT, [STAFF])
    with pytest.raises(TypeError):
        contract.RetainedIndex(records + [undo_target])  # version JSON is never retained input
    assert contract.readings(contract.RetainedIndex(records), DEPT, [STAFF]) == readings


def test_batch_lookups_are_bounded_but_fixture_construction_is_not():
    many = [record for n in range(contract.LOOKUP_LIMIT + 1) for record in shapes.c_on(identity_id=f'identity-{n}')]
    before = deepcopy(many)
    built = contract.RetainedIndex(many)  # fixture construction stands in for the table: no bound, not a query
    names = [f'identity-{n}' for n in range(contract.LOOKUP_LIMIT)]
    assert all(found.state == 'on' for found in contract.consents(built, DEPT, names).values())
    assert len(contract.readings(built, DEPT, names)) == contract.LOOKUP_LIMIT
    for lookup in (contract.consents, contract.readings):
        with pytest.raises(ValueError):
            lookup(built, DEPT, names + [f'identity-{contract.LOOKUP_LIMIT}'])
    keys = [f'duty_reminder:key-{n}' for n in range(contract.LOOKUP_LIMIT + 1)]
    assert len(contract.works([], DEPT, keys[:-1])) == contract.LOOKUP_LIMIT
    with pytest.raises(ValueError):
        contract.works([], DEPT, keys)
    # Fixture rows are indexed once, then read per key; a refused batch reads no row at all.
    rows = [shapes.work(key=key) for key in keys] + [shapes.work('sent', key=key, delivered=True,
                                                                 department_id=shapes.OTHER_DEPARTMENT) for key in keys]
    assert set(contract.works(rows, DEPT, keys[:-1]).values()) == {'pending'}

    def unread():
        raise AssertionError('a refused batch read a row')
        yield
    with pytest.raises(ValueError):
        contract.works(unread(), DEPT, keys)
    assert many == before
    with pytest.raises(TypeError):
        contract.RetainedIndex([{'setting': contract.CONSENT, 'revision': 1, 'value': 'on'}])


def test_activation_cutoff_is_the_current_active_record_and_anything_unclear_is_inactive():
    first, second = shapes.CHANGED_AT, shapes.CHANGED_AT + timedelta(hours=1)
    act = shapes.activation
    assert contract.activated_at([]) is None
    assert contract.activated_at([act(1, 'active', first)]) == first
    assert contract.activated_at([act(1, 'active', first), act(2, 'inactive', second)]) is None  # C -> B
    # B -> C: a fresh activation is a fresh cutoff, never the first one.
    assert contract.activated_at([act(1, 'active', first), act(2, 'inactive', first), act(3, 'active', second)]) == second
    for broken in ([act(1, 'active', first), act(1, 'inactive', second)], [act(1, 'on', first)],
                   [act(0, 'active', first)], [act(True, 'active', first)],
                   [act(1, 'active', first.replace(tzinfo=None))]):
        assert contract.activated_at(broken) is None


def test_work_reads_deduplicate_by_key_and_keep_uncertain_work_final():
    key = shapes.work().event_key

    def found(*rows):
        return contract.works(rows, DEPT, [key])[key]

    assert found() == 'absent'
    assert found(shapes.work('queued')) == found(shapes.work('retry')) == 'pending'
    assert found(shapes.work('superseded', last_error=contract.OFF_CANCELLED)) == 'reusable'
    assert found(shapes.work('superseded', delivered=True)) == 'settled'
    assert found(shapes.work('sent', delivered=True)) == found(shapes.work('available_in_app')) == 'settled'
    assert found(shapes.work('failed', last_error=contract.UNCONFIRMED)) == 'uncertain'
    assert found(shapes.work('superseded', last_error=contract.UNCONFIRMED)) == 'uncertain'
    assert found(shapes.work('queued'), shapes.work('superseded')) == AMBIGUOUS  # one key, two rows
    assert found(shapes.work(None)) == AMBIGUOUS
    readings = ('absent', 'reusable', 'pending', 'settled', 'uncertain', AMBIGUOUS)
    assert [contract.may_create(reading) for reading in readings] == [True, True, False, False, False, False]


def test_deliverable_needs_explicit_consent_its_revision_a_fresh_activation_and_future_eligible_work():
    on = read(shapes.c_on(revision=3))
    activated = on.changed_at + timedelta(minutes=5)
    due = activated + timedelta(minutes=10)
    start = due + timedelta(minutes=30)
    payload = {contract.PAYLOAD_CONSENT_REVISION: 3}

    def ok(payload=payload, current=on, *, due_at=due, duty_start=start, now=due, activated_at=activated,
           eligible=True):
        return contract.deliverable(payload, current, due_at=due_at, duty_start=duty_start, now=now,
                                    activated_at=activated_at, eligible=eligible)

    assert ok() and ok(now=start - timedelta(seconds=1))
    assert not ok(now=start) and not ok(now=start + timedelta(minutes=1))  # the duty has started
    assert not ok(now=due - timedelta(seconds=1))  # not yet due
    assert not ok(eligible=False) and not ok(eligible=1)
    # No late or replay grace: work due before the current activation, or before the opt-in, is dropped.
    assert not ok(due_at=activated - timedelta(seconds=1), now=activated)
    assert not ok(activated_at=None) and not ok(activated_at=activated.replace(tzinfo=None))
    late_opt_in = read(shapes.c_on(revision=3, changed_at=due + timedelta(seconds=1)))
    assert not ok(current=late_opt_in, now=due + timedelta(seconds=1))
    # Missing, zero, stale or non-integer revisions refuse; minutes alone, an off and ambiguity never deliver.
    for stale in ({}, {contract.PAYLOAD_CONSENT_REVISION: 0}, {contract.PAYLOAD_CONSENT_REVISION: 2},
                  {contract.PAYLOAD_CONSENT_REVISION: True}, {contract.PAYLOAD_CONSENT_REVISION: '3'}):
        assert not ok(stale)
    assert not ok({contract.PAYLOAD_CONSENT_REVISION: 0}, read(shapes.minutes_only()))
    assert not ok(current=read(shapes.c_on(revision=2), shapes.b_off(revision=3)))
    assert not ok(current=contract.Consent(AMBIGUOUS, 30, 3, on.changed_at))


def test_b_to_a_to_b_is_allowed_only_before_any_live_opt_in_and_a_changes_nothing_b_reads():
    records = shapes.minutes_only() + shapes.b_off(revision=1)
    before = contract.RetainedIndex(records)
    assert not before.ever_opted_in()
    assert contract.transition_allowed('B', 'A', ever_opted_in=before.ever_opted_in())
    assert contract.transition_allowed('A', 'B', ever_opted_in=before.ever_opted_in())
    # A writes no retained record, so B reads exactly what it left.
    assert contract.readings(contract.RetainedIndex(records), DEPT, [STAFF]) == contract.readings(before, DEPT, [STAFF])
    after = contract.RetainedIndex(shapes.c_on() + shapes.b_off())
    assert after.ever_opted_in() and not contract.transition_allowed('B', 'A', ever_opted_in=after.ever_opted_in())


@pytest.mark.parametrize('off_in_b', [False, True], ids=['consent kept', 'off in B'])
def test_from_b_a_pre_live_b_a_b_then_b_c_b_c_keeps_retained_state_needs_a_fresh_cutoff_and_never_replays(off_in_b):
    """Standalone synthetic history that starts in B: a pre-live B -> A -> B, then B -> C -> B -> C, then the forbidden
    C -> A. Legacy version JSON edits in every release reach no retained record. Not storage: a later B replaces this
    with a real history under independent review."""
    def at(hours, minutes=0):
        return shapes.CHANGED_AT + timedelta(hours=hours, minutes=minutes)

    rev = contract.PAYLOAD_CONSENT_REVISION
    # B: an explicit off with a kept lead, personal channel overrides over department defaults; never active.
    records = (shapes.minutes_only(45) + shapes.b_off(revision=1, changed_at=at(0))
               + shapes.channels(push='off', email='on') + shapes.defaults(push='on', email='off'))
    activations, rows = [], []

    def now_read():
        built = contract.RetainedIndex(records)
        return built, contract.readings(built, DEPT, [STAFF])[STAFF]

    def legacy_edits():
        """Ordinary saves and Undo targets in A, B or C: version JSON only, stripped to the legacy shape."""
        before = now_read()[1]
        for edit in shapes.VERSION_EDITS.values():
            for source in (edit, shapes.legacy_with_reminder(edit)):
                assert shapes.hidden(contract.PREFERENCE, contract.strip(contract.PREFERENCE, source)) == {}
        assert now_read()[1] == before
        return before

    def sends(current, due, *, revision, now=None, start=None):
        return contract.deliverable({rev: revision}, current, due_at=due, duty_start=start or due + timedelta(minutes=45),
                                    now=now or due, activated_at=contract.activated_at(activations), eligible=True)

    started = legacy_edits()
    assert (started.consent.state, started.consent.minutes, started.lead) == ('off', 45, None)
    hidden_channels = {name: (found.state, found.source) for name, found in started.channels.items()}
    assert hidden_channels == {PUSH: ('off', 'personal'), EMAIL: ('on', 'personal')}

    # Pre-live B -> A -> B: allowed while nobody ever opted in; A writes nothing B reads.
    built, _ = now_read()
    assert not built.ever_opted_in()
    assert contract.transition_allowed('B', 'A', ever_opted_in=False)
    assert contract.transition_allowed('A', 'B', ever_opted_in=False)
    assert legacy_edits() == started

    # B -> C: activation, then a fresh opt-in after it. One reminder goes on the channel left on; its key settles.
    assert contract.transition_allowed('B', 'C', ever_opted_in=built.ever_opted_in())
    activations.append(shapes.activation(1, 'active', at(1)))
    records += shapes.c_reopt_in(revision=2, changed_at=at(1, 5))
    built, on = now_read()
    assert legacy_edits() == on and (on.consent.state, on.consent.revision, on.lead) == ('on', 2, 45)
    assert [contract.would_send(built, DEPT, STAFF, name) for name in (PUSH, EMAIL)] == [False, True]
    assert sends(on.consent, at(2), revision=2)
    first = shapes.work('sent', key='duty_reminder:first', delivered=True, revision=2, due_at=at(2))
    rows.append(first)

    # C -> B: deactivation, optionally an explicit off. Work queued for the gap stays pending and is never sent in B.
    assert contract.transition_allowed('C', 'B', ever_opted_in=True)
    activations.append(shapes.activation(2, 'inactive', at(3)))
    if off_in_b:
        records += shapes.b_off(revision=3, changed_at=at(3, 5))
    gap = shapes.work('queued', key='duty_reminder:gap', revision=2, due_at=at(4))
    rows.append(gap)
    kept = legacy_edits()
    assert contract.activated_at(activations) is None and not sends(kept.consent, at(4), revision=2)
    assert (kept.consent.state, kept.consent.minutes, kept.lead) == (('off', 45, None) if off_in_b else ('on', 45, 45))
    assert {name: (found.state, found.source) for name, found in kept.channels.items()} == hidden_channels

    # B -> C again: a fresh activation cutoff and, after an off, a fresh opt-in at a new revision.
    assert contract.transition_allowed('B', 'C', ever_opted_in=True)
    activations.append(shapes.activation(3, 'active', at(5)))
    if off_in_b:
        records += shapes.c_reopt_in(revision=4, changed_at=at(5, 5))
    built, again = now_read()
    cutoff = contract.activated_at(activations)
    assert legacy_edits() == again and cutoff == at(5)  # never the first activation
    revision = 4 if off_in_b else 2
    assert (again.consent.state, again.consent.revision, again.lead) == ('on', revision, 45)
    assert {name: (found.state, found.source) for name, found in again.channels.items()} == hidden_channels
    # No replay: work due in the gap or before the fresh cutoff never sends, even at the current revision and with the
    # duty still ahead.
    for due in (gap.due_at, cutoff - timedelta(seconds=1)):
        assert not sends(again.consent, due, revision=revision, now=cutoff + timedelta(minutes=1), start=at(7))
    assert not sends(again.consent, at(6), revision=1)
    if off_in_b:
        assert not sends(again.consent, at(6), revision=2)  # the pre-off revision never revives
    found = contract.works(rows, DEPT, [first.event_key, gap.event_key])
    assert found == {first.event_key: 'settled', gap.event_key: 'pending'}
    assert not any(map(contract.may_create, found.values()))  # neither key is created a second time
    assert sends(again.consent, at(6), revision=revision)

    # C -> A is forbidden, directly or through B, once anyone opted in.
    assert built.ever_opted_in()
    assert not contract.transition_allowed('C', 'A', ever_opted_in=True)
    assert not contract.transition_allowed('C', 'A', ever_opted_in=False)
    assert not contract.transition_allowed('B', 'A', ever_opted_in=built.ever_opted_in())
