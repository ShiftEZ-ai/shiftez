"""Open offers stay open when another change of the same rota is published, by the swap automation or by a person."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select, text

from apps.api import models as m
from apps.api.db import DatabaseWriteDeferred, transaction
from apps.api.errors import Problem
from apps.api.services import generation_resume, swaps
from apps.worker import main as worker
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import other_department_person, transition
from .test_open_swaps import (_base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, audience_ready, both, h, payload,  # noqa: F401
                              pg)
from .test_published_changes import change
from .test_staff_swaps import fixed_clock  # noqa: F401

OPEN_TITLE = 'Open give-away offer'


def give(h, publication, assignment, role='staff', recipient=None):
    return h.command(role, 'swap.offer', {**payload(publication, assignment, 'give'),
                                          **({'recipient_person_id': recipient} if recipient else {})})['swap']


def published_shifts(h, publication):
    return h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']


def swap_published_automatically(h, publication, assignment):
    """The second person gives their duty to the third; the department prepares it and publishes it on approval."""
    row = give(h, publication, assignment, 'staff_two', h.seed['people'][2])
    row = transition(h, row, 'accept', 'staff_three')['swap']
    row = transition(h, row, 'confirm', 'staff_two')['swap']
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, db.get(m.SwapRequest, row['id']).workspace_id)
        candidate = {'id': workspace.id, 'revision': workspace.revision}
    h.lifecycle(candidate, 'approve', 'approver')
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, candidate['id']).status == 'published'
        return db.get(m.SwapRequest, row['id']).result_publication_id


def change_published_by_a_person(h, publication, assignment, **cover):
    shift = next(sh for sh in published_shifts(h, publication) if assignment in {p['id'] for p in sh['participants']})
    changed = change(h, publication, shift, **cover)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review unrelated cover'}, target=publication,
                     revision=changed['workspace']['revision'])
    approved = h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    return h.lifecycle(approved, 'publish')['publication_id']


PUBLISH = {'automatic': swap_published_automatically, 'person': change_published_by_a_person}


def continued(db, offer_id):
    return db.scalar(select(m.SwapRequest).where(m.SwapRequest.reopened_from_id == offer_id))


def audience_job(db, offer_id):
    return db.scalar(select(m.Job).where(m.Job.kind == 'swap_audience',
                                         m.Job.input_snapshot['swap_id'].as_string() == offer_id))


def notice_of(db, offer_id):
    return db.scalar(select(m.Outbox).where(m.Outbox.event_key.in_(
        [f'swap:{offer_id}:1:offered', f'swap:{offer_id}:1:reopened'])))


def titles(h, role):
    return [item['title'] for item in h.get(role, '/api/notifications?kind=swap')['notifications']]


def refused_before_the_fix(h, offer_id):
    """What an earlier worker left behind: the automation's job refused, the offer without colleagues, nobody told."""
    with transaction(h.app.state.engine, write=True) as db:
        job, notice = audience_job(db, offer_id), notice_of(db, offer_id)
        job.status, job.error_code, job.completed_at = 'failed', 'ACCESS_REVOKED', m.now()
        notice.payload = {**notice.payload, 'audience_pending': False, 'audience_failed': True, 'audience_count': 0}
        notice.state = 'superseded'
        return job.id


def resumed(h, *, budget_seconds=float('inf'), limit=25):
    for memory in (worker._refused_offers_resumed, worker._refused_offers_waiting, worker._REFUSED_OFFER_RETRIES):
        memory.clear()  # each call looks, as at the start of a worker
    # Without the 2s pass budget, which has its own test: a slow CI runner would end a multi-org pass early.
    return worker.resume_refused_offers(h.app.state.engine, limit=limit, budget_seconds=budget_seconds)


@pytest.mark.parametrize('how', list(PUBLISH))
def test_an_open_offer_stays_open_when_another_change_is_published(both, how):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    audience_ready(h)
    latest = PUBLISH[how](h, publication, second)
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        successor = continued(db, offer['id'])
        job = audience_job(db, successor.id)
        assert (job.status, job.error_code) == ('succeeded', None)
        assert successor.publication_id == latest
        system = db.get(m.Identity, job.requested_by)
        assert (system.issuer == swaps.SWAP_AUTOMATION_ISSUER and system.disabled) == (how == 'automatic')
    own = h.get('staff', '/api/swaps/' + successor.id)['swap']
    assert own['effective_status'] == 'offered' and own['delivery_status'] == 'notified' and own['audience_count']
    assert successor.id in {row['id'] for row in h.get('staff_three', '/api/swaps')['swaps']}
    # Nobody hears a second time about an offer that only went on.
    assert titles(h, 'staff_three').count(OPEN_TITLE) == 1
    accepted = transition(h, h.get('staff_three', '/api/swaps/' + successor.id)['swap'], 'accept', 'staff_three')['swap']
    assert accepted['status'] == 'counteroffered'


def requested(db, h, identity, kind='swap_audience', department=None):
    """A stored job of this kind, requested by this identity. The open offer's workspace carries it."""
    job = m.Job(department_id=department or h.seed['department_id'], workspace_id=db.scalar(select(m.Workspace.id).limit(1)),
                requested_by=identity.id, kind=kind, input_snapshot={}, input_fingerprint='0' * 64)
    db.add(job)
    db.flush()
    return job


def test_only_the_departments_own_automation_may_ask_while_disabled(both):  # noqa: F811
    h = both  # noqa: F811
    _base_source_pair(h)
    other_department_person(h)
    with transaction(h.app.state.engine, write=True) as db:
        automation = db.get(m.Identity, swaps.system_actor(db, h.seed['department_id']).identity_id)
        person = db.get(m.Identity, h.seed['identities']['staff'])
        other_department = db.scalar(select(m.Department.id).where(m.Department.id != h.seed['department_id']))
        foreign = db.get(m.Identity, swaps.system_actor(db, other_department).identity_id)
        person.disabled = True
        namesake = m.Identity(issuer='https://identity.example.test', subject=h.seed['department_id'],
                              display_name=automation.display_name, disabled=True)
        removed = m.Identity(issuer='https://identity.example.test', subject='removed-synthetic-person',
                             display_name='Removed synthetic person')
        db.add_all([namesake, removed])
        db.flush()
        assert automation.display_name == namesake.display_name == foreign.display_name

        assert not generation_resume.requester_refused(db, automation, requested(db, h, automation))
        for refused in (person, namesake, removed, foreign):
            assert generation_resume.requester_refused(db, refused, requested(db, h, refused)), refused.subject
        assert generation_resume.requester_refused(db, automation, requested(db, h, automation, department=other_department))
        for kind in ('generation', 'validation', 'feasibility', 'catalogue_proof', 'fill_options', 'planner_preview',
                     'merge_preview', 'merge_apply', 'generation_sequence'):
            job = requested(db, h, automation, kind)
            assert generation_resume.requester_refused(db, automation, job), kind
            assert worker.generation_refusal(db, job) == 'ACCESS_REVOKED', kind
        db.rollback()


@pytest.mark.parametrize('requester', ['disabled person', 'same name', 'other department', 'other kind'])
def test_the_worker_ends_every_other_disabled_requesters_job(h, monkeypatch, requester):  # noqa: F811
    publication, first, _, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    if requester == 'other department':
        other_department_person(h)
    with transaction(h.app.state.engine, write=True) as db:
        job = audience_job(db, offer['id'])
        automation = swaps.system_actor(db, h.seed['department_id'])
        if requester == 'disabled person':
            db.get(m.Identity, h.seed['identities']['staff']).disabled = True
        elif requester == 'same name':
            namesake = m.Identity(issuer='https://identity.example.test', subject=h.seed['department_id'],
                                  display_name=db.get(m.Identity, automation.identity_id).display_name, disabled=True)
            db.add(namesake)
            db.flush()
            job.requested_by = namesake.id
        elif requester == 'other department':
            job.requested_by = swaps.system_actor(db, db.scalar(select(m.Department.id).where(
                m.Department.id != h.seed['department_id']))).identity_id
        else:
            job.requested_by, job.kind = automation.identity_id, 'validation'
        job_id = job.id
    monkeypatch.setattr(swaps, 'eligible_staff', lambda *args, **kwargs: pytest.fail('A refused job must not run'))
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code) == ('failed', 'ACCESS_REVOKED')


def test_an_offer_that_already_failed_finds_its_colleagues_again(both):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    audience_ready(h)
    swap_published_automatically(h, publication, second)
    with transaction(h.app.state.engine) as db:
        successor = continued(db, offer['id']).id
    job_id = refused_before_the_fix(h, successor)
    assert h.get('staff', '/api/swaps/' + successor)['swap']['delivery_status'] == 'audience_failed'

    assert resumed(h) == 1
    assert resumed(h) == 0
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code) == ('succeeded', None)
    assert h.get('staff', '/api/swaps/' + successor)['swap']['delivery_status'] == 'notified'
    assert successor in {row['id'] for row in h.get('staff_three', '/api/swaps')['swaps']}
    assert titles(h, 'staff_three').count(OPEN_TITLE) == 1


def test_an_offer_that_cannot_be_taken_up_does_not_stop_the_worker(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    audience_ready(h)
    swap_published_automatically(h, publication, second)
    with transaction(h.app.state.engine) as db:
        job_id = refused_before_the_fix(h, continued(db, offer['id']).id)

    def broken(*args):
        raise RuntimeError('Synthetic damage in one offer')

    with monkeypatch.context() as patched:
        now = worker.time.monotonic()
        patched.setattr(worker.time, 'monotonic', lambda: now)
        patched.setattr(swaps, 'resume_audience', broken)
        assert resumed(h) == 0
        assert worker.resume_refused_offers(h.app.state.engine, budget_seconds=float('inf')) == 0  # not on every pass
    assert resumed(h) == 1
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, job_id).status == 'queued'


@pytest.mark.parametrize('case', ['expired', 'withdrawn', 'a person asked', 'another reason'])
def test_only_offers_the_automation_was_refused_for_are_taken_up_again(h, monkeypatch, case):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    audience_ready(h)
    swap_published_automatically(h, publication, second)
    with transaction(h.app.state.engine) as db:
        successor = continued(db, offer['id']).id
    job_id = refused_before_the_fix(h, successor)
    if case == 'expired':
        moment = aware(m.now()) + timedelta(days=2)
        freeze_clock(monkeypatch, lambda: moment)
    elif case == 'withdrawn':
        transition(h, h.get('staff', '/api/swaps/' + successor)['swap'], 'withdraw')
    else:
        with transaction(h.app.state.engine, write=True) as db:
            job = db.get(m.Job, job_id)
            if case == 'a person asked':
                job.requested_by = h.seed['identities']['staff']
            else:
                job.error_code = 'RuntimeError'
    assert resumed(h) == 0
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, job_id).status == 'failed'


def test_the_owner_hears_once_that_an_offer_cannot_go_on(both, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    audience_ready(h)

    def fail(*args, **kwargs):
        raise RuntimeError('Private computation details must never enter a notice')

    with monkeypatch.context() as patched:
        patched.setattr(swaps, 'eligible_staff', fail)
        latest = swap_published_automatically(h, publication, second)
        audience_ready(h)
        assert titles(h, 'staff').count(swaps.AUDIENCE_FAILED_TITLE) == 1
        # The next publication tries again and fails the same way: the owner knows already.
        third = next(sh for sh in published_shifts(h, latest) if sh['start'].startswith('2026-10-06'))
        change_published_by_a_person(h, latest, third['participants'][0]['id'], person_id=h.seed['people'][1])
        audience_ready(h)
    with transaction(h.app.state.engine) as db:
        again = continued(db, continued(db, offer['id']).id)
        failed_first = again.reopened_from_id
        assert audience_job(db, again.id).error_code == 'RuntimeError'
    notices = [item for item in h.get('staff', '/api/notifications?kind=swap')['notifications']
               if item['title'] == swaps.AUDIENCE_FAILED_TITLE]
    assert len(notices) == 1 and 'Private computation' not in str(notices)
    assert notices[0]['link'] == {'swap_id': failed_first}
    assert swaps.AUDIENCE_FAILED_TITLE not in titles(h, 'staff_three')


def republished(h, publication, day, person):
    """The next publication: another person takes the duty of that day. The offered duty is not touched."""
    shift = next(sh for sh in published_shifts(h, publication) if sh['start'].startswith(f'2026-10-{day:02}'))
    return change_published_by_a_person(h, publication, shift['participants'][0]['id'], person_id=h.seed['people'][person])


@pytest.mark.parametrize('outcomes,failed,nobody', [
    (('fails', 'fails', 'fails'), 1, 0), (('fails', 'found', 'fails'), 2, 0),
    (('nobody', 'nobody', 'nobody'), 0, 1), (('nobody', 'fails', 'nobody'), 1, 2),
], ids=['fails each time', 'found in between', 'nobody each time', 'fails in between'])
def test_three_publications_tell_each_thing_once(both, monkeypatch, outcomes, failed, nobody):  # noqa: F811
    """The same outcome again is no news. After another one in between it is."""
    h = both  # noqa: F811
    publication, first, _, _ = _base_source_pair(h)
    give(h, publication, first)
    audience_ready(h)

    def fail(*args, **kwargs):
        raise RuntimeError('Synthetic failure')

    for outcome, (day, person) in zip(outcomes, ((5, 2), (6, 1), (5, 1)), strict=True):
        with monkeypatch.context() as patched:
            if outcome != 'found':
                patched.setattr(swaps, 'eligible_staff', fail if outcome == 'fails' else lambda *args, **kwargs: set())
            publication = republished(h, publication, day, person)
            audience_ready(h)
    owner = titles(h, 'staff')
    assert (owner.count(swaps.AUDIENCE_FAILED_TITLE), owner.count(swaps.AUDIENCE_NOTICE_TITLE)) == (failed, nobody)
    for colleague in ('staff_two', 'staff_three'):
        assert titles(h, colleague).count(OPEN_TITLE) == 1, colleague


@pytest.mark.parametrize('heard', [True, False], ids=['after it was heard', 'before anybody heard'])
def test_an_undo_between_publications_tells_colleagues_once(both, heard):  # noqa: F811
    """Whoever heard that the offer was taken hears once that it is open again; the others, and who undid it, know it is."""
    h = both  # noqa: F811
    publication, first, _, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    audience_ready(h)
    publication = republished(h, publication, 5, 2)
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        carried = continued(db, offer['id']).id
    taken = transition(h, h.get('staff_three', '/api/swaps/' + carried)['swap'], 'accept', 'staff_three')['swap']
    if heard:
        audience_ready(h)  # the notice that it was taken goes out before the Undo
    again = transition(h, taken, 'undo', 'staff_three')['swap']
    audience_ready(h)

    def told():
        return [titles(h, colleague).count(OPEN_TITLE) for colleague in ('staff_two', 'staff_three')]
    assert told() == [2 if heard else 1, 1]
    republished(h, publication, 6, 1)
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        assert audience_job(db, continued(db, again['id']).id).status == 'succeeded'
    assert told() == [2 if heard else 1, 1], 'the next publication is no news'


def _clear_refused_offer_memory():
    for memory in (worker._refused_offers_resumed, worker._refused_offers_waiting, worker._REFUSED_OFFER_RETRIES):
        memory.clear()


def _seed_refused_offer(engine, department_id, publication_id, staff_identity_id, person_id):
    """Create a live open offer left behind in the automation-refused state, returning its job id."""
    with transaction(engine, write=True) as db:
        workspace_id = db.get(m.Publication, publication_id).workspace_id
        duty = db.scalar(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(
            m.Shift.workspace_id == workspace_id, m.Assignment.person_id == person_id))
        automation = swaps.system_actor(db, department_id).identity_id
        common = dict(department_id=department_id, publication_id=publication_id, open_offer=True, kind='give',
                      proposer_id=staff_identity_id, proposer_person_id=person_id,
                      first_assignment_id=duty.id, expires_at=aware(m.now()) + timedelta(days=2),
                      reason='Synthetic refused offer')
        before = m.SwapRequest(status='withdrawn', **common)
        db.add(before)
        db.flush()
        offer = m.SwapRequest(status='offered', reopened_from_id=before.id, **common)
        db.add(offer)
        db.flush()
        key = f'swap:{offer.id}:1:reopened'
        job = m.Job(department_id=department_id, workspace_id=workspace_id, requested_by=automation,
                    kind='swap_audience', status='failed', error_code='ACCESS_REVOKED', completed_at=m.now(),
                    input_fingerprint='0' * 64, input_snapshot={'swap_id': offer.id, 'event_key': key})
        db.add_all([job, m.Outbox(department_id=department_id, event_key=key, kind='swap', state='superseded', payload={
            'swap_id': offer.id, 'person_ids': [], 'open_offer_step': 'offered', 'audience_pending': False,
            'audience_failed': True, 'audience_count': 0})])
        db.flush()
        return job.id


def _two_organisations_with_publications(h):
    """Ensure two organisations each have a published rota ready for open-offer recovery tests."""
    from apps.api.auth import PASSWORDS
    from .conftest import TEST_PASSWORD
    from .test_organisation_isolation import OTHER, second_organisation
    from .test_organisation_row_security import _rota

    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    h.seed['identities'].update(other['identities'])
    rank = h.configure('categories', {'name': 'Second organisation staff', 'starts_on': '2020-01-01'},
                       role=OTHER + 'admin')['record']
    with transaction(engine, write=True) as db:
        for person_id in other['people']:
            common = dict(person_id=person_id, department_id=other['department_id'], starts_on=date(2020, 1, 1))
            db.add_all([m.Membership(category_id=rank['id'], **common),
                        m.Eligibility(service_id=other['service'], **common)])
    first_pub, _, _, _ = _base_source_pair(h)
    second_pub = _rota(h, OTHER, other['service'], other['location'], other['type'],
                       other['people'], 'second org refused offer')['publication']
    org_a = {
        'id': other['organisation_id'],
        'department_id': other['department_id'],
        'publication_id': second_pub,
        'staff_id': other['identities'][OTHER + 'staff'],
        'person_id': other['people'][0],
    }
    org_b = {
        'id': h.seed['organisation_id'],
        'department_id': h.seed['department_id'],
        'publication_id': first_pub,
        'staff_id': h.seed['identities']['staff'],
        'person_id': h.seed['people'][0],
    }
    return org_a, org_b


def test_an_organisation_whose_refused_offer_read_fails_does_not_block_others_and_is_retried(both, monkeypatch):  # noqa: F811
    """One failing organisation must never block subsequent organisations, and must be retried on a later round."""
    h = both  # noqa: F811
    engine = h.app.state.engine
    org_a, org_b = _two_organisations_with_publications(h)
    job_a = _seed_refused_offer(engine, org_a['department_id'], org_a['publication_id'], org_a['staff_id'], org_a['person_id'])
    job_b = _seed_refused_offer(engine, org_b['department_id'], org_b['publication_id'], org_b['staff_id'], org_b['person_id'])
    real_orgs = swaps.organisations_with_refused_automation
    monkeypatch.setattr(
        swaps, 'organisations_with_refused_automation',
        lambda db, **k: sorted(real_orgs(db, **k), key=lambda oid: oid != org_a['id']),
    )

    real_read, asked, failing = swaps.refused_automation, [], True

    def failing_org_a(db, organisation_id, *args, **kwargs):
        asked.append(organisation_id)
        if failing and organisation_id == org_a['id']:
            db.execute(text('SELECT 1 / 0'))  # PostgreSQL aborts this org's transaction; next org must stay unaffected
            raise RuntimeError('Synthetic fault of one organisation')
        return real_read(db, organisation_id, *args, **kwargs)

    monkeypatch.setattr(swaps, 'refused_automation', failing_org_a)
    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now)
    _clear_refused_offer_memory()

    assert worker.resume_refused_offers(engine) == 1
    assert asked == [org_a['id'], org_b['id']]
    with transaction(engine) as db:
        assert db.get(m.Job, job_b).status == 'queued'
        assert db.get(m.Job, job_a).status == 'failed'

    # Before the retry interval elapses, Org A is not hammered on every tick.
    assert worker.resume_refused_offers(engine) == 0
    assert asked == [org_a['id'], org_b['id']]

    # On the next round after REFUSED_OFFER_SECONDS, Org A is retried and succeeds once healthy.
    failing = False
    now += worker.REFUSED_OFFER_SECONDS
    assert worker.resume_refused_offers(engine) == 1
    assert asked == [org_a['id'], org_b['id'], org_a['id']]
    with transaction(engine) as db:
        assert db.get(m.Job, job_a).status == 'queued'
        assert db.get(m.Job, job_b).status == 'queued'
    assert worker.resume_refused_offers(engine) == 0


def test_database_wide_fault_keeps_organisation_at_head_for_immediate_retry(h, monkeypatch):  # noqa: F811
    """Shared database faults must propagate and retry on the next pass without dropping or pausing offers."""
    engine = h.app.state.engine
    org_a, org_b = _two_organisations_with_publications(h)
    job_a = _seed_refused_offer(engine, org_a['department_id'], org_a['publication_id'], org_a['staff_id'], org_a['person_id'])
    job_b = _seed_refused_offer(engine, org_b['department_id'], org_b['publication_id'], org_b['staff_id'], org_b['person_id'])
    real_orgs = swaps.organisations_with_refused_automation
    monkeypatch.setattr(
        swaps, 'organisations_with_refused_automation',
        lambda db, **k: sorted(real_orgs(db, **k), key=lambda oid: oid != org_a['id']),
    )

    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now)
    _clear_refused_offer_memory()

    real_read, defer_once = swaps.refused_automation, True

    def deferred_read(db, organisation_id, *args, **kwargs):
        nonlocal defer_once
        if defer_once and organisation_id == org_a['id']:
            defer_once = False
            raise DatabaseWriteDeferred()
        return real_read(db, organisation_id, *args, **kwargs)

    real_resume, refuse_once = swaps.resume_audience, True

    def migration_required_write(db, swap_id, job_id):
        nonlocal refuse_once
        if refuse_once and job_id == job_a:
            refuse_once = False
            raise Problem(503, 'MIGRATION_REQUIRED', 'Synthetic schema mismatch')
        return real_resume(db, swap_id, job_id)

    monkeypatch.setattr(swaps, 'refused_automation', deferred_read)
    monkeypatch.setattr(swaps, 'resume_audience', migration_required_write)

    with pytest.raises(DatabaseWriteDeferred):
        worker.resume_refused_offers(engine)
    assert list(worker._refused_offers_waiting[engine]) == [org_a['id'], org_b['id']]

    with pytest.raises(Problem):
        worker.resume_refused_offers(engine)
    assert worker._REFUSED_OFFER_RETRIES == {}
    assert list(worker._refused_offers_waiting[engine]) == [org_a['id'], org_b['id']]

    # Immediate next pass (same monotonic timestamp) resumes both organisations without waiting 600s.
    assert worker.resume_refused_offers(engine) == 2
    with transaction(engine) as db:
        assert db.get(m.Job, job_a).status == 'queued'
        assert db.get(m.Job, job_b).status == 'queued'


def test_refused_offer_continuation_completes_across_passes_when_budget_expires_early(h, monkeypatch):  # noqa: F811
    """A slow runner hitting the 2s pass budget continues cleanly on the next pass, while budget_seconds=inf completes in one."""
    engine = h.app.state.engine
    org_a, org_b = _two_organisations_with_publications(h)
    job_a = _seed_refused_offer(engine, org_a['department_id'], org_a['publication_id'], org_a['staff_id'], org_a['person_id'])
    job_b = _seed_refused_offer(engine, org_b['department_id'], org_b['publication_id'], org_b['staff_id'], org_b['person_id'])
    real_orgs = swaps.organisations_with_refused_automation
    monkeypatch.setattr(
        swaps, 'organisations_with_refused_automation',
        lambda db, **k: sorted(real_orgs(db, **k), key=lambda oid: oid != org_a['id']),
    )

    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now)
    real_read = swaps.refused_automation
    slow_jump = [worker.REFUSED_OFFER_PASS_SECONDS]

    def slow_first_org(db, organisation_id, *args, **kwargs):
        nonlocal now
        rows = real_read(db, organisation_id, *args, **kwargs)
        if organisation_id == org_a['id']:
            now += slow_jump[0]
        return rows

    monkeypatch.setattr(swaps, 'refused_automation', slow_first_org)
    _clear_refused_offer_memory()

    # Simulated slow runner exceeds REFUSED_OFFER_PASS_SECONDS during Org A: pass 1 yields, pass 2 finishes Org B.
    assert worker.resume_refused_offers(engine) == 1
    assert list(worker._refused_offers_waiting[engine]) == [org_b['id']]
    assert worker.resume_refused_offers(engine) == 1
    assert engine not in worker._refused_offers_waiting
    assert worker.resume_refused_offers(engine) == 0
    with transaction(engine) as db:
        assert db.get(m.Job, job_a).status == 'queued'
        assert db.get(m.Job, job_b).status == 'queued'

    # With budget_seconds=float('inf') (as used by resumed(h)), even a 10s runner stall completes both orgs in one pass.
    job_a2 = _seed_refused_offer(engine, org_a['department_id'], org_a['publication_id'], org_a['staff_id'], org_a['person_id'])
    job_b2 = _seed_refused_offer(engine, org_b['department_id'], org_b['publication_id'], org_b['staff_id'], org_b['person_id'])
    slow_jump[0] = 10.0
    assert resumed(h) == 2
    assert engine not in worker._refused_offers_waiting
    with transaction(engine) as db:
        assert db.get(m.Job, job_a2).status == 'queued'
        assert db.get(m.Job, job_b2).status == 'queued'
