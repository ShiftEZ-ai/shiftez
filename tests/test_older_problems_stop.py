"""A change to a published rota beside problems the rota had already, up to publication, and the department's setting (#4952)."""
from datetime import date, datetime, timedelta, timezone

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import ParticipantInput
from .clock_support import freeze_clock
from .governance_support import identity, swap_automation, transition
from .test_change_list_supervision import Published

MON, TUE, WED, FRI = ('2026-10-05', '2026-10-06', '2026-10-07', '2026-10-09')
OK = (200, 409, 422)


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
def store(request):
    return request.getfixturevalue(request.param)


@pytest.fixture(autouse=True)
def before_the_duties(monkeypatch):
    """The duties are still to come; the clock keeps running, so what happened first is recorded first."""
    real = m.clock_now
    ahead = datetime(2026, 9, 18, 10, tzinfo=timezone.utc) - real()
    freeze_clock(monkeypatch, lambda: real() + ahead)


def switch_older_problems(h, value, *, absence_can_publish_uncovered=None):
    me = h.get('admin', '/api/me')
    dept, org = me['department'], me['organisation']
    return h.command('admin', 'department.settings', {
        'department_name': dept['name'], 'department_revision': dept['revision'], 'organisation_name': org['name'], 'timezone': org['timezone'],
        'week_start': org['week_start'], 'weekend_days': dept['weekend_days'], 'leave_reason_display': dept['leave_reason_display'],
        **{key: dept[key] for key in ('swap_auto_prepare', 'swap_auto_publish')},  # a save without them switches both on
        'older_problems_stop': value,
        **({'absence_can_publish_uncovered': absence_can_publish_uncovered} if absence_can_publish_uncovered is not None else {}),
        'reason': 'Synthetic setting'}, target=dept['id'], revision=org['revision'])


class Rota:
    """One person with three short duties close together; a stricter rest came after publication. Two others have a duty each."""

    def __init__(self, h, minimum=0, duties=None):
        self.h = h
        self.tired, self.other, self.third = h.seed['people']
        self.duty = duty = h.configure('assignment_types', {'name': 'Clinic', 'starts_on': '2020-01-01', 'definition': {
            'purpose': 'staffed', 'requirements': [{'minimum': minimum}]}})['record']['id']
        rota = h.workspace('Synthetic rota')
        for day, start, end, person in duties or ((MON, '08', '12', self.tired), (MON, '20', '23', self.tired), (TUE, '08', '12', self.tired),
                                                  (WED, '08', '12', self.other), (FRI, '08', '12', self.third)):
            rota = h.shift(rota, f'{day}T{start}:00:00+02:00', f'{day}T{end}:00:00+02:00', people=person if isinstance(person, list) else [person], typ=duty)['workspace']
        self.publication = h.publish(rota)['publication_id']
        self.rows = sorted(h.get('coordinator', '/api/publications/' + self.publication)['snapshot']['shifts'], key=lambda r: r['start'])

    def stricter(self, **rule):
        self.h.policy(rule or {'kind': 'min_rest', 'hours': 10})

    def send(self, *changes):
        """Collects (kind, session, values) and sends them for review."""
        revision = None
        for kind, session, values in changes:
            reply = self.h.command('coordinator', 'publication.change', {'kind': kind, 'shift_id': self.rows[session]['id'], 'reason': 'Change of plan',
                **({} if kind == 'add' else {'assignment_id': self.rows[session]['participants'][0]['id']}), **values},
                target=self.publication, revision=revision, status=OK)
            assert 'error' not in reply, reply
            revision = reply['workspace']['revision']
        return self.h.command('coordinator', 'publication.changes.submit', {'reason': 'Review it'}, target=self.publication, revision=revision, status=OK)

    def causes(self, workspace, role='approver'):
        return self.h.get(role, f"/api/workspaces/{workspace['id']}/fix-list")['causes']

    def older_problems_stop(self, value):
        return switch_older_problems(self.h, value)


def test_a_change_beside_an_older_problem_reaches_publication_and_the_problem_is_named(store):
    rota = Rota(store)
    rota.stricter()
    # The tired person's own duty changes hands, so their other duties are checked again.
    sent = rota.send(('replace', 0, {'person_id': rota.third}))
    assert 'error' not in sent, sent
    older, = [cause for cause in rota.causes(sent['workspace']) if cause.get('already_published')]
    assert older['level'] == 'could' and rota.tired in older['person_ids']
    approved = store.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


def test_a_new_problem_stops_the_change_beside_an_older_one(store):
    rota = Rota(store)
    rota.stricter()
    # The other person gets the evening and the next morning: the same short rest, but it is theirs now.
    refused = rota.send(('replace', 1, {'person_id': rota.other}), ('replace', 2, {'person_id': rota.other}))['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert {f['person_id'] for f in refused['details']['findings'] if f['severity'] == 'error' and not f.get('already_published')} == {rota.other}


@pytest.mark.parametrize('uncovered', [False, True], ids=['cover_first', 'approver_confirms'])
def test_a_place_that_the_change_opens_is_not_older(store, uncovered):
    rota = Rota(store, minimum=1)
    switch_older_problems(store, False, absence_can_publish_uncovered=uncovered)
    reply = rota.send(('absence', 3, {'absence_reason': 'Sick'}))
    if not uncovered:
        refused = reply['error']
        assert refused['code'] == 'VALIDATION_FAILED'
        assert ['COVERAGE_GAP'] == [f['code'] for f in refused['details']['findings'] if f['severity'] == 'error' and not f.get('already_published')]
    else:
        assert 'error' not in reply, reply
        assert ['COVERAGE_GAP'] == [f['code'] for f in reply['validation']['findings'] if f['severity'] == 'error' and not f.get('already_published')]
        assert [i['source']['point_kind'] for i in reply['review_items']] == ['place']


def published(h, sent):
    approved = h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    return h.get('coordinator', '/api/publications/' + h.lifecycle(approved, 'publish')['publication_id'])['snapshot']['shifts']


@pytest.mark.parametrize('active', [False, True], ids=['archived', 'outside its dates'])
def test_an_absence_on_a_duty_type_that_is_no_longer_in_use_can_be_published(store, active):
    ward = Published(store)
    ward.issue(ward.definition(), [ward.trainee])
    ward.change(ward.definition(), active=active)
    if active:  # saving refuses dates that leave a session out; stored ones may still do so
        with transaction(store.app.state.engine, write=True) as db:
            db.get(m.AssignmentType, ward.duty['id']).ends_on = date(2026, 10, 2)
            db.get(m.Organisation, store.seed['organisation_id']).input_revision += 1
    sent = ward.send(ward.absent(ward.duty, ward.trainee))
    assert 'error' not in sent, sent
    older = [f for f in sent['workspace']['validation']['findings'] if f['severity'] == 'error']
    assert [(f['code'], f.get('already_published')) for f in older] == [('TYPE_INACTIVE', True)]
    now, = (row for row in published(store, sent) if row['assignment_type_id'] == ward.duty['id'])
    assert now['participants'] == []


@pytest.mark.parametrize('kind', ['cancel', 'absence'])
def test_a_change_passes_beside_supervision_it_does_not_affect(store, kind):
    ward = Published(store)
    ward.issue(ward.definition(), [ward.trainee], [ward.trainee])
    ward.change(ward.definition([ward.rank]))
    first, later = ward.rows(ward.duty)
    sent = ward.send({'kind': 'cancel', 'shift_id': first['id']} if kind == 'cancel' else ward.absent(ward.duty, ward.trainee))
    assert 'error' not in sent, sent
    older = [f for f in sent['workspace']['validation']['findings'] if f['severity'] == 'error']
    assert [(f['code'], datetime.fromisoformat(f['start']), f.get('already_published')) for f in older] == [
        ('SUPERVISION_GAP', datetime.fromisoformat(later['start']), True)]
    rows = sorted((row for row in published(store, sent) if row['assignment_type_id'] == ward.duty['id']), key=lambda row: row['start'])
    assert [bool(row['cancelled']) for row in rows] == [kind == 'cancel', False]
    assert [p['person_id'] for p in rows[1]['participants']] == [ward.trainee]


def test_with_the_setting_on_an_older_problem_stops_the_change_and_is_said_to_be_older(store):
    rota = Rota(store)
    rota.stricter()
    rota.older_problems_stop(True)
    refused = rota.send(('replace', 0, {'person_id': rota.third}))['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert 'older than your change' in refused['message'] and 'ask an admin' in refused['message']


@pytest.mark.parametrize('older_stops', [False, True], ids=['pass', 'stop'])
def test_an_absence_alone_passes_beside_older_problems_with_either_setting(store, older_stops):
    rota = Rota(store)
    rota.stricter()
    rota.older_problems_stop(older_stops)
    sent = rota.send(('absence', 0, {'absence_reason': 'Sick'}))
    assert 'error' not in sent, sent
    older, = [cause for cause in rota.causes(sent['workspace']) if cause.get('already_published')]
    assert older['level'] == 'could' and rota.tired in older['person_ids']
    assert published(store, sent)


@pytest.mark.parametrize('beside', [False, True], ids=['on another session', 'on the changed session'])
@pytest.mark.parametrize('rule, code', [
    ({'kind': 'min_rest', 'hours': 10}, 'MIN_REST'),
    ({'kind': 'max_hours', 'hours': 8, 'window': 'week'}, 'MAX_HOURS'),
    ({'kind': 'max_consecutive_days', 'maximum': 1}, 'CONSECUTIVE_DAYS'),
], ids=['rest', 'hours', 'days in a row'])
def test_an_older_problem_of_somebody_stops_only_a_change_of_a_session_they_are_on(store, rule, code, beside):
    """Their own rules are asked of the people on the changed sessions, with either setting: nobody else's older problem stops it."""
    tired, other, third = store.seed['people']
    rota = Rota(store, duties=((MON, '08', '12', tired), (MON, '20', '23', tired), (TUE, '08', '12', tired),
                               (FRI, '08', '12', [third, tired] if beside else third)))
    rota.stricter(**rule)
    seat = next(p['id'] for p in rota.rows[3]['participants'] if p['person_id'] == third)
    made = store.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': rota.rows[3]['id'], 'assignment_id': seat,
                         'person_id': other, 'reason': 'Change of plan'}, target=rota.publication)
    stopped = {(code, tired)} if beside else set()
    assert {(f['code'], f['person_id']) for f in made['workspace']['validation']['change_findings']} == stopped
    assert made['stopping'] == []

    def pending():
        return store.get('coordinator', f'/api/publications/{rota.publication}/pending-changes')

    def send():
        return store.command('coordinator', 'publication.changes.submit', {'reason': 'Review it'}, target=rota.publication,
                             revision=pending()['workspace']['revision'], status=OK)
    rota.older_problems_stop(True)
    assert {(f['code'], f['person_id']) for f in pending()['stopping']} == stopped
    if beside:
        refused = send()['error']
        assert refused['code'] == 'VALIDATION_FAILED' and 'older than your change' in refused['message']
        rota.older_problems_stop(False)
    sent = send()
    assert 'error' not in sent, sent
    assert published(store, sent)


@pytest.mark.parametrize('kind', ['absence', 'replace'])
def test_with_the_setting_on_an_absence_alone_passes_beside_a_limit_that_can_no_longer_be_checked(store, monkeypatch, kind):
    """The limit names nobody. Fewer duties never made it impossible to check; any other change is stopped by it."""
    from packages.domain import quotas
    rota = Rota(store)
    store.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 5,
                  'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'window_days': 1})
    rota.older_problems_stop(True)
    monkeypatch.setattr(quotas, 'MAX_ROWS', 2)
    sent = rota.send((kind, 3, {'absence_reason': 'Sick'} if kind == 'absence' else {'person_id': rota.third}))
    if kind == 'replace':
        assert sent['error']['code'] == 'VALIDATION_FAILED'
        assert [(f['code'], f['person_id']) for f in sent['error']['details']['findings'] if f['severity'] == 'error'] == [('QUOTA_SCOPE_LIMIT', None)]
        return
    assert 'error' not in sent, sent
    assert [(f['code'], f['person_id']) for f in store.detail(sent['workspace'])['workspace']['validation']['change_findings']
            if f['severity'] == 'error'] == [('QUOTA_SCOPE_LIMIT', None)]
    assert published(store, sent)


@pytest.mark.parametrize('older_stops', [False, True], ids=['pass', 'stop'])
@pytest.mark.parametrize('named', [False, True], ids=['nobody is named', 'somebody else is named'])
def test_a_supervisor_reported_absent_is_an_absence_alone_until_somebody_else_is_named(store, named, older_stops):
    """Their trainee stays without them: that is the absence itself. Whoever takes the trainee over is one more change."""
    from .test_published_supervision_notice import with_a_trainee
    from .test_published_supervisor_for_who_stays import absent
    h = store
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=False)
    h.policy({'kind': 'max_hours', 'hours': 1, 'window': 'week'}, {'person_id': here})  # broken since publication
    switch_older_problems(h, older_stops)
    made = absent(h, publication_id, duty, supervisor, {trainee: here} if named else None)
    assert [(f['code'], f['person_id'], f['already_published']) for f in made['workspace']['validation']['change_findings']
            if f['severity'] == 'error'] == [('MAX_HOURS', here, True)]
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review it'}, target=publication_id,
                     revision=made['workspace']['revision'], status=OK)
    assert ('error' in sent) == (named and older_stops), sent


@pytest.mark.parametrize('kind', ['absence', 'replace'])
@pytest.mark.parametrize('older_stops', [False, True], ids=['pass', 'stop'])
def test_a_rule_that_cannot_be_read_stops_every_change_whatever_the_setting_says(store, older_stops, kind):
    """It may be older than the change, and it is no finding that could be weighed: also an absence alone waits until it is solved."""
    from packages.contracts.schemas import RULE_DAMAGED_STOPS
    from .test_rule_damage import DAMAGE
    from .test_rule_damage import store as store_rule
    rota = Rota(store)
    rota.stricter()
    rota.older_problems_stop(older_stops)
    ident = store_rule(store, DAMAGE['unknown kind'])
    refused = rota.send((kind, 0, {'absence_reason': 'Sick'} if kind == 'absence' else {'person_id': rota.third}))['error']
    assert refused['code'] == 'VALIDATION_FAILED' and refused['message'].startswith(RULE_DAMAGED_STOPS)
    assert [(rule['rule_id'], rule['mandatory']) for rule in refused['details']['rule_notices']] == [(ident, True)]


def test_with_the_setting_on_an_absence_beside_another_change_is_stopped(store):
    rota = Rota(store)
    rota.stricter()
    rota.older_problems_stop(True)
    refused = rota.send(('absence', 0, {'absence_reason': 'Sick'}), ('replace', 3, {'person_id': rota.third}))['error']
    assert refused['code'] == 'VALIDATION_FAILED' and 'older than your change' in refused['message']


def test_an_absence_sent_back_and_edited_by_hand_is_no_longer_an_absence_alone(store):
    rota = Rota(store)
    rota.stricter()
    rota.older_problems_stop(True)
    sent = rota.send(('absence', 0, {'absence_reason': 'Sick'}))['workspace']
    draft = store.lifecycle(sent, 'reopen', 'approver')['workspace']
    row = next(row for row in store.detail(draft)['shifts'] if [p['person_id'] for p in row['participants']] == [rota.other])
    edited = store.command('coordinator', 'shift.update', {
        **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
        'workspace_id': draft['id'], 'shift_id': row['id'], 'override_reason': 'Change of plan',
        'participants': [{'person_id': rota.third, 'start': row['start'], 'end': row['end']}]}, revision=store.detail(draft)['workspace']['revision'])
    refused = store.lifecycle(edited['workspace'], 'submit', status=OK)
    assert refused['error']['code'] == 'VALIDATION_FAILED' and 'older than your change' in refused['error']['message']


def test_an_absence_beside_an_adjusted_rule_is_no_longer_an_absence_alone(store):
    rota = Rota(store)
    rota.stricter()
    limit = store.policy({'kind': 'max_duties', 'maximum': 9, 'window': 'week'})
    rota.older_problems_stop(True)
    sent = rota.send(('absence', 0, {'absence_reason': 'Sick'}))['workspace']
    draft = store.lifecycle(sent, 'reopen', 'approver')['workspace']
    adjusted = store.command('coordinator', 'workspace.rule_adjust', {'policy_id': limit['id'], 'mode': 'set', 'amount': 30, 'reason': 'Synthetic adjustment'},
                             draft['id'], store.detail(draft)['workspace']['revision'])
    refused = store.lifecycle(adjusted['workspace'], 'submit', status=OK)
    assert refused['error']['code'] == 'VALIDATION_FAILED' and 'older than your change' in refused['error']['message']


SEVEN_DAYS = [f'2026-10-{day:02}' for day in range(4, 11)]


def five_in_a_row(store):
    """One person works five days running, two others the next two; a run of two days asks for two days of rest since publication."""
    tired, other, third = store.seed['people']
    rota = Rota(store, duties=[(day, '08', '12', person) for day, person in zip(SEVEN_DAYS, [tired] * 5 + [other, third])])
    rota.stricter(kind='rest_after_duty_run', assignment_type_ids=[rota.duty], run_days=2, hours=48)
    return rota


@pytest.mark.parametrize('older_stops', [False, True])
def test_an_absence_passes_and_names_the_rest_it_leaves_too_short(store, older_stops):
    rota = five_in_a_row(store)
    rota.older_problems_stop(older_stops)
    sent = rota.send(('absence', 2, {'absence_reason': 'Sick'}))
    assert 'error' not in sent, sent
    left, = [cause for cause in rota.causes(sent['workspace']) if cause.get('from_absence')]
    assert left['level'] == 'could' and left['person_ids'] == [rota.tired] and not left.get('already_published')
    assert published(store, sent)


def test_a_duty_given_to_somebody_else_is_stopped_by_the_rest_it_leaves_too_short(store):
    rota = five_in_a_row(store)
    store.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})  # older, and it says nothing about the rest
    refused = rota.send(('replace', 2, {'person_id': rota.other}))['error']
    assert {f['code'] for f in refused['details']['findings'] if f['severity'] == 'error' and not f.get('already_published')} == {'REST_AFTER_DUTY_RUN'}


def test_the_coordinator_reads_how_many_problems_stop_the_change(store):
    """The page offers Send by these numbers: an older problem is shown, and counts only where the department wants that."""
    rota = Rota(store)
    rota.stricter()
    values = {'kind': 'replace', 'shift_id': rota.rows[3]['id'], 'assignment_id': rota.rows[3]['participants'][0]['id'], 'person_id': rota.third,
              'reason': 'Change of plan'}
    alone = store.command('coordinator', 'publication.change', values, target=rota.publication)
    assert alone['validation']['stopping_count'] == 0
    values = {'kind': 'replace', 'shift_id': rota.rows[0]['id'], 'assignment_id': rota.rows[0]['participants'][0]['id'], 'person_id': rota.third,
              'reason': 'Change of plan'}
    reply = store.command('coordinator', 'publication.change', values, target=rota.publication, revision=alone['workspace']['revision'])
    path = f'/api/publications/{rota.publication}/pending-changes'

    def read(change):
        return [f['code'] for f in change['must_fix']], [(f['code'], f['level']) for f in change['findings'] if f['severity'] == 'error']
    assert reply['validation']['stopping_count'] == 0 and read(reply['change']) == ([], [('MIN_REST', 'could')])
    pending = store.get('coordinator', path)
    assert pending['workspace']['validation']['stopping_count'] == 0 and read(pending['changes'][-1]) == ([], [('MIN_REST', 'could')])
    rota.older_problems_stop(True)
    pending = store.get('coordinator', path)
    assert pending['workspace']['validation']['stopping_count'] == 1 and read(pending['changes'][-1]) == (['MIN_REST'], [('MIN_REST', 'must')])


@pytest.mark.parametrize('uncovered', [False, True], ids=['cover_first', 'approver_confirms'])
def test_with_the_setting_on_an_open_place_follows_second_setting(store, uncovered):
    rota = Rota(store, minimum=1)
    rota.stricter()
    rota.older_problems_stop(True)
    switch_older_problems(store, True, absence_can_publish_uncovered=uncovered)
    reply = rota.send(('absence', 0, {'absence_reason': 'Sick'}))
    if not uncovered:
        refused = reply['error']
        assert refused['code'] == 'VALIDATION_FAILED'
        assert ['COVERAGE_GAP'] == [f['code'] for f in refused['details']['findings'] if f['severity'] == 'error' and not f.get('already_published')]
    else:
        assert 'error' not in reply, reply
        items = reply['review_items']
        assert [i['kind'] for i in items] == ['absence_open_point']
        assert items[0]['source']['point_kind'] == 'place'
        # Approver cannot approve without explicitly confirming the open place.
        assert store.lifecycle(reply['workspace'], 'approve', 'approver', status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
        approved = store.command('approver', 'workspace.approve', {
            'reason': 'Urgent open place confirmed',
            'decisions': [{'item_id': items[0]['id'], 'kind': 'absence_open_point', 'accept': True,
                           'evidence_hash': items[0]['source']['evidence_hash']}],
        }, reply['workspace']['id'], reply['workspace']['revision'])['workspace']
        assert 'publication_id' in store.lifecycle(approved, 'publish')


@pytest.mark.parametrize('now', [False, True])
def test_a_change_keeps_the_setting_it_was_sent_with(store, now):
    rota = Rota(store)
    if not now:
        rota.older_problems_stop(True)
    sent = rota.send(('replace', 0, {'person_id': rota.third}))['workspace']
    rota.older_problems_stop(now)
    with transaction(store.app.state.engine) as db:
        assert db.get(m.Workspace, sent['id']).review_snapshot['older_problems_stop'] is not now
        assert db.get(m.Workspace, sent['id']).status == 'submitted'
    assert 'error' not in store.lifecycle(sent, 'approve', 'approver', status=OK)


def test_a_rule_that_came_after_sending_is_compared_with_the_published_rota_again(store):
    """The rules are today's at every step: what the change makes worse stops it later too."""
    rota = Rota(store)
    sent = rota.send(('replace', 1, {'person_id': rota.other}), ('replace', 2, {'person_id': rota.other}))['workspace']
    rota.stricter()
    refused = store.lifecycle(sent, 'approve', 'approver', status=OK)
    assert 'error' in refused and refused['error']['code'] in {'STALE_INPUTS', 'VALIDATION_FAILED'}


def test_a_rule_that_came_after_the_approval_stops_what_the_change_makes_worse_at_publication(store):
    rota = Rota(store)
    sent = rota.send(('replace', 1, {'person_id': rota.other}), ('replace', 2, {'person_id': rota.other}))['workspace']
    approved = store.lifecycle(sent, 'approve', 'approver')['workspace']
    rota.stricter()
    refused = store.lifecycle(approved, 'publish', status=OK)
    assert 'error' in refused and refused['error']['code'] in {'STALE_INPUTS', 'VALIDATION_FAILED'}
    assert store.get('coordinator', '/api/publications/' + rota.publication)['snapshot']['shifts']


def tightened(h):
    """Six hours of rest when the rota was published, ten since."""
    rule = h.policy({'kind': 'min_rest', 'hours': 6})
    rota = Rota(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'hours': 10}}
        row.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    return rota


def of_another_rank(h):
    """The rule was there for one rank; everybody got that rank after publication."""
    rank = h.configure('categories', {'name': 'Rank with more rest', 'starts_on': '2020-01-01'})['record']['id']
    h.policy({'kind': 'min_rest', 'hours': 10}, {'category_id': rank})
    rota = Rota(h)
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.query(m.Membership).filter(m.Membership.person_id.in_(h.seed['people'])):
            row.category_id = rank
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    return rota


@pytest.mark.parametrize('since', [tightened, of_another_rank])
def test_a_rule_that_holds_for_the_published_duties_only_now_lets_an_older_problem_pass(store, since):
    rota = since(store)
    sent = rota.send(('replace', 0, {'person_id': rota.third}))
    assert 'error' not in sent, sent
    assert {(f['code'], f['person_id'], bool(f.get('already_published'))) for f in sent['workspace']['validation']['findings']
            if f['severity'] == 'error'} == {('MIN_REST', rota.tired, True)}
    assert published(store, sent)


@pytest.mark.parametrize('since', [tightened, of_another_rank])
def test_a_rule_that_holds_for_the_published_duties_only_now_stops_the_duties_a_change_gives(store, since):
    rota = since(store)
    refused = rota.send(('replace', 1, {'person_id': rota.other}), ('replace', 2, {'person_id': rota.other}))['error']
    new = {(f['code'], f['person_id']) for f in refused['details']['findings'] if f['severity'] == 'error' and not f.get('already_published')}
    assert refused['code'] == 'VALIDATION_FAILED' and new == {('MIN_REST', rota.other)}


def away_since_publication(h, person, day):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(person_id=person, department_id=h.seed['department_id'], kind='recorded_leave', private_reason='Leave',
                              recorded_by=h.seed['identities']['coordinator'], start=datetime.fromisoformat(f'{day}T00:00:00+02:00'),
                              end=datetime.fromisoformat(f'{day}T23:59:00+02:00')))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1


def test_an_absence_recorded_after_publication_is_older_for_the_duty_a_person_had(store):
    """Both checks read today's people, so the duty on that day passes beside a change of the same person's other duty."""
    rota = Rota(store)
    away_since_publication(store, rota.tired, TUE)
    sent = rota.send(('replace', 0, {'person_id': rota.third}))
    assert 'error' not in sent, sent


def test_an_absence_recorded_after_publication_stops_a_duty_given_to_that_person(store):
    rota = Rota(store)
    away_since_publication(store, rota.third, WED)
    refused = store.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': rota.rows[3]['id'], 'reason': 'Change of plan',
        'assignment_id': rota.rows[3]['participants'][0]['id'], 'person_id': rota.third}, target=rota.publication, status=OK)
    if 'error' not in refused:
        refused = store.command('coordinator', 'publication.changes.submit', {'reason': 'Review it'}, target=rota.publication,
                                revision=refused['workspace']['revision'], status=OK)
    assert 'error' in refused


def test_the_setting_is_in_the_department_with_undo_and_history(store):
    rota = Rota(store)
    assert store.get('admin', '/api/me')['department']['older_problems_stop'] is False
    saved = rota.older_problems_stop(True)
    # `previous` is what Undo puts back; this page's entries of the history have no Undo of their own.
    assert saved['department']['older_problems_stop'] is True and saved['previous']['older_problems_stop'] is False
    # Of the first save ever kept only the result is known (settings_history), so the second one is read.
    rota.older_problems_stop(False)
    entry = store.get('admin', '/api/settings/history?section=changes')['entries'][0]
    assert [(c['field'], c['was'], c['now']) for c in entry['changes']] == [('older_problems_stop', True, False)]


@pytest.mark.parametrize('kind', ['give', 'exchange'])
@pytest.mark.parametrize('older_stops', [False, True])
def test_colleagues_hand_over_a_duty_beside_an_older_problem(store, kind, older_stops):
    """The one who hands over keeps the short rest of the other two duties: older, so only the setting stops it, at the
    latest when the change is prepared: an offer reads the duties close to the ones that change hands."""
    rota = Rota(store)
    swap_automation(store, prepare=False, publish=False)
    identity(store, 'colleague', ['staff'], rota.third)
    rota.stricter()
    if older_stops:
        rota.older_problems_stop(True)
    mine, theirs = (rota.rows[n]['participants'][0]['id'] for n in (0, 4))
    row = store.command('staff', 'swap.offer', {'publication_id': rota.publication, 'assignment_id': mine, 'recipient_person_id': rota.third,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over', 'kind': kind}, status=OK)
    if 'error' not in row:
        accept = ('accept', None) if kind == 'give' else ('counteroffer', {'assignment_id': theirs, 'reason': 'This one instead'})
        row = transition(store, row['swap'], accept[0], 'colleague', accept[1], status=OK)
    for action, role in (('confirm', 'staff'), ('prepare', 'coordinator')):
        if 'error' not in row:
            row = transition(store, row['swap'], action, role, status=OK)
    if older_stops:
        assert row['error']['code'] in {'SWAP_INELIGIBLE', 'SWAP_INVALID', 'VALIDATION_FAILED'}
        return
    assert 'error' not in row, row
    prepared = row
    approved = store.lifecycle(store.lifecycle(prepared['workspace'], 'submit')['workspace'], 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


def test_an_agreed_swap_that_an_older_problem_stops_can_be_ended_or_goes_on_once_nothing_stops_it(store):
    """Prepared automatically; the short rest is far from the duty that changes hands, so only the preparation finds it."""
    rota = Rota(store)
    identity(store, 'colleague', ['staff'], rota.third)
    rota.stricter()
    rota.older_problems_stop(True)

    def agreed():
        row = store.command('staff', 'swap.offer', {'publication_id': rota.publication, 'assignment_id': rota.rows[0]['participants'][0]['id'],
            'recipient_person_id': rota.third, 'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over',
            'kind': 'give'})['swap']
        return transition(store, transition(store, row, 'accept', 'colleague')['swap'], 'confirm')['swap']

    for role, action in (('staff', 'withdraw'), ('colleague', 'withdraw'), ('coordinator', 'reject')):
        row = agreed()
        assert row['effective_status'] == 'accepted' and row['prepare_refusal']['message'] == 'Swaps wait until the rota has been corrected.'
        assert transition(store, row, action, role)['swap']['effective_status'] in {'withdrawn', 'rejected'}
    row = agreed()
    # Whoever repairs the rota reads the problem itself.
    refused = transition(store, row, 'prepare', 'coordinator', status=422)['error']
    assert {(f['code'], f['person_id']) for f in refused['details']['findings'] if f['severity'] == 'error'} == {('MIN_REST', rota.tired)}
    rota.older_problems_stop(False)
    assert transition(store, row, 'prepare', 'coordinator')['swap']['effective_status'] == 'reviewing'


def test_an_older_limit_passes_an_exchange_and_stops_a_fourth_duty(store):
    """Two duties a week are allowed and one person has three: still three after an exchange, four with a colleague's duty."""
    rota = Rota(store)
    swap_automation(store, prepare=False, publish=False)
    identity(store, 'giver', ['staff'], rota.other)
    identity(store, 'colleague', ['staff'], rota.third)
    rota.stricter(kind='max_duties', maximum=2, window='week')

    def offer(role, session, to, kind, status):
        return store.command(role, 'swap.offer', {'publication_id': rota.publication, 'assignment_id': rota.rows[session]['participants'][0]['id'],
            'recipient_person_id': to, 'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over', 'kind': kind},
            status=status)

    assert offer('giver', 3, rota.tired, 'give', 422)['error']['code'] == 'SWAP_INELIGIBLE'
    row = offer('staff', 0, rota.third, 'exchange', 200)['swap']
    row = transition(store, row, 'counteroffer', 'colleague', {'assignment_id': rota.rows[4]['participants'][0]['id'], 'reason': 'This one instead'})['swap']
    row = transition(store, row, 'confirm')['swap']
    sent = store.lifecycle(transition(store, row, 'prepare', 'coordinator')['workspace'], 'submit')['workspace']
    approved = store.lifecycle(sent, 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


@pytest.mark.parametrize('older_stops', [False, True])
def test_in_the_draft_an_exchange_passes_in_one_step_and_its_halves_say_so(store, older_stops):
    """Three duties where two are allowed. One step keeps three; the second half alone looks like one duty more."""
    rota = Rota(store)
    rota.stricter(kind='max_duties', maximum=2, window='week')
    if older_stops:
        rota.older_problems_stop(True)
    draft = store.workspace('Synthetic amendment', base=rota.publication)

    def sessions():
        return sorted(store.detail(draft)['shifts'], key=lambda row: row['start'])

    def give(session, person):
        row = sessions()[session]
        seat = {key: value for key, value in row['participants'][0].items() if key in ParticipantInput.model_fields}
        return store.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': row['id'],
            **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
            'participants': [{**seat, 'person_id': person}], 'override_reason': 'Synthetic hand-over'},
            revision=store.detail(draft)['workspace']['revision'], status=OK)

    first, last = (sessions()[n]['participants'][0]['id'] for n in (0, 4))
    swapped = store.command('coordinator', 'draft.swap', {'workspace_id': draft['id'], 'first_assignment_id': first,
        'second_assignment_id': last, 'reason': 'Synthetic exchange'}, revision=store.detail(draft)['workspace']['revision'], status=OK)
    if older_stops:
        assert swapped['error']['code'] == 'SWAP_INVALID'
    else:
        assert 'error' not in swapped, swapped
        assert [sessions()[n]['participants'][0]['person_id'] for n in (0, 4)] == [rota.third, rota.tired]
        assert 'error' not in give(4, rota.third)
    if older_stops:
        assert 'error' not in give(0, rota.third)
    refused = give(4, rota.tired)['error']
    assert refused['code'] == 'EDIT_INVALID' and {f['code'] for f in refused['details']['findings']} == {'MAX_DUTIES'}
    assert refused['details'].get('exchange_in_one_step', False) is not older_stops


def test_an_exchange_that_shortens_a_colleagues_rest_is_refused(store):
    """Tuesday's duty leaves the colleague twenty hours before their own: short because of the exchange, so nothing passes."""
    rota = Rota(store)
    swap_automation(store, prepare=False, publish=False)
    identity(store, 'colleague', ['staff'], rota.other)
    rota.stricter(kind='min_rest', hours=22)
    refused = store.command('staff', 'swap.offer', {'publication_id': rota.publication, 'assignment_id': rota.rows[2]['participants'][0]['id'],
        'recipient_person_id': rota.other, 'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over', 'kind': 'give'},
        status=OK)
    if 'error' not in refused:
        refused = transition(store, refused['swap'], 'accept', 'colleague', status=OK)
    assert 'error' in refused


@pytest.mark.parametrize('older_stops', [False, True], ids=['', 'setting on'])
def test_every_problem_that_stops_the_list_is_named_at_its_published_session(store, older_stops):
    """Also one of somebody no change of the list touches: with the setting on, their recorded leave stops it (#4570)."""
    rota = Rota(store)
    away_since_publication(store, rota.other, WED)
    rota.older_problems_stop(older_stops)
    reply = store.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': rota.rows[4]['id'], 'reason': 'Change of plan',
        'assignment_id': rota.rows[4]['participants'][0]['id'], 'person_id': rota.tired}, target=rota.publication)
    pending = store.get('coordinator', f'/api/publications/{rota.publication}/pending-changes')
    for answer in (reply, pending):
        assert answer['changes'][-1]['must_fix'] == [], 'it is no fault of the change'
        said = [(f['code'], f['person_id'], f['shift_id'], f['starts_on'], f['level']) for f in answer['stopping']]
        assert said == ([('UNAVAILABLE', rota.other, rota.rows[3]['id'], WED, 'must')] if older_stops else [])
        assert all(f['person_name'] and f['message'] for f in answer['stopping'])
    assert pending['workspace']['validation']['stopping_count'] == len(pending['stopping'])
    undone = store.command('coordinator', 'publication.change.undo', {'change_id': reply['change']['id'], 'reason': 'Undo'},
                           target=rota.publication, revision=pending['workspace']['revision'])
    assert len(undone['stopping']) == undone['validation']['stopping_count']


@pytest.mark.parametrize('step', ['approve', 'publish'])
def test_an_absence_of_the_person_a_change_brings_in_stops_the_step_after_it(store, step):
    """The older problem is still there and passes; whoever the change brought in is away since it was sent."""
    rota = Rota(store)
    rota.stricter()
    sent = rota.send(('replace', 0, {'person_id': rota.third}))['workspace']
    if step == 'publish':
        sent = store.lifecycle(sent, 'approve', 'approver')['workspace']
    away_since_publication(store, rota.third, MON)
    refused = store.lifecycle(sent, step, 'approver' if step == 'approve' else 'coordinator', status=(409, 422))['error']
    assert refused['code'] in {'STALE_INPUTS', 'VALIDATION_FAILED'}
    assert store.detail(sent)['workspace']['status'] == sent['status']
    must = [cause for cause in rota.causes(sent) if cause['level'] == 'must']
    assert [cause['person_ids'] for cause in must] == [[rota.third]]


def test_the_comparison_sees_nothing_of_the_changed_rota(store, monkeypatch):
    """The published rota is checked as it was issued: a booking, a reported absence or a cache of the change would excuse it."""
    from packages.domain import published_problems
    rota = Rota(store)
    rota.stricter()
    evaluate, compare, seen = published_problems.evaluate, published_problems.compare_with_published, []

    def facts(data):
        early, = (row for row in data['shifts'] if row['id'] in data['focus_ids'] and row['start'] == min(
            other['start'] for other in data['shifts'] if other['id'] in data['focus_ids']))
        return ({p['person_id'] for p in early['participants']}, {row['person_id'] for row in data['availability'] if row['kind'] == 'actual_absence'})

    monkeypatch.setattr(published_problems, 'evaluate', lambda data, **options: seen.append(('published', *facts(data))) or evaluate(data, **options))
    monkeypatch.setattr(published_problems, 'compare_with_published', lambda data, result: seen.append(('changed', *facts(data))) or compare(data, result))
    sent = rota.send(('replace', 0, {'person_id': rota.third, 'absence_reason': 'Sick'}))
    assert 'error' not in sent, sent
    assert ('changed', {rota.third}, {rota.tired}) in seen and ('published', {rota.tired}, set()) in seen
    assert {row[1:] for row in map(lambda row: (row[0], frozenset(row[1]), frozenset(row[2])), seen) if row[0] == 'published'} == {
        (frozenset({rota.tired}), frozenset())}


@pytest.mark.parametrize('older_stops', [False, True])
def test_a_fact_recorded_after_approval_asks_for_one_new_approval(store, older_stops):
    """An eligibility ends after the approval, for a duty the amendment leaves as it is."""
    rota = Rota(store, minimum=1)
    rota.older_problems_stop(older_stops)
    amendment = store.workspace('Amendment', base=rota.publication)
    approved = store.lifecycle(store.lifecycle(amendment, 'submit')['workspace'], 'approve', 'approver')['workspace']
    eligibility, = [row for row in store.snapshot(approved)['eligibilities']
                    if row['person_id'] == rota.other and row['service_id'] == store.seed['services'][0]]
    store.command('credentialer', 'eligibility.end', {'ends_on': TUE, 'reason': 'Synthetic end'}, eligibility['id'], eligibility['revision'])
    refused = store.lifecycle(approved, 'publish', status=OK)['error']
    assert refused['code'] == ('VALIDATION_FAILED' if older_stops else 'STALE_INPUTS')
    if not older_stops:
        again = store.lifecycle(store.lifecycle(store.detail(approved)['workspace'], 'reopen')['workspace'], 'submit')['workspace']
        older = [cause for cause in rota.causes(again) if cause.get('already_published')]
        assert older and all(cause['level'] == 'could' for cause in older)
        assert published(store, {'workspace': again})


@pytest.mark.parametrize('listed', [True, False], ids=['list of changes', 'amendment'])
def test_an_absence_after_the_approval_is_named_and_the_change_goes_out_once_it_is_approved_again(store, listed):
    """The absence is of somebody the change leaves alone: the approver saw another picture, and older problems do not stop it."""
    rota = Rota(store)
    if listed:
        sent = rota.send(('replace', 0, {'person_id': rota.third}))
    else:
        sent = store.lifecycle(store.workspace('Amendment', base=rota.publication), 'submit')
    approved = store.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    store.command('coordinator', 'availability.record', {'person_id': rota.other, 'kind': 'actual_absence', 'private_reason': 'PRIVATE REASON',
                                                         'start': f'{WED}T00:00:00+02:00', 'end': f'{WED}T23:00:00+02:00'})
    refused = store.lifecycle(approved, 'publish', status=409)['error']
    assert refused['code'] == 'STALE_INPUTS' and 'PRIVATE' not in str(refused)
    name = store.get('coordinator', '/api/publications/' + rota.publication)['snapshot']['people'][rota.other]['display_name']
    assert refused['message'] == f'New since the approval: {name} · unavailable · Wed 7 Oct. {"Withdraw" if listed else "Reopen as draft"}, check and send again.'
    if listed:
        back = store.command('coordinator', 'publication.changes.withdraw', {'reason': 'Look at it again'}, target=rota.publication,
                             revision=store.detail(approved)['workspace']['revision'])['workspace']
        again = store.command('coordinator', 'publication.changes.submit', {'reason': 'Review it'}, target=rota.publication, revision=back['revision'])
    else:
        again = store.lifecycle(store.lifecycle(store.detail(approved)['workspace'], 'reopen')['workspace'], 'submit')
    assert [cause['level'] for cause in rota.causes(again['workspace']) if cause.get('already_published')] == ['could']
    assert published(store, again)
