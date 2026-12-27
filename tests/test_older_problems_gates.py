"""What a change of a published rota must never carry through beside older problems, and one answer on every page and at every step (#4952)."""
from datetime import timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity, swap_automation, transition
from .test_governed_leadership import line
from .test_resources_calendars import attach, calendar
from .test_older_problems_stop import MON, OK, Rota, WED, away_since_publication, before_the_duties, store, switch_older_problems  # noqa: F401

START, END = f'{MON}T08:00:00+02:00', f'{MON}T12:00:00+02:00'


def bumped(h, edit):
    with transaction(h.app.state.engine, write=True) as db:
        edit(db)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def amended(h, publication, session=0, *, reason='Change of plan', **values):
    """An amendment draft with one session edited by hand."""
    draft = h.workspace('Synthetic amendment', base=publication)
    row = sorted(h.detail(draft)['shifts'], key=lambda shift: shift['start'])[session]
    saved = h.command('coordinator', 'shift.update', {
        **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}, 'workspace_id': draft['id'],
        'shift_id': row['id'], 'override_reason': reason, 'participants': [{key: p[key] for key in ('person_id', 'start', 'end', 'team_lead')}
                                                                           for p in row['participants']], **values}, revision=draft['revision'], status=OK)
    assert 'error' not in saved, saved
    return saved


def submit(h, workspace, **payload):
    return h.command('coordinator', 'workspace.submit', {'reason': 'Review it', **payload}, workspace['id'], workspace['revision'], status=OK)


def new_codes(reply):
    return {(f['code'], f['person_id']) for f in reply['error']['details']['findings'] if f['severity'] == 'error' and not f.get('already_published')}


def test_a_change_that_repairs_one_rule_and_breaks_another_by_as_much_is_stopped(store):
    """One senior and one junior are asked since publication; the junior is there. A senior in their place meets one rule and breaks the other."""
    ranks = [store.configure('categories', {'name': name, 'starts_on': '2020-01-01'})['record']['id'] for name in ('Senior', 'Junior')]
    rota = Rota(store, duties=((MON, '08', '12', store.seed['people'][0]),))
    bumped(store, lambda db: [setattr(row, 'category_id', ranks[row.person_id == rota.tired])
                              for row in db.query(m.Membership).filter(m.Membership.person_id.in_(store.seed['people']))])
    for rank in ranks:
        store.policy({'kind': 'minimum_cover', 'minimum': 1}, {'category_id': rank})
    reply = rota.send(('replace', 0, {'person_id': rota.other}))
    assert 'error' in reply and new_codes(reply) == {('SCOPED_COVERAGE_GAP', None)}


def test_two_duties_without_the_one_between_them_are_too_far_apart_to_travel(store):
    """The way over the middle place takes an hour; the direct one, that nobody had to go, three."""
    first = store.get('admin', '/api/catalogues')['locations'][0]
    places = [first['id'], *(store.configure('locations', {'name': name, 'location_type_id': first['location_type_id'], 'starts_on': '2020-01-01'})[
        'record']['id'] for name in ('Middle site', 'Far site'))]
    for start, end, minutes in ((0, 1, 30), (1, 2, 20), (0, 2, 180)):
        store.policy({'kind': 'travel_buffer', 'minutes': minutes, 'from_location_id': places[start], 'to_location_id': places[end]})
    person, other = store.seed['people'][:2]
    store.seed['locations'] = places
    duty = store.configure('assignment_types', {'name': 'Clinic', 'starts_on': '2020-01-01', 'definition': {
        'purpose': 'staffed', 'requirements': [{'minimum': 0}]}})['record']['id']
    draft = store.workspace('Synthetic rota')
    for place, start, end in ((0, '08:00', '09:00'), (1, '10:00', '10:30'), (2, '11:30', '12:30')):
        draft = store.shift(draft, f'{MON}T{start}:00+02:00', f'{MON}T{end}:00+02:00', people=[person], location=place, typ=duty)['workspace']
    publication = store.publish(draft)['publication_id']
    store.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})  # an older problem of the same person
    _, middle, _ = sorted(store.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts'], key=lambda row: row['start'])
    change = {'shift_id': middle['id'], 'assignment_id': middle['participants'][0]['id'], 'reason': 'Change of plan'}
    made = store.command('coordinator', 'publication.change', {**change, 'kind': 'replace', 'person_id': other}, target=publication)
    refused = store.command('coordinator', 'publication.changes.submit', {'reason': 'Review it'}, target=publication,
                            revision=made['workspace']['revision'], status=OK)
    assert 'error' in refused and new_codes(refused) == {('TRAVEL_BUFFER', person)}
    # Reported absent there, the same person has it too: it is shown, and an absence is never held back.
    undone = store.command('coordinator', 'publication.change.undo', {'change_id': made['change']['id'], 'reason': 'Undo'}, target=publication,
                           revision=made['workspace']['revision'])
    away = store.command('coordinator', 'publication.change', {**change, 'kind': 'absence', 'absence_reason': 'Sick'}, target=publication,
                         revision=undone['workspace']['revision'])
    assert not [f['code'] for f in away['validation']['findings'] if f['severity'] == 'error' and not (f.get('from_absence') or f.get('already_published'))]
    assert {f['code'] for f in away['validation']['findings'] if f.get('from_absence')} == {'TRAVEL_BUFFER'}
    assert away['validation']['stopping_count'] == 0


def test_a_lead_who_may_not_lead_there_is_no_older_problem_in_another_place(store):
    first = store.get('admin', '/api/catalogues')['locations'][0]
    elsewhere = store.configure('locations', {'name': 'Other site', 'location_type_id': first['location_type_id'], 'starts_on': '2020-01-01'})['record']['id']
    lead, other = store.seed['people'][:2]
    draft = store.shift(store.workspace('Synthetic rota'), START, END, people=[{'person_id': lead, 'start': START, 'end': END, 'team_lead': True}])['workspace']
    publication = store.publish(draft)['publication_id']
    proposal = store.command('coordinator', 'rule.propose', {'catalogue_id': 'team_leads', 'catalogue_version': 1, 'reason': 'Only one may lead',
        'lines': [line(store.seed['type'], (other,), continuity='continuous')]})['record']
    store.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'}, proposal['id'], proposal['revision'])
    refused = submit(store, amended(store, publication, location_id=elsewhere)['workspace'])
    assert 'error' in refused and ('LEAD_NOT_QUALIFIED', lead) in new_codes(refused)


def test_a_change_with_an_accepted_gap_is_sent_and_every_list_can_be_read(store):
    rota = Rota(store, duties=((MON, '08', '12', store.seed['people'][0]), (WED, '08', '12', store.seed['people'][0])))
    store.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties', 'comparison': 'minimum', 'amount': 2}, {'person_id': rota.tired})
    saved = amended(store, rota.publication, participants=[{'person_id': rota.other, 'start': START, 'end': END}])
    gap, = [cause for cause in rota.causes(saved['workspace'], 'coordinator') if cause['level'] == 'must']
    assert gap['acknowledgeable']
    sent = submit(store, saved['workspace'], acknowledgements=[{'cause_id': gap['id'], 'reason': 'Accepted for this rota'}])
    assert 'error' not in sent, sent
    row = listed(store, sent['workspace'])
    assert row['status'] == 'submitted' and store.detail(sent['workspace'])['workspace']['status'] == 'submitted'


def listed(h, workspace):
    row, = [row for row in h.get('coordinator', '/api/workspaces')['workspaces'] if row['id'] == workspace['id']]
    return row


@pytest.mark.parametrize('stops', [True, False], ids=['switched on', 'switched off'])
def test_the_setting_as_the_change_is_sent_decides_and_every_page_says_so(store, stops):
    """Switched between the edit and the sending, then back again: until it is sent the setting of now holds, afterwards the one it was sent with."""
    rota = Rota(store)
    rota.stricter()
    rota.older_problems_stop(not stops)
    draft = amended(store, rota.publication, participants=[{'person_id': rota.third, 'start': START, 'end': END}])['workspace']

    def said(workspace):
        page, row = store.detail(workspace)['workspace'], listed(store, workspace)
        fix = store.get('coordinator', f"/api/workspaces/{workspace['id']}/fix-list")['summary']
        return page['validation']['stopping_count'], row['health']['summary']['fix_list']['summary']['must'], fix['must']
    assert said(draft) == ((0,) * 3 if stops else (1,) * 3)
    rota.older_problems_stop(stops)
    assert said(draft) == ((1,) * 3 if stops else (0,) * 3)
    sent = submit(store, draft)
    if stops:
        assert sent['error']['code'] == 'VALIDATION_FAILED'
        return
    assert 'error' not in sent, sent
    with transaction(store.app.state.engine) as db:
        assert db.get(m.Workspace, draft['id']).review_snapshot['older_problems_stop'] is stops
    rota.older_problems_stop(True)
    assert said(sent['workspace']) == (0,) * 3
    approved = store.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


@pytest.mark.parametrize('kind', ['give', 'exchange'])
@pytest.mark.parametrize('by_itself', [False, True], ids=['prepared by hand', 'prepared by itself'])
def test_with_the_setting_on_both_kinds_of_swap_wait_for_somebody_elses_older_problem(store, kind, by_itself):
    """A leave recorded since publication on a duty neither of the two has anything to do with (#5091): one answer for a gift and an exchange."""
    h = store
    mine, colleague, third = h.seed['people']
    rota = Rota(h, duties=((MON, '08', '12', mine), (WED, '08', '12', colleague), ('2026-10-08', '08', '12', third)))
    swap_automation(h, prepare=by_itself, publish=by_itself)
    identity(h, 'colleague', ['staff'], colleague)
    offered, back = (row['participants'][0]['id'] for row in rota.rows[:2])
    row = h.command('staff', 'swap.offer', {'publication_id': rota.publication, 'assignment_id': offered, 'recipient_person_id': colleague,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic swap', 'kind': kind})['swap']
    row = (transition(h, row, 'accept', 'colleague') if kind == 'give' else
           transition(h, row, 'counteroffer', 'colleague', {'assignment_id': back, 'reason': 'This one instead'}))['swap']
    away_since_publication(h, third, '2026-10-08')
    switch_older_problems(h, True)
    row = transition(h, row, 'confirm')['swap']
    if by_itself:
        with transaction(h.app.state.engine) as db:
            said, = [e.detail for e in db.query(m.SwapEvent).filter_by(swap_id=row['id']) if e.action == 'prepare_refused']
        assert said['code'] == 'SWAP_WAITS'
        return
    refused = h.command('coordinator', 'swap.prepare', {'reason': 'Prepare it', 'urgency': 'routine'}, target=row['id'], revision=row['revision'], status=OK)
    assert refused['error']['code'] == 'SWAP_INVALID'
    switch_older_problems(h, False)
    ready = h.command('coordinator', 'swap.prepare', {'reason': 'Prepare it', 'urgency': 'routine'}, target=row['id'], revision=row['revision'], status=OK)
    assert 'error' not in ready, ready


@pytest.mark.parametrize('reason', ['', 'Synthetic holiday'], ids=['no opening hours', 'closed with a reason'])
def test_a_replacement_in_a_session_closed_since_publication_says_what_has_to_change_first(store, reason):
    """Whoever was there may be reported absent; nobody new is sent there before the calendar or the duty is right."""
    rota = Rota(store)
    every_day = [{'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]} for day in range(7)]
    attach(store, calendar(store, week=every_day if reason else [row for row in every_day if row['weekday'] != 2],
                           overrides=[{'on': WED, 'label': reason}] if reason else None))
    refused = rota.send(('replace', 3, {'person_id': rota.third}))['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert 'Clinic, 7 Oct 2026: closed at that time. Change the opening calendar or the duty first.' in refused['message']
    assert reason in refused['message']
    assert {f['code'] for f in refused['details']['findings'] if f['severity'] == 'error' and not f.get('already_published')} == {'CALENDAR_CLOSED'}


def test_an_absence_in_a_session_closed_since_publication_is_sent(store):
    rota = Rota(store)
    attach(store, calendar(store, week=[]))
    sent = rota.send(('absence', 3, {'absence_reason': 'Sick'}))
    assert 'error' not in sent, sent
