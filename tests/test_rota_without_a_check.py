"""A rota no check has read (new, or sent back by its approver) says so in every answer a page draws it from: "no check" is
none, never an empty check, which a page would count as one that found nothing (green days on a rota nobody checked)."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from tests.test_be18_command_latency import edit, worker_up

WINDOW = 'start=2026-10-04&end=2026-10-11'


def returned(h):
    """A rota somebody must still fill, sent for review and sent back: its check is gone."""
    w = h.shift(h.workspace('Sent back'), people=h.seed['people'][:2])['workspace']
    w = h.shift(w, people=[], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')['workspace']
    assert h.detail(w)['workspace']['validation']['findings']
    with transaction(h.app.state.engine, write=True) as db:  # in review, as a rota is whose rules changed after it was sent
        row = db.get(m.Workspace, w['id'])
        row.status, row.submitted_at, row.submitted_fingerprint = 'submitted', m.now(), 'synthetic'
    reply = h.command('approver', 'workspace.reopen', {'reason': 'The open place comes first'}, w['id'],
                      h.detail(w)['workspace']['revision'], hydrate_validation=False)
    return reply['workspace'], reply


def answers(h, w):
    """What each page reads of this rota: (does it say it was checked, the check it carries)."""
    path = f"/api/workspaces/{w['id']}"
    short, whole, full = (h.get('coordinator', path + view) for view in ('?view=compact', '?view=schedule', ''))
    listed = next(r for r in h.get('coordinator', '/api/workspaces?limit=50')['workspaces'] if r['id'] == w['id'])
    days = h.get('coordinator', '/api/schedule/days?' + WINDOW)
    source = next(s for s in days['sources'] if s['id'] == w['id'])
    approver = h.get('approver', path + '?view=compact')
    return {'short read': (short['health']['checked'], short['workspace']['validation']),
            'whole read': (whole['workspace']['validation'] is not None, whole['workspace']['validation']),
            'full read': (full['workspace']['validation'] is not None, full['workspace']['validation']),
            "approver's read": (approver['health']['checked'], approver['workspace']['validation']),
            'draft list and Home': (listed['health']['checked'], listed.get('validation')),
            'Year and Month days': (source['checked'], source.get('validation'))}


def test_a_returned_rota_carries_no_check_in_any_answer(h):
    w, reply = returned(h)
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.Workspace.validation).where(m.Workspace.id == w['id']))
    assert reply['workspace'].get('validation') is None and reply.get('approval_detail', {}).get('validation') is None
    assert answers(h, w) == dict.fromkeys(answers(h, w), (False, None))
    part = h.get('coordinator', f"/api/workspaces/{w['id']}/parts?part=validation&{WINDOW}")
    assert part['items'] == part['coverage'] == []


def test_a_reader_is_told_whether_the_check_of_an_edit_is_still_to_come(h):
    """An approver reads no jobs: the light summary says that a check waits or runs, and that none does once it failed."""
    w = h.shift(h.workspace('Being edited'), people=h.seed['people'][:2])['workspace']
    asked = lambda: h.client('approver').get(f"/api/workspaces/{w['id']}/summary?view=worker")
    before = asked()
    assert before.json()['checking'] is False
    worker_up(h)
    shift = h.detail(w)['shifts'][0]
    edit(h, w, shift, shift['participants'][1:])
    during = asked()
    assert during.json()['checking'] is True and during.headers['etag'] != before.headers['etag']
    with transaction(h.app.state.engine, write=True) as db:
        for job in db.scalars(select(m.Job).where(m.Job.workspace_id == w['id'], m.Job.status == 'queued')):
            job.status, job.completed_at = 'failed', m.now()
    after = asked()
    assert after.json()['checking'] is False and after.headers['etag'] != during.headers['etag']


def test_the_same_answers_carry_the_check_once_there_is_one(h):
    w, _ = returned(h)
    w = h.lifecycle(w, 'validate')['workspace']
    for name, (checked, check) in answers(h, w).items():
        assert checked, name
        assert name in ('draft list and Home', 'Year and Month days') or check['fingerprint'], name


def test_an_edit_of_a_rota_without_a_check_says_that_no_whole_check_stands_behind_it(h):
    """What the edit met is stored with an empty fingerprint: the page's sign that the other sessions are still unread
    (planner_logic.ts hasCheck)."""
    w, _ = returned(h)
    worker_up(h)
    shift = next(s for s in h.detail(w)['shifts'] if s['participants'])
    reply = edit(h, w, shift, shift['participants'][1:])
    check = h.get('coordinator', f"/api/workspaces/{w['id']}?view=compact")['workspace']['validation']
    assert check['scope'] == 'command_changes' and check['fingerprint'] == '' == reply['validation']['fingerprint']
    assert shift['id'] in check['stale_shift_ids']
