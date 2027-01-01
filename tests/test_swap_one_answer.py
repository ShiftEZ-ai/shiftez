"""One answer when a colleague can't take a duty: staff read the same reply for every check, a coordinator reads which one it was."""
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from .governance_support import identity
from .test_staff_swaps import accepted, fixed_clock  # noqa: F401 (autouse clock)

DAY, RETURN = '2026-10-05', '2026-10-09'
ANSWER = {'eligible': False, 'message': "Can't take this duty.",
          'findings': [{'code': 'COLLEAGUE_NOT_FREE', 'message': "Can't take this duty."}]}
# One colleague for each check, by the code a coordinator reads; the last two fail two checks at once.
CHECKS = ('RESTRICTION', 'TIME_OVERLAP', 'MIN_REST', 'TRAVEL_BUFFER', 'MAX_DUTIES', 'MAX_HOURS', 'NOT_ELIGIBLE',
          'TIME_OVERLAP+NOT_ELIGIBLE', 'RESTRICTION+NOT_ELIGIBLE')


def at(day, start, end):
    return f'{day}T{start}:00+02:00', f'{day}T{end}:00+02:00'


def sign_in_name(name):
    return name.lower().replace('+', '-')


def colleague(h, name):
    """Somebody with the second person's ranks, skills and clinics, and a sign-in."""
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=h.seed['organisation_id'], display_name='Synthetic ' + name)
        db.add(person)
        db.flush()
        for model in (m.Membership, m.Eligibility, m.CapabilityGrant):
            for row in db.scalars(select(model).where(model.person_id == h.seed['people'][1])).all():
                db.add(model(person_id=person.id, **{c.key: getattr(row, c.key) for c in model.__table__.columns if c.key not in {
                    'id', 'person_id', 'created_at', 'updated_at', 'revision', 'insertion_order', 'sequence'}}))
        pid = person.id
    identity(h, sign_in_name(name), ['staff'], pid)
    return pid


def department(h, checks, agree=None):
    """The reader's duty and, for each check, one colleague who fails it and has a duty to give in return. `agree` runs on
    the published rota before anybody fails anything."""
    people = {name: colleague(h, name) for name in ('free', *checks)}
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Location).values(capacity=100))
        db.execute(update(m.Department).values(swap_open_offer_cap=100, swap_auto_prepare=False, swap_auto_publish=False))
    w = h.shift(h.workspace('Synthetic swap answers'), *at(DAY, '08:00', '12:00'), people=[h.seed['people'][0]])['workspace']
    beside = {'TIME_OVERLAP': ('09:00', '13:00', 1), 'MIN_REST': ('13:00', '15:00', 0), 'TRAVEL_BUFFER': ('12:30', '15:00', 1),
              'MAX_DUTIES': ('13:00', '14:00', 0)}
    for name in checks:
        for code, (start, end, place) in beside.items():
            if code in name:
                w = h.shift(w, *at(DAY, start, end), people=[people[name]], location=place, service=1)['workspace']  # a clinic nobody here loses
    for pid in people.values():
        w = h.shift(w, *at(RETURN, '08:00', '12:00'), people=[pid], location=1, service=1)['workspace']
    with transaction(h.app.state.engine, write=True) as db:  # those other duties are not for giving in return
        for row in db.scalars(select(m.Shift).where(m.Shift.workspace_id == w['id'])).all():
            row.locked = str(row.start.date()) == DAY and row.start.hour != 6
    publication = h.publish(h.detail(w)['workspace'])['publication_id']
    seats = {(p['person_id'], shift['start'][:10]): p['id'] for shift in h.get('coordinator', '/api/publications/' + publication)
             ['snapshot']['shifts'] for p in shift['participants'] if not shift['locked']}
    mine = seats[h.seed['people'][0], DAY]
    agreed = agree and agree(publication, mine, people, {name: seats[pid, RETURN] for name, pid in people.items()})
    for name in checks:
        only = {'person_id': people[name]}
        if 'NOT_ELIGIBLE' in name:
            with transaction(h.app.state.engine, write=True) as db:
                db.execute(update(m.Eligibility).where(m.Eligibility.person_id == people[name],
                                                       m.Eligibility.service_id == h.seed['services'][0]).values(ends_on=date(2026, 10, 2)))
        if 'RESTRICTION' in name:
            h.policy({'kind': 'restriction', 'weekdays': [0]}, only)
        if name == 'MIN_REST':
            h.policy({'kind': 'min_rest', 'hours': 11}, only)
        if name == 'TRAVEL_BUFFER':
            h.policy({'kind': 'travel_buffer', 'from_location_id': h.seed['locations'][0],
                      'to_location_id': h.seed['locations'][1], 'minutes': 60}, only)
        if name == 'MAX_DUTIES':
            h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, only)
        if name == 'MAX_HOURS':
            h.policy({'kind': 'max_hours', 'hours': 3, 'window': 'day'}, {**only, 'weekdays': [0]})
    return publication, mine, people, agreed


def soon():
    return (m.now() + timedelta(days=1)).isoformat()


def refused(reply):
    return {key: value for key, value in reply.items() if key != 'correlation_id'}


@pytest.mark.timeout(240)
@pytest.mark.parametrize('kind', ['give', 'exchange'])
def test_choosing_and_offering_give_one_answer(h, kind):
    publication, mine, people, _ = department(h, CHECKS)
    path = f'/api/swaps/options?assignment_id={mine}&kind={kind}'
    identity(h, 'also_coordinator', ['staff', 'coordinator'], h.seed['people'][0])
    exact = {row['id']: row for row in h.get('also_coordinator', path)['recipients']}
    identity(h, 'also_approver', ['staff', 'approver'], h.seed['people'][0])
    assert {row['id']: row for row in h.get('also_approver', path)['recipients']} == exact
    assert exact[people['MIN_REST']]['message'] == 'This swap leaves too little rest between duties.'
    rows = {row['id']: row for row in h.get('staff', path)['recipients']}
    assert {pid: row['eligible'] for pid, row in rows.items()} == {pid: row['eligible'] for pid, row in exact.items()}
    assert rows[people['free']]['eligible'] is True, exact[people['free']]
    offer = {'kind': kind, 'publication_id': publication, 'assignment_id': mine, 'expires_at': soon(), 'reason': 'Synthetic question'}
    for name in CHECKS:
        pid = people[name]
        assert set(name.split('+')) <= {f['code'] for f in exact[pid]['findings']}, name
        assert {key: value for key, value in rows[pid].items() if key not in {'id', 'display_name'}} == ANSWER, name
        assert refused(h.command('staff', 'swap.offer', {**offer, 'recipient_person_id': pid}, status=422)) == {'error': {
            'code': 'SWAP_INELIGIBLE', 'message': ANSWER['message'], 'details': {'findings': ANSWER['findings']}}}, name
    # With one of them as the only colleague there is: the headline, and an offer to everybody.
    said = set()
    for name in CHECKS:
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Identity).where(m.Identity.person_id.is_not(None)).values(
                disabled=m.Identity.person_id.not_in([people[name], h.seed['people'][0]])))
        whole = h.get('staff', path)
        assert whole['no_eligible_recipients_reason'] == swaps.UNKNOWN_AUDIENCE_REASON, name
        everybody = refused(h.command('staff', 'swap.offer', {**offer, 'recipient_person_id': None}, status=422))
        said.add(json.dumps([whole, everybody]).replace(people[name], '-').replace('Synthetic ' + name, '-'))
    assert len(said) == 1


@pytest.mark.timeout(240)
def test_the_steps_after_the_offer_give_the_same_answer_and_own_reasons_stay(h):
    # Another duty cannot come later on the same published rota: a new version ends the offer.
    checks = [name for name in CHECKS if 'TIME_OVERLAP' not in name]

    def agree(publication, mine, people, back):
        given, received = {}, {}
        for name in checks:
            who = sign_in_name(name)
            asked = {'publication_id': publication, 'expires_at': soon(), 'reason': 'Synthetic question'}
            row = h.command('staff', 'swap.offer', {**asked, 'kind': 'give', 'assignment_id': mine, 'recipient_person_id': people[name]})['swap']
            given[name] = h.command(who, 'swap.accept', {'reason': 'Synthetic answer'}, row['id'], row['revision'])['swap']
            received[name] = h.command(who, 'swap.offer', {**asked, 'kind': 'exchange', 'assignment_id': back[name],
                                                           'recipient_person_id': h.seed['people'][0]})['swap']
        return given, received
    _, mine, people, (given, received) = department(h, checks, agree)
    error = {'error': {'code': 'SWAP_INELIGIBLE', 'message': ANSWER['message'], 'details': {'findings': ANSWER['findings']}}}
    for name in checks:
        [choice] = h.get('staff', '/api/swaps/options?swap_id=' + received[name]['id'])['assignments']
        assert {key: choice[key] for key in ANSWER} == ANSWER, name
        for kind, row, payload in (('swap.counteroffer', received[name], {'assignment_id': mine}), ('swap.confirm', given[name], {})):
            assert refused(h.command('staff', kind, {**payload, 'reason': 'Synthetic answer'}, row['id'], row['revision'],
                                     status=422)) == error, (name, kind)
    # The person it is about reads their own reason.
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, given['MIN_REST']['publication_id'])
        for name in checks:
            own = swaps.Eligibility(db, publication, reader=people[name]).recipient(mine, people[name], kind='give')
            assert set(name.split('+')) <= {f['code'] for f in own['findings']}, name


ASK = {'code': 'SWAP_INELIGIBLE', 'message': "This swap can't go ahead. The coordinator has the details."}
SAID = 'Synthetic words for the coordinator'
STORED = {'a check': {'code': 'VALIDATION_FAILED', 'message': SAID}, 'an unknown code': {'code': 'FUTURE_CHECK', 'message': SAID},
          'another key': {'error_code': 'SWAP_EXPIRED', 'message': SAID}, 'no text as code': {'code': ['SWAP_EXPIRED'], 'message': SAID},
          'nested': {'error': {'code': 'SWAP_EXPIRED', 'message': SAID}}, 'plain words': SAID, 'a list': [SAID], 'empty': {}, 'nothing': None}


def reader(*roles):
    return SimpleNamespace(permits=lambda *names: bool({*roles} & {*names}))


@pytest.mark.parametrize('stored', STORED.values(), ids=STORED)
@pytest.mark.parametrize('step', ['prepare_refusal', 'publish_refusal'])
def test_a_refused_change_sends_the_two_people_to_the_coordinator(stored, step):
    kept = {step: stored}
    shown = ASK if stored is not None else None  # nothing there: it was not refused
    assert swaps.read_swap_result(reader('staff'), kept)[step] == shown
    for key in ('swap', 'undone'):  # the reply to a command, also when it is read again
        assert swaps.read_command_result(reader('staff'), {key: kept})[key][step] == shown
    assert swaps.staff_refusal(stored) == ASK
    assert swaps.read_swap_result(reader('staff', 'approver'), kept) == kept


@pytest.mark.parametrize('code', sorted(swaps.STAFF_REFUSALS))
def test_a_reason_about_the_swap_itself_is_said_in_fixed_words(code):
    stored = {'code': code, 'message': SAID, 'details': {'findings': [{'code': 'MIN_REST', 'message': SAID}]}}
    shown = swaps.staff_refusal(stored)
    assert shown == {'code': code, 'message': swaps.STAFF_REFUSALS[code]} and SAID not in str(shown)
    assert swaps.staff_refusal(shown) == shown


def test_the_history_of_a_refused_change_reads_the_same(h):
    """Every stored shape, in the swap's own events and in the request's history."""
    row, _ = accepted(h, 'give')
    with transaction(h.app.state.engine, write=True) as db:
        for step in ('prepare_refused', 'publish_refused'):
            for stored in STORED.values():
                db.add(m.SwapEvent(swap_id=row['id'], actor_id=h.seed['identities']['coordinator'], action=step, reason=SAID,
                                   pair_hash=swaps.pair_hash(db.get(m.SwapRequest, row['id'])), detail=stored))
    whole = h.get('staff', '/api/swaps/' + row['id'])
    events = [event for event in whole['events'] if event['action'].endswith('_refused')]
    assert len(events) == 2 * len(STORED)
    assert all(event['detail'] == ASK and event['reason'] == ASK['message'] for event in events)
    history = h.get('staff', '/api/requests/all?id=' + row['id'])
    assert [e['reason'] for e in history['history'] if e['action'].endswith('_refused')] == [ASK['message']] * len(events)
    assert SAID not in json.dumps([whole, history, h.get('staff', '/api/swaps')])
    exact = [event for event in h.get('approver', '/api/swaps/' + row['id'])['events'] if event['action'].endswith('_refused')]
    assert [event['reason'] for event in exact] == [SAID] * len(events)
