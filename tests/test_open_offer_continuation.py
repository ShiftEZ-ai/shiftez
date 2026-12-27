"""Open offers stay open when another change of the same rota is published, by the swap automation or by a person."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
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


def resumed(h):
    for memory in (worker._refused_offers_resumed, worker._refused_offers_waiting, worker._REFUSED_OFFER_RETRIES):
        memory.clear()  # each call looks, as at the start of a worker
    return worker.resume_refused_offers(h.app.state.engine)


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
        patched.setattr(swaps, 'resume_audience', broken)
        assert resumed(h) == 0
        assert worker.resume_refused_offers(h.app.state.engine) == 0  # not on every pass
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
