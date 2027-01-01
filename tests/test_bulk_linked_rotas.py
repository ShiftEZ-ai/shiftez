"""A batch of edits over rotas that read one another writes them all, then checks each rota once, after the draft it reads;
no check that missed a session of its batch passes for a current one (#4900)."""
from contextlib import contextmanager
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import bulk, planning
from .test_bulk_published_duties_batched import REASON, duty, edit, open_type, post, sent

both_databases = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
EVENING, MORNING = ('T18:00:00+01:00', 'T22:00:00+01:00'), ('T05:00:00+01:00', 'T08:00:00+01:00')

# Two drafts: E ends with an evening, L reads E as its context and starts with the next morning, 7 hours later; 11 hours of
# rest are mandatory. The batch either puts one person on both duties, or puts them on the morning and frees the evening.
TABLE = [pytest.param(case, order, id=f'{case}-{" ".join(order)}') for case in ('added', 'cleared') for order in ('LEL', 'LE', 'EL')]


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
    """Preview and save one batch: the two replies, and how many saves and checks each of them ran."""
    with saves(monkeypatch) as previewed:
        status, preview = post(h, '/api/commands/preview', {'payload': payload})
    assert status == 200, preview
    with saves(monkeypatch) as applied:
        status, reply = post(h, '/api/commands', {'payload': payload, 'expected_fingerprint': preview['fingerprint']})
    assert status == 200 and reply['counts']['changed'] == len(payload['items']), reply
    return preview, reply, (len(previewed), len(applied))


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
@pytest.mark.parametrize('case, order', TABLE)
def test_each_linked_rota_is_checked_once_and_counts_every_edit_of_the_batch(h, monkeypatch, case, order):
    later, payload = two_linked_rotas(h, case, order)
    preview, _, counted = run(h, monkeypatch, payload)
    check = checks(h, later)
    lasting = int(case == 'added')
    assert breaches(preview['warnings']) == breaches(check.fresh['findings']) == lasting
    assert (breaches(check.stored['findings']), check.stored['valid'], check.current) == (lasting, not lasting, True)
    # One save per rota in the preview, and one in the write.
    assert counted == (2, 2)


@both_databases
@pytest.mark.parametrize('case, order', TABLE)
def test_the_batch_leaves_the_sessions_and_undo_that_one_check_per_duty_left(h, monkeypatch, case, order):
    """The same batch both ways on one database, with its Undo between: only the later rota's check may differ."""
    later, payload = two_linked_rotas(h, case, order)
    drafts = {item['target_id'] for item in payload['items']}

    def booked():
        return {ident: sorted((row['id'], row['start'], row['end'], sorted(p['person_id'] for p in row['participants']))
                              for row in h.detail(ident)['shifts']) for ident in drafts}

    def renewed():
        return {**payload, 'items': [{**item, 'expected_revision': h.detail(item['target_id'])['workspace']['revision']}
                                     for item in payload['items']]}
    before, seen = booked(), []
    for batched in (False, True):
        with monkeypatch.context() as patched:
            if not batched:
                patched.setattr(bulk, '_session_edits', lambda *_: False)
            _, reply, counted = run(h, monkeypatch, renewed())
        assert counted == ((2, 2) if batched else (len(order), 2 * len(order)))
        seen.append((booked(), breaches(checks(h, later).fresh['findings'])))
        status, undone = post(h, '/api/commands', {'payload': reply['undo']['payload']})
        assert status == 200, undone
        assert booked() == before
    assert seen[0] == seen[1] and seen[0][0] != before


@both_databases
def test_batched_unrelated_edits_leave_a_preexisting_draft_linked_breach_report_only(h):
    """A draft's existing cross-rota breach must not be attributed to an unrelated edit in the other draft."""
    person = h.seed['people'][0]
    typ = open_type(h)
    h.policy({'kind': 'min_rest', 'hours': 11})
    earlier, (evening,) = rota(h, 0, lambda w: [duty(h, w, 14, [person], typ=typ, times=EVENING)])
    later, (morning, idle) = rota(h, 1, lambda w: [duty(h, w, 15, [person], typ=typ, times=MORNING),
                                                   duty(h, w, 18, typ=typ)], context=earlier)

    payload = sent(later, [edit(later, idle, location_id=h.seed['locations'][1]),
                          edit(earlier, evening, location_id=h.seed['locations'][1])])
    status, preview = post(h, '/api/commands/preview', {'payload': payload})
    assert status == 200, preview
    assert not [finding for finding in preview['warnings'] if finding['code'] == 'MIN_REST']

    status, applied = post(h, '/api/commands', {'payload': payload, 'expected_fingerprint': preview['fingerprint']})
    assert status == 200, applied
    assert applied['counts']['changed'] == 2
    status, undone = post(h, '/api/commands', {'payload': applied['undo']['payload']})
    assert status == 200, undone


@both_databases
@pytest.mark.parametrize('between', [1, 2])
def test_the_ends_of_a_chain_of_context_drafts_outside_the_batch_are_each_checked_once(h, monkeypatch, between):
    person, typ = h.seed['people'][0], open_type(h)
    chain, context = [], None
    for week in range(between + 2):
        chain.append(rota(h, week, lambda w, first=9 + 7 * week: [duty(h, w, day, typ=typ) for day in (first, first + 2)],
                          context=context))
        context = chain[-1][0]
    (first, early), (last, late) = chain[0], chain[-1]
    _, _, counted = run(h, monkeypatch, sent(last, [edit(last, late[0], people=[person]), edit(first, early[0], people=[person]),
                                                    edit(last, late[1], people=[person])]))
    assert counted == (2, 2)
    for workspace in (first, last):
        check = checks(h, workspace)
        assert check.current and check.stored['valid'] == check.fresh['valid']


@both_databases
def test_a_chain_of_context_drafts_in_the_batch_is_checked_from_its_first_draft(h, monkeypatch):
    a, b = h.seed['people'][:2]
    typ = open_type(h)
    h.policy({'kind': 'min_rest', 'hours': 11})
    first, (evening,) = rota(h, 0, lambda w: [duty(h, w, 14, typ=typ, times=EVENING)])
    second, (morning, night) = rota(h, 1, lambda w: [duty(h, w, 15, typ=typ, times=MORNING), duty(h, w, 21, typ=typ, times=EVENING)],
                                    context=first)
    third, (dawn,) = rota(h, 2, lambda w: [duty(h, w, 22, typ=typ, times=MORNING)], context=second)
    payload = sent(third, [edit(third, dawn, people=[b]), edit(second, night, people=[b]), edit(second, morning, people=[a]),
                           edit(first, evening, people=[a])])
    status, preview = post(h, '/api/commands/preview', {'payload': payload})
    with saves(monkeypatch) as order:
        status, reply = post(h, '/api/commands', {'payload': payload, 'expected_fingerprint': preview['fingerprint']})
    assert status == 200, reply
    assert order == [first['id'], second['id'], third['id']]
    for workspace, expected in ((first, 0), (second, 1), (third, 1)):
        check = checks(h, workspace)
        assert breaches(check.stored['findings']) == breaches(check.fresh['findings']) == expected and check.current


@both_databases
def test_an_automatic_supervisor_counts_the_batch_s_earlier_edit_of_the_context_draft(h, monkeypatch):
    """One duty a fortnight with the same supervisor: chosen in the earlier draft, whose edit is still held back when the
    later duty is reached, that supervisor is not named again."""
    from .test_attachments import setup
    trainee, other, mentor, typ = setup(h, 'preferred')
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 14, 'group_by': 'supervisor'},
             {'person_id': trainee})
    earlier, (first,) = rota(h, 0, lambda w: [duty(h, w, 13, typ=typ)])
    later, (second,) = rota(h, 1, lambda w: [duty(h, w, 15, typ=typ)], context=earlier)
    pair = [{'person_id': person, 'participation': 'supervisor'} for person in (other, mentor)]
    chosen = [{'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': mentor}, *pair]
    open_pair = [{'person_id': trainee, 'participation': 'trainee'}, *pair]
    _, _, counted = run(h, monkeypatch, sent(later, [edit(earlier, first, people=chosen), edit(later, second, people=open_pair)]))
    assert counted == (2, 2)
    named = [p['supervisor_person_id'] for workspace in (earlier, later) for row in h.detail(workspace)['shifts']
             for p in row['participants'] if p['person_id'] == trainee]
    assert named == [mentor, None]
    check = checks(h, later)
    assert check.current and 'MAX_DUTIES' not in {f['code'] for f in (*check.stored['findings'], *check.fresh['findings'])}


@both_databases
@pytest.mark.parametrize('case', ['unsupervised_earlier', 'two_auto_named_reversed'])
def test_bulk_created_linked_rotas_name_after_all_rows_are_visible(h, case):
    """Bulk creation over linked rotas sees earlier manual and auto-named pairings before naming later rotas (#5154)."""
    from .test_attachments import setup

    trainee, other, mentor, typ = setup(h, 'preferred')
    plain = open_type(h)
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 14,
              'group_by': 'supervisor'}, {'person_id': trainee})
    earlier, _ = rota(h, 0, lambda w: [duty(h, w, 10, [], typ=typ)])
    later, _ = rota(h, 1, lambda w: [duty(h, w, 17, [], typ=typ)], context=earlier)
    first_start, first_end = EVENING
    second_start, second_end = MORNING

    def created(workspace, day, start, end, assignment_type, supervisor=None):
        s_at, e_at = f'2026-10-{day}{start}', f'2026-10-{day}{end}'
        return {'item_kind': 'shift.create', 'target_id': workspace['id'],
                'expected_revision': workspace['revision'], 'payload': {
                    'workspace_id': workspace['id'], 'assignment_type_id': assignment_type,
                    'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
                    'start': s_at, 'end': e_at, 'attributes': {},
                    'participants': [
                        {'person_id': trainee, 'start': s_at, 'end': e_at, 'participation': 'trainee',
                         **({'supervisor_person_id': supervisor} if supervisor else {})},
                        {'person_id': other, 'start': s_at, 'end': e_at, 'participation': 'supervisor'},
                        {'person_id': mentor, 'start': s_at, 'end': e_at, 'participation': 'supervisor'},
                    ]}}

    if case == 'unsupervised_earlier':
        items = [created(earlier, 18, first_start, first_end, plain, mentor),
                 created(later, 19, second_start, second_end, typ)]
    else:
        items = [created(later, 19, second_start, second_end, typ),
                 created(earlier, 18, first_start, first_end, typ)]

    payload = sent(later, items)
    status, preview = post(h, '/api/commands/preview', {'payload': payload})
    assert status == 200, preview
    status, reply = post(h, '/api/commands', {'payload': payload, 'expected_fingerprint': preview['fingerprint']})
    assert status == 200, reply

    named = [p.get('supervisor_person_id') for workspace in (earlier, later)
             for row in h.detail(workspace)['shifts'] for p in row['participants'] if p['person_id'] == trainee]
    assert named == [mentor, None]
    check = checks(h, later)
    assert check.current and 'MAX_DUTIES' not in {
        finding['code'] for finding in (*check.stored['findings'], *check.fresh['findings'])}


@both_databases
def test_a_batch_with_a_group_editor_s_rota_is_checked_after_every_duty(h, monkeypatch):
    """This editor may change one group of the period's rota, and everything in their ordinary draft beside it."""
    from .test_p2_groups import _build_integrated
    from .test_planning_groups_drafts import tree
    a, b = h.seed['people'][:2]
    integrated, shift, _ = _build_integrated(h, people=[a], membership=tree(a, b))
    ordinary, rows = rota(h, 0, lambda w: [duty(h, w, day, [a]) for day in (9, 11)], purpose='alternative', visibility='shared')
    _, _, counted = run(h, monkeypatch, sent(ordinary, [edit(ordinary, rows[0], people=[b]), edit(integrated, shift, people=[b]),
                                                     edit(ordinary, rows[1], people=[b])]))
    assert counted == (3, 6)
    for workspace in (integrated, ordinary):
        check = checks(h, workspace)
        assert sorted(f['code'] for f in check.stored['findings']) == sorted(f['code'] for f in check.fresh['findings'])


HELD = [('session_edits', 'unlinked'), ('session_edits', 'replaced'), ('session_edits', 'links'),
        ('session_creation', 'shifts'), ('session_creation', 'links')]


@both_databases
@pytest.mark.parametrize('kind, held', HELD, ids=[' '.join(part) for part in HELD])
def test_no_check_is_stored_while_a_session_of_the_batch_is_held_back(h, kind, held):
    """A new or edited session held back for any rota of the batch, not only for the one that is checked."""
    workspace, _ = rota(h, 0, lambda w: [duty(h, w, 9)])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        before, other = row.validation, {held: ['a synthetic session']}
        db.info['bulk'] = {kind: {'another rota': other}}
        try:
            with pytest.raises(RuntimeError, match='still unwritten'):
                planning.revalidate(db, row)
            assert row.validation is before
            planning.revalidate(db, row, store=False)  # A check nobody keeps can mislead nobody.
            assert row.validation is before
            other.clear()
            planning.revalidate(db, row)
            assert row.validation is not before
        finally:
            db.info.pop('bulk')
            db.rollback()


@both_databases
def test_an_edit_left_unwritten_refuses_the_whole_batch(h, monkeypatch):
    later, payload = two_linked_rotas(h, 'added', 'LE')
    _, preview = post(h, '/api/commands/preview', {'payload': payload})
    before = [h.detail(item['target_id']) for item in payload['items']]
    monkeypatch.setattr(planning, 'flush_session_edits', lambda db, batch: None)
    status, reply = post(h, '/api/commands', {'payload': payload, 'expected_fingerprint': preview['fingerprint']})
    assert status == 500, reply
    assert [h.detail(item['target_id']) for item in payload['items']] == before


def ordinary(h, name):
    """One batch of each kind the planner sends: new sessions, edits of one rota, of two, of linked ones, and both kinds mixed."""
    a, b = h.seed['people'][:2]
    if name == 'linked edits':
        return two_linked_rotas(h, 'added', 'LEL')[1]
    typ = open_type(h)
    first, rows = rota(h, 0, lambda w: [duty(h, w, day, [a], typ=typ) for day in (8, 9, 10)])
    second, more = rota(h, 1, lambda w: [duty(h, w, 15, [a], typ=typ)], context=first if name.startswith('linked') else None)
    new = [{'item_kind': 'shift.create', 'target_id': w['id'], 'expected_revision': w['revision'], 'payload': duty(h, w, day, [b], typ=typ)}
           for w, day in ((second, 17), (first, 12))]
    edits = [edit(first, row, people=[b], location_id=h.seed['locations'][1]) for row in rows]
    return sent(first, {'new': new[1:], 'linked new': new, 'edits': edits, 'edits of two rotas': [*edits, edit(second, more[0], people=[])],
                        'linked mixed': [*new, *edits]}[name])


@both_databases
@pytest.mark.parametrize('name', ['new', 'linked new', 'edits', 'edits of two rotas', 'linked edits', 'linked mixed'])
def test_an_ordinary_batch_and_its_undo_never_meet_the_refusal(h, monkeypatch, name):
    payload, asked, refused, original = ordinary(h, name), [], [], planning.require_batch_written

    def require(db):
        asked.append(1)
        try:
            original(db)
        except RuntimeError as error:
            refused.append(error)
            raise
    monkeypatch.setattr(planning, 'require_batch_written', require)
    _, reply, _ = run(h, monkeypatch, payload)
    status, undone = post(h, '/api/commands', {'payload': reply['undo']['payload']})
    assert status == 200, undone
    assert asked and refused == []
