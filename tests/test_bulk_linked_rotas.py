"""A batch whose rotas read one another keeps one save and check per duty, and no check that missed an edit of its batch
passes for a current one (#4900)."""
from contextlib import contextmanager
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import bulk, planning
from .test_bulk_published_duties_batched import REASON, duty, edit, open_type, post, sent

both_databases = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
EVENING, MORNING = ('T18:00:00+01:00', 'T22:00:00+01:00'), ('T05:00:00+01:00', 'T08:00:00+01:00')

# Two drafts: E ends with an evening, L reads E as its context and starts with the next morning, 7 hours later; 11 hours of
# rest are mandatory. The batch either puts one person on both duties, or puts them on the morning and frees the evening.
# What one check per duty leaves on L: the rest breaches it names, and whether it still counts as current.
TABLE = [
    pytest.param('added', 'LEL', 1, True, id='added-L E L'),
    pytest.param('added', 'LE', 0, False, id='added-L E'),
    pytest.param('added', 'EL', 1, True, id='added-E L'),
    pytest.param('cleared', 'LEL', 0, True, id='cleared-L E L'),
    pytest.param('cleared', 'LE', 1, False, id='cleared-L E'),
    pytest.param('cleared', 'EL', 0, True, id='cleared-E L'),
]


def rota(h, week, duties, *, context=None, **access):
    """A draft of one week (0: 12 October) with these duties (`duties(workspace)`), and its sessions by start."""
    start = date(2026, 10, 12) + timedelta(weeks=week)
    w = h.command('coordinator', 'workspace.create', {'name': f'Synthetic week {week}', 'starts_on': str(start),
                                                      'ends_on': str(start + timedelta(weeks=1)), **access})['workspace']
    h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [
        {'item_kind': 'shift.create', 'target_id': w['id'], 'expected_revision': w['revision'], 'payload': payload}
        for payload in duties(w)]})
    if context:
        h.command('coordinator', 'workspace.context', {'context_draft_id': context['id'], 'reason': REASON},
                  w['id'], h.detail(w)['workspace']['revision'])
    page = h.detail(w)
    return page['workspace'], sorted(page['shifts'], key=lambda row: row['start'])


def two_linked_rotas(h, case, order):
    """The later draft and the batch: `order` names the rota of each edit; L's first of two is a duty of its own."""
    person, other = h.seed['people'][:2]
    typ = open_type(h)
    h.policy({'kind': 'min_rest', 'hours': 11})
    earlier, (evening,) = rota(h, 0, lambda w: [duty(h, w, 14, [] if case == 'added' else [person], typ=typ, times=EVENING)])
    later, (morning, idle) = rota(h, 1, lambda w: [duty(h, w, 15, typ=typ, times=MORNING), duty(h, w, 18, typ=typ)], context=earlier)
    edits = {'E': [edit(earlier, evening, people=[person] if case == 'added' else [])],
             'L': [edit(later, idle, people=[other]), edit(later, morning, people=[person])][-order.count('L'):]}
    return later, sent(later, [edits[name].pop(0) for name in order])


@contextmanager
def saves(monkeypatch):
    """The rota of every save and check while this is open: one per duty, or one per rota."""
    seen, original = [], planning.changed

    def changed(db, actor, workspace, *args, **options):
        seen.append(workspace.id)
        return original(db, actor, workspace, *args, **options)
    with monkeypatch.context() as patched:
        patched.setattr(planning, 'changed', changed)
        yield seen


def run(h, monkeypatch, payload):
    """Preview and save one batch: the preview, and how many saves and checks each of the two ran."""
    with saves(monkeypatch) as previewed:
        status, preview = post(h, '/api/commands/preview', {'payload': payload})
    assert status == 200, preview
    with saves(monkeypatch) as applied:
        status, reply = post(h, '/api/commands', {'payload': payload, 'expected_fingerprint': preview['fingerprint']})
    assert status == 200 and reply['counts']['changed'] == len(payload['items']), reply
    return preview, (len(previewed), len(applied))


def breaches(findings):
    return sum(f['code'] == 'MIN_REST' and f['severity'] == 'error' for f in findings)


def checks(h, workspace):
    """The stored check as the page reads it, whether the page takes it for current, and a whole check made now."""
    page = h.detail(workspace)
    kept = page['workspace']['validation']
    with transaction(h.app.state.engine) as db:
        fresh = planning.revalidate(db, db.get(m.Workspace, workspace['id']), store=False)
    return SimpleNamespace(stored=kept, current=page['current_fingerprint'] == kept['fingerprint'], fresh=fresh)


@both_databases
@pytest.mark.parametrize('case, order, stored, current', TABLE)
def test_a_rota_read_by_another_of_the_batch_is_checked_after_every_duty(h, monkeypatch, case, order, stored, current):
    later, payload = two_linked_rotas(h, case, order)
    preview, counted = run(h, monkeypatch, payload)
    check = checks(h, later)
    lasting = int(case == 'added')
    assert breaches(check.fresh['findings']) == lasting
    assert (breaches(check.stored['findings']), check.stored['valid'], check.current) == (stored, not stored, current)
    if case == 'added' or order == 'LEL':
        assert bool(breaches(preview['warnings'])) == bool(lasting)
    # One save per duty: in the preview, then in the trial and the write.
    assert counted == (len(order), 2 * len(order))


@both_databases
@pytest.mark.parametrize('case, order, _stored, _current', TABLE)
def test_every_edit_of_the_batch_is_written_before_any_rota_is_checked(h, monkeypatch, case, order, _stored, _current):
    """The second net alone: were linked rotas to share their checks, each check would still read the whole batch."""
    monkeypatch.setattr(bulk, '_checks_each_duty', lambda *_: False, raising=False)
    later, payload = two_linked_rotas(h, case, order)
    _, counted = run(h, monkeypatch, payload)
    check = checks(h, later)
    lasting = int(case == 'added')
    assert breaches(check.fresh['findings']) == lasting
    assert (breaches(check.stored['findings']), check.stored['valid'], check.current) == (lasting, not lasting, True)
    assert counted == (2, 2)


@both_databases
@pytest.mark.parametrize('between', [1, 2])
def test_a_chain_of_context_drafts_outside_the_batch_still_links_its_ends(h, monkeypatch, between):
    person, typ = h.seed['people'][0], open_type(h)
    chain, context = [], None
    for week in range(between + 2):
        chain.append(rota(h, week, lambda w, first=9 + 7 * week: [duty(h, w, day, typ=typ) for day in (first, first + 2)],
                          context=context))
        context = chain[-1][0]
    (first, early), (last, late) = chain[0], chain[-1]
    _, counted = run(h, monkeypatch, sent(last, [edit(last, late[0], people=[person]), edit(first, early[0], people=[person]),
                                                 edit(last, late[1], people=[person])]))
    assert counted == (3, 6)
    check = checks(h, last)
    assert check.current and check.stored['valid'] == check.fresh['valid']


@both_databases
def test_a_batch_with_a_group_editor_s_rota_is_checked_after_every_duty(h, monkeypatch):
    """This editor may change one group of the period's rota, and everything in their ordinary draft beside it."""
    from .test_p2_groups import _build_integrated
    from .test_planning_groups_drafts import tree
    a, b = h.seed['people'][:2]
    integrated, shift, _ = _build_integrated(h, people=[a], membership=tree(a, b))
    ordinary, rows = rota(h, 0, lambda w: [duty(h, w, day, [a]) for day in (9, 11)], purpose='alternative', visibility='shared')
    _, counted = run(h, monkeypatch, sent(ordinary, [edit(ordinary, rows[0], people=[b]), edit(integrated, shift, people=[b]),
                                                     edit(ordinary, rows[1], people=[b])]))
    assert counted == (3, 6)
    for workspace in (integrated, ordinary):
        check = checks(h, workspace)
        assert sorted(f['code'] for f in check.stored['findings']) == sorted(f['code'] for f in check.fresh['findings'])


@both_databases
@pytest.mark.parametrize('held', ['unlinked', 'replaced', 'links'])
def test_no_check_is_stored_while_an_edit_of_the_batch_is_held_back(h, held):
    """An edit held back for any rota of the batch, not only for the one that is checked."""
    workspace, _ = rota(h, 0, lambda w: [duty(h, w, 9)])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        before, other = row.validation, {held: ['a synthetic edit']}
        db.info['bulk'] = {'session_edits': {'another rota': other}}
        try:
            with pytest.raises(Problem) as refused:
                planning.revalidate(db, row)
            assert (refused.value.status, refused.value.code) == (500, 'CHECK_BEFORE_WRITE')
            assert row.validation is before
            planning.revalidate(db, row, store=False)  # A check nobody keeps can mislead nobody.
            assert row.validation is before
            other.clear()
            planning.revalidate(db, row)
            assert row.validation is not before
        finally:
            db.info.pop('bulk')
            db.rollback()
