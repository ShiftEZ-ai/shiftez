"""Background work reads a published rota with the rules it was published with. The worker connects as in production."""
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import pwa_transport, read_projection_warming as warming
from apps.api.services.events import projection_expiry
from apps.api.services.read_projections import CANONICAL_AUDIENCE, input_stamp
from apps.api.snapshots import _baseline_hint, fingerprints
from apps.worker import email_delivery, main as worker, push_delivery, unsent
from packages.contracts.schemas import COVER_ALERT_EVENT_ID as KIND
from packages.domain.input_manifest import advice_cache_hint, digest
from packages.domain.time import aware
from .background_readers import watched
from .clock_support import freeze_clock
from .governance_support import identity
from .test_cover_lead_alerts import enable_channels, record_absence
from .test_manual_supervision_staffing import propose
from .test_organisation_isolation import second_organisation
from .test_postgres_roles import runtime  # noqa: F401 (the worker's own connection)
from .test_pwa_push import ready  # noqa: F401

START, END = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
ALERT_DUE = aware(START) - timedelta(hours=24)
C = m.WorkspaceReadProjection


class Clock:
    def __init__(self, monkeypatch):
        self.now = aware('2026-10-03T10:00:00Z')
        freeze_clock(monkeypatch, lambda: self.now)
        monkeypatch.setattr(pwa_transport, 'now', m.now)

    def step(self):
        self.now += timedelta(minutes=1)


def home(h):
    return {'organisation_id': h.seed['organisation_id'], 'department_id': h.seed['department_id'], 'prefix': '',
            'people': h.seed['people'][:2], 'service': h.seed['services'][0], 'location': h.seed['locations'][0]}


def neighbour(h):
    """A second organisation whose one member may work its clinic."""
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        effective = {'department_id': other['department_id'], 'starts_on': date(2020, 1, 1)}
        category = m.Category(name='Synthetic eligible rank', **effective)
        db.add(category)
        db.flush()
        person = other['people'][0]
        db.add_all([m.Membership(person_id=person, category_id=category.id, **effective),
                    m.Eligibility(person_id=person, service_id=other['service'], **effective)])
    h.seed['identities'].update(other['identities'])
    return {**{key: other[key] for key in ('organisation_id', 'department_id', 'service', 'location')},
            'people': [person], 'prefix': 'b_'}


def minimum_cover(h, place, minimum, replaces=None):
    proposal = h.command(place['prefix'] + 'coordinator', 'policy.create', {
        'name': f'Synthetic cover of {minimum}', 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'minimum_cover', 'minimum': minimum},
            'scope': {'service_ids': [place['service']]}, 'severity': 'mandatory',
            **({'replaces_id': replaces['id']} if replaces else {})}})['record']
    return h.command(place['prefix'] + 'approver', 'policy.activate', {'reason': 'Independent synthetic review'},
                     proposal['id'], proposal['revision'])['record']


def issued(h, clock, place, rule='added late', *, late=None, definition=None, participants=None, after=record_absence,
           duties=((START, END),)):
    """A published duty that is one person short of a mandatory minimum cover, approved before or after its draft was made.
    Returns the publication and its rota."""
    coordinator, people = place['prefix'] + 'coordinator', place['people']
    # The duty type asks for nobody, so only the rule can find the gap.
    typ = h.configure('assignment_types', {'name': 'Plain duty', 'starts_on': '2026-10-01',
        'definition': {'requirements': [], **(definition or {})}}, role=place['prefix'] + 'admin')['record']['id']
    before = None if late else {'before the draft': len(people), 'replaced late': len(people) - 1}.get(rule)
    if before:
        before = minimum_cover(h, place, before)
    clock.step()
    draft = h.command(coordinator, 'workspace.create', {'name': 'Alert rota', 'starts_on': '2026-10-04',
                                                        'ends_on': '2026-10-11'})['workspace']
    for start, end in duties:
        draft = h.command(coordinator, 'shift.create', {'workspace_id': draft['id'], 'assignment_type_id': typ,
            'location_id': place['location'], 'service_ids': [place['service']], 'start': start, 'end': end,
            'participants': [{'person_id': person, 'start': start, 'end': end, **more}
                             for person, more in zip(people, participants or [{}] * len(people))],
            'override_reason': 'Synthetic assignment for independent validation'}, revision=draft['revision'])['workspace']
    clock.step()
    if late is not None:
        late()
    elif rule != 'before the draft':
        minimum_cover(h, place, len(people), before)
    clock.step()
    draft = h.lifecycle(draft, 'submit', coordinator)['workspace']
    draft = h.lifecycle(draft, 'approve', place['prefix'] + 'approver')['workspace']
    publication_id = h.lifecycle(draft, 'publish', coordinator)['publication_id']
    clock.step()
    after(h, duties[0][0], duties[-1][1], person_id=people[0], role=coordinator)
    return publication_id, draft['id']


def alerts(h, place):
    """Each cover check of this department: its state, and whether it reached an Inbox."""
    noted = select(m.Notification.id).where(m.Notification.outbox_id == m.Outbox.id).exists()
    with transaction(h.app.state.engine) as db:
        return [tuple(row) for row in db.execute(select(m.Outbox.state, noted).where(
            m.Outbox.kind == KIND, m.Outbox.department_id == place['department_id']))]


def pushed(h):
    with transaction(h.app.state.engine) as db:
        return [tuple(row) for row in db.execute(select(m.Outbox.state, m.Outbox.last_error).join(
            m.PushDelivery, m.PushDelivery.outbox_id == m.Outbox.id).where(m.PushDelivery.event_id == KIND))]


def projection(h, workspace_id, kind):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(C.value).where(C.workspace_id == workspace_id, C.audience == CANONICAL_AUDIENCE,
                                               C.kind == kind))


def forget_projections(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(C))


@pytest.mark.postgres
@pytest.mark.parametrize('rule', ['before the draft', 'added late', 'replaced late'])
def test_a_cover_alert_knows_each_rule_the_rota_was_published_with(pg, runtime, monkeypatch, rule):  # noqa: F811
    clock, place = Clock(monkeypatch), home(pg)
    issued(pg, clock, place, rule)
    clock.now = ALERT_DUE
    worker.dispatch_pending(runtime.worker_engine)
    assert alerts(pg, place) == [('available_in_app', True)]


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_push_is_checked_again_with_the_rules_the_rota_was_published_with(ready, runtime, monkeypatch):  # noqa: F811
    h, clock, posts = ready, Clock(monkeypatch), []
    enable_channels(h)
    issued(h, clock, home(h))
    clock.now = ALERT_DUE
    # The owner's connection queues the push, so this test is only about the check just before it is sent.
    worker.dispatch_pending(h.app.state.engine)
    assert pushed(h) == [('queued', None)]
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (posts.append(args) or 201, None))
    push_delivery.dispatch_pending(runtime.worker_engine, h.settings)
    assert pushed(h) == [('sent', None)] and len(posts) == 1


def rule_of_kind(h, kind):
    """A mandatory rule of this kind, its duty, and the later change that breaks it: (how to issue the rota, the finding)."""
    trainee, supervisor = h.seed['people'][:2]
    if kind == 'minimum cover':
        return {}, 'SCOPED_COVERAGE_GAP'
    if kind == 'team lead':
        return {'late': lambda: propose(h, 'team_leads', [{'where': None, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
                    'who': {'conditions': [{'field': 'person_ids', 'values': [trainee]}]}}]),
                'participants': [{'team_lead': True}, {}]}, 'LEAD_GAP'
    rank = h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                          'starts_on': '2020-01-01'})['record']

    def leaves_the_rank(h, *_, **__):
        h.command('coordinator', 'membership.end', {'ends_on': '2026-10-05', 'reason': 'Synthetic change of rank'},
                  rank['id'], rank['revision'])
    return {'late': lambda: h.policy({'kind': 'supervision_limit', 'mode': 'allowed_ranks',
                'trainee_category_ids': [h.seed['trainee_category']]}, {'person_id': supervisor}),
            'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1, 'require_pairing': True}},
            'participants': [{'participation': 'trainee', 'supervisor_person_id': supervisor}, {'participation': 'supervisor'}],
            'after': leaves_the_rank}, 'SUPERVISION_RANK'


@pytest.mark.postgres
@pytest.mark.parametrize('kind', ['minimum cover', 'supervision', 'team lead'])
def test_a_warmed_rota_is_the_one_every_reader_would_work_out(pg, runtime, monkeypatch, kind):  # noqa: F811
    how, code = rule_of_kind(pg, kind)
    _, workspace_id = issued(pg, Clock(monkeypatch), home(pg), **how)
    forget_projections(pg)
    assert warming.warm_one(runtime.worker_engine)
    assert projection(pg, workspace_id, 'fingerprint') == pg.snapshot({'id': workspace_id})['fingerprint']
    check = projection(pg, workspace_id, 'summary_check_v2')['validation']
    assert code in {finding['code'] for finding in check['findings']}
    # A check that did not find the saved rules says so in this note.
    assert not check.get('rules_note')


@pytest.mark.postgres
def test_an_open_offer_reaches_only_whom_the_rules_allow(pg, runtime, monkeypatch):  # noqa: F811
    first, second, third = pg.seed['people']
    identity(pg, 'staff_two', ['staff'], second)
    identity(pg, 'staff_three', ['staff'], third)
    publication, _ = issued(pg, Clock(monkeypatch), {**home(pg), 'people': [first]}, after=lambda *args, **kwargs: None,
                            late=lambda: pg.policy({'kind': 'restriction', 'weekdays': [1]}, {'person_id': third}))
    [shift] = pg.get('coordinator', f'/api/publications/{publication}')['snapshot']['shifts']
    offer = pg.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': shift['participants'][0]['id'],
        'kind': 'give', 'reason': 'Synthetic open offer', 'expires_at': (m.now() + timedelta(hours=6)).isoformat()})['swap']
    assert worker.process_one(runtime.worker_engine, settings=pg.settings)
    with transaction(pg.app.state.engine) as db:
        told = db.scalars(select(m.SwapOfferAudience.person_id).where(m.SwapOfferAudience.swap_id == offer['id'])).all()
    assert told == [second]


def test_a_projection_of_an_earlier_version_is_worked_out_again(h, monkeypatch):
    _, workspace_id = issued(h, Clock(monkeypatch), home(h))
    engine = h.app.state.engine
    forget_projections(h)
    assert warming.warm_one(engine)
    current = projection(h, workspace_id, 'fingerprint')
    assert current == h.snapshot({'id': workspace_id})['fingerprint']
    with transaction(engine, write=True) as db:
        workspace = db.get(m.Workspace, workspace_id)
        earlier = digest([input_stamp(db, workspace), _baseline_hint(db, workspace),
                          projection_expiry(db, h.seed['organisation_id']), *advice_cache_hint(workspace.status).values()])
        stored = db.get(C, (workspace_id, CANONICAL_AUDIENCE, 'fingerprint'))
        stored.stamp, stored.value = earlier, 'worked out by an earlier version'
        receipt = db.get(C, (workspace_id, CANONICAL_AUDIENCE, 'warm'))
        receipt.value = {**receipt.value, 'fingerprint_version': 1}
    with transaction(engine) as db:
        assert fingerprints(db, [db.get(m.Workspace, workspace_id)])[workspace_id] == current
    assert warming.warm_one(engine)
    assert projection(h, workspace_id, 'fingerprint') == current


@pytest.mark.parametrize('approved', [False, True], ids=['submitted', 'approved'])
def test_a_new_projection_version_leaves_a_review_as_it_is(h, monkeypatch, approved):
    """The version is part of stored stamps only: a waiting or approved rota needs no new submission or approval."""
    from apps.api.services import read_projections, reviews, workspace_reads
    with monkeypatch.context() as earlier:
        for module in (read_projections, workspace_reads, warming):
            earlier.setattr(module, 'FINGERPRINT_VERSION', 1)
        draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
        if approved:
            draft = h.lifecycle(draft, 'approve', 'approver')['workspace']
        assert warming.warm_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft['id'])
        kept = row.submitted_fingerprint, row.review_snapshot, row.status
        current, outdated = reviews.read_input_status(db, [row])
        assert current == {row.id: row.submitted_fingerprint} and not outdated
    assert warming.warm_one(h.app.state.engine)  # Only the stored projections are worked out again.
    listed = next(row for row in h.get('approver', '/api/workspaces?limit=50&offset=0')['workspaces'] if row['id'] == draft['id'])
    assert listed['outdated'] is False
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft['id'])
        assert (row.submitted_fingerprint, row.review_snapshot, row.status) == kept
    if not approved:
        draft = h.lifecycle(draft, 'approve', 'approver')['workspace']
    assert h.lifecycle(draft, 'publish')['publication_id']


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_background_work_reads_each_organisation_under_its_own_name(ready, runtime, monkeypatch):  # noqa: F811
    """The whole main loop. test_worker_background_readers.py runs each kind of job in the same way."""
    h, engine, clock, emails, posts = ready, runtime.worker_engine, Clock(monkeypatch), [], []
    monkeypatch.setattr(email_delivery, 'send', lambda db, delivery, message, config, settings: emails.append(message))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (posts.append(args) or 201, None))
    enable_channels(h)
    places = [home(h), neighbour(h)]
    rotas = [issued(h, clock, place) for place in places]
    forget_projections(h)
    with transaction(h.app.state.engine, write=True) as db:  # without them no organisation's invoices are looked at
        db.add(m.InvoiceSettings(name='Synthetic seller', address='', tax_number='', tax_name='VAT', tax_rate_bp=1500,
                                 due_days=14, number_prefix=''))
    clock.now, put_back = ALERT_DUE, []
    for place in places:  # what an earlier fault left to put back
        unsent.remember(engine, 'email', place['organisation_id'],
                        lambda db: put_back.append(db.scalars(select(m.PublicationRules.publication_id)).all()))

    with watched(engine) as seen:
        for _ in range(50):
            if not worker.process_one(engine, settings=h.settings):
                break
        else:
            pytest.fail('The background work never ended')
        for _ in places:  # An idle pass warms one rota.
            worker.process_one(engine, settings=h.settings)

    seen.check('main loop')
    assert put_back == [[publication_id] for publication_id, _ in rotas]
    assert seen.organisations == {place['organisation_id'] for place in places}
    assert set(seen.rows) == {(place['organisation_id'], place['department_id']) for place in places}
    # Each reader did its work: the Inbox and the warmed rota of both organisations, and one push and one email.
    assert [alerts(h, place) for place in places] == [[('available_in_app', True)]] * 2
    assert pushed(h) == [('sent', None)] and (len(posts), len(emails)) == (1, 1)
    for _, workspace_id in rotas:
        assert projection(h, workspace_id, 'fingerprint') == h.snapshot({'id': workspace_id})['fingerprint']

    # The database itself holds the line: no name, no rows; one name, only that organisation's.
    saved = select(m.PublicationRules.publication_id)
    with transaction(engine) as db:
        assert db.scalars(saved).all() == []
    for place, (publication_id, _) in zip(places, rotas):
        with transaction(engine) as db:
            bind_organisation(db, place['organisation_id'])
            assert db.scalars(saved).all() == [publication_id]
