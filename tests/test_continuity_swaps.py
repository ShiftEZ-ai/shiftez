"""A workbook identifies a live exchange. Only the participants can give consent."""
from datetime import datetime, timedelta

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

from .clock_support import freeze_clock
from .governance_support import identity, swap_automation, transition
from .test_continuity_api import download, edited, issued, pool, preview  # noqa: F401
from .test_one_agreed_swap_per_duty import offer as offer_to
from .test_published_sessions_unchanged import statements
from .test_schedule_export import published_source
from .unit_seed import fast_publish, fast_shift, fast_workspace


def exchange(h, source, shifts):
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    swap_automation(h, prepare=False, publish=False)
    data = edited(download(h, source), H2='Se', I2='Replace', H3='Fi', I3='Replace')
    first, second = (shift['participants'][0]['id'] for shift in shifts)
    return data, first, second


def offer(h, source, assignment, *, reverse=False):
    return h.command('staff_two' if reverse else 'staff', 'swap.offer', {
        'kind': 'exchange', 'publication_id': source['id'], 'assignment_id': assignment,
        'recipient_person_id': h.seed['people'][0 if reverse else 1],
        'expires_at': (m.now() + timedelta(hours=2)).isoformat(), 'reason': 'Private offer note'})['swap']


def test_return_links_only_the_live_pair_and_never_acts_for_staff(issued, monkeypatch):
    h, source, shifts = issued
    data, first, second = exchange(h, source, shifts)

    def counts():
        with transaction(h.app.state.engine) as db:
            return tuple(db.scalar(select(func.count()).select_from(model)) for model in
                         (m.SwapRequest, m.SwapEvent, m.Outbox, m.Workspace, m.Publication, m.PublicationChangeList))

    before = counts()
    unmatched = preview(h, data)
    assert not unmatched['changed'] and len(unmatched['held']) == 2
    assert all(row['code'] == 'swap_unconfirmed' and row['swap_id'] is None for row in unmatched['held'])
    assert 'Requests' in unmatched['swap_steps'] and 'confirm' in unmatched['swap_steps']
    assert all(name not in unmatched['swap_steps'] for name in ('First', 'Second'))
    assert counts() == before
    offered = offer(h, source, second, reverse=True)
    assert preview(h, data) == unmatched
    answered = transition(h, offered, 'counteroffer', 'staff', {'assignment_id': first})['swap']

    def linked(swap):
        before = counts()
        result = preview(h, data)
        assert result == preview(h, data)
        assert counts() == before
        assert not result['changed'] and result['swap_steps'] is None
        assert 'Private offer note' not in str(result) and first not in str(result) and second not in str(result)
        assert [(row['swap_id'], row['status'], row['required_decision']) for row in result['held']] == [
            (swap['id'], 'pending', None)] * 2
        item = h.get('coordinator', '/api/requests/all?id=' + result['held'][0]['swap_id'])['item']
        assert item['id'] == swap['id'] and item['status'] == swap['status']
        return result['fingerprint']

    waiting = linked(answered)
    agreed = transition(h, answered, 'confirm', 'staff_two')['swap']
    confirmed = linked(agreed)
    assert len({waiting, confirmed, unmatched['fingerprint']}) == 3
    # Confirmed exchanges still wait for approval after their original offer deadline.
    with monkeypatch.context() as clock:
        freeze_clock(clock, datetime.fromisoformat(agreed['expires_at']))
        assert linked(agreed) == confirmed
    reopened = transition(h, agreed, 'undo', 'staff_two')['swap']
    assert reopened['id'] != agreed['id'] and linked(reopened) != waiting
    transition(h, reopened, 'withdraw', 'staff_two')
    assert all(row['swap_id'] is None for row in preview(h, data)['held'])


def test_another_agreement_holds_both_rows_without_identifying_the_other_swap(issued):
    h, source, shifts = issued
    data, _, second = exchange(h, source, shifts)
    identity(h, 'staff_three', ['staff'], h.seed['people'][2])
    other = offer_to(h, 'staff_two', source['id'], second, 'staff_three', 'give')['swap']
    accepted = transition(h, other, 'accept', 'staff_three')['swap']
    assert preview(h, data)['swap_steps']
    agreed = transition(h, accepted, 'confirm', 'staff_two')['swap']
    refused = offer_to(h, 'staff_two', source['id'], second, 'staff', status=409)
    assert refused['error']['code'] == 'SWAP_DUTY_PROMISED'
    result = preview(h, data)
    assert result['swap_steps'] is None
    assert [(row['code'], row['swap_id']) for row in result['held']] == [('swap_check', None)] * 2
    assert all('Requests' in row['message'] for row in result['held'])
    assert all(private not in str(result) for private in (agreed['id'], 'Third', 'Private words'))
    transition(h, agreed, 'withdraw', 'staff_two')
    assert preview(h, data)['swap_steps']


def test_return_follows_a_prepared_swap_then_reads_publication_as_recorded(issued):
    h, source, shifts = issued
    data, first, second = exchange(h, source, shifts)
    answer = transition(h, offer(h, source, first), 'counteroffer', 'staff_two', {'assignment_id': second})['swap']
    agreed = transition(h, answer, 'confirm')['swap']
    prepared = transition(h, agreed, 'prepare', 'coordinator')
    review = preview(h, data)
    assert [(row['code'], row['swap_id']) for row in review['held']] == [('swap_agreed', agreed['id'])] * 2
    published = h.publish(prepared['workspace'])
    recorded = preview(h, data)
    assert recorded['target']['id'] == published['publication_id']
    assert not recorded['held'] and not recorded['changed'] and recorded['swap_steps'] is None
    assert [row['swap_id'] for row in recorded['recorded']] == [None, None]


def test_return_withholds_expired_revoked_and_ambiguous_links(issued, monkeypatch):
    h, source, shifts = issued
    data, first, second = exchange(h, source, shifts)
    swap = transition(h, offer(h, source, first), 'counteroffer', 'staff_two', {'assignment_id': second})['swap']
    assert preview(h, data)['held'][0]['swap_id'] == swap['id']
    with monkeypatch.context() as clock:
        freeze_clock(clock, datetime.fromisoformat(swap['expires_at']))
        assert all(row['swap_id'] is None for row in preview(h, data)['held'])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff_two']).disabled = True
    assert all(row['swap_id'] is None for row in preview(h, data)['held'])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff_two']).disabled = False
    transition(h, offer(h, source, second, reverse=True), 'counteroffer', 'staff', {'assignment_id': first})
    ambiguous = preview(h, data)
    assert ambiguous['swap_steps'] is None
    assert [(row['code'], row['swap_id']) for row in ambiguous['held']] == [('swap_check', None)] * 2


def test_no_offer_steps_when_exchange_disabled_or_either_duty_has_begun(issued, monkeypatch):
    h, source, shifts = issued
    data, _, _ = exchange(h, source, shifts)
    with monkeypatch.context() as clock:
        freeze_clock(clock, datetime.fromisoformat(shifts[0]['start']))
        started = preview(h, data)
        assert started['swap_steps'] is None and not started['changed']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).swap_kinds_allowed = ['give']
    assert preview(h, data)['swap_steps'] is None


def test_exact_return_duties_in_one_batch_and_only_in_their_department(pool):
    h = pool.prepare_test()
    with transaction(h.app.state.engine, write=True) as db:
        for pid, code in zip(h.seed['people'][:2], ['Fi', 'Se'], strict=True):
            db.get(m.Person, pid).short_code = code
        sibling = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic sibling')
        db.add(sibling)
        db.flush()
        department = sibling.id
    identity(h, 'other_coordinator', ['coordinator'], department=department)
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    workspace = fast_workspace(h)
    for day in range(4, 8):
        date = f'2026-10-{day:02}'
        workspace = fast_shift(h, workspace, date + 'T08:00:00+02:00', date + 'T12:00:00+02:00',
                               people=[h.seed['people'][day % 2]])['workspace']
    source = published_source(h, fast_publish(h, workspace)['publication_id'])
    content = download(h, source)
    shifts = h.get('coordinator', '/api/publications/' + source['id'])['snapshot']['shifts']
    a, b, c, d = (shift['participants'][0]['id'] for shift in shifts)
    one = transition(h, offer(h, source, a), 'counteroffer', 'staff_two', {'assignment_id': d})['swap']
    partial = preview(h, edited(content, H2='Se', I2='Replace', H3='Fi', I3='Replace', H5='Fi', I5='Replace'))
    assert [row['swap_id'] for row in partial['held']] == [one['id'], None, one['id']]
    assert partial['swap_steps'] is None
    complete = preview(h, edited(content, H2='Se', I2='Replace', H3='Fi', I3='Replace',
                                 H4='Se', I4='Replace', H5='Fi', I5='Replace'))
    assert [row['swap_id'] for row in complete['held']] == [one['id'], None, None, one['id']]
    assert complete['swap_steps']
    two = transition(h, offer(h, source, c), 'counteroffer', 'staff_two', {'assignment_id': b})['swap']

    def read(**rows):
        data = edited(content, H2='Se', I2='Replace', **rows)
        with statements(h.app.state.engine) as queries:
            result = preview(h, data)
        return [row['swap_id'] for row in result['held']], len(queries)

    assert read(H3='Fi', I3='Replace')[0] == [None, None]
    single, cost = read(H5='Fi', I5='Replace')
    assert single == [one['id'], one['id']]
    both, together = read(H3='Fi', I3='Replace', H4='Se', I4='Replace', H5='Fi', I5='Replace')
    assert both == [one['id'], two['id'], two['id'], one['id']]
    assert cost == together
    data = edited(content, H2='Se', I2='Replace', H5='Fi', I5='Replace')
    for who, status in [('other_coordinator', 404), ('staff', 403), ('approver', 403)]:
        denied = h.client(who).post(s.CONTINUITY_PREVIEW_PATH, files={'file': ('swap.xlsx', data)})
        assert denied.status_code == status and one['id'] not in denied.text
