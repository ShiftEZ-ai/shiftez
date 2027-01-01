"""SW3-C-07: who swapped with whom is read only by the two swappers and the swap reviewers, never by colleagues."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.common import neutral_notification_title, rota_names
from apps.worker.main import process_one
from .governance_support import transition
from .test_staff_swaps import _build_source_pair, fixed_clock, offered, source_pair  # noqa: F401 (autouse clock)

SUFFIX = ' · swap '


def published_swap(h, source=None):
    pid, first, second, _ = source or source_pair(h, third=True)
    row = offered(h, pid, first)
    row = transition(h, row, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'Offer this exact duty'})['swap']
    row = transition(h, row, 'confirm')['swap']
    workspace = h.detail(row['workspace_id'])['workspace']
    published = h.lifecycle(workspace, 'approve', 'approver')
    assert published['workspace']['status'] == 'published'
    for _ in range(50):
        if not process_one(h.app.state.engine):
            break
    return row, published['publication_id']


def names(h):
    with transaction(h.app.state.engine) as db:
        return [db.get(m.Person, pid).display_name for pid in h.seed['people'][:2]]


def labels(h, role, publication_id):
    """Every rota label a reader is shown for the amendment, across the reads that carry one."""
    found = [n['title'] for n in h.get(role, '/api/notifications')['notifications'] if n['kind'] == 'publication']
    found += [p['name'] for p in h.get(role, '/api/publications')['publications'] if p['id'] == publication_id]
    found.append(h.get(role, '/api/publications/' + publication_id)['snapshot']['workspace']['name'])
    days = h.get(role, '/api/schedule/days?start=2026-10-04&end=2026-10-07')
    found += [s['name'] for s in days.get('sources', []) if s.get('id') == publication_id]
    home = h.get(role, '/api/home')
    found += [i.get('rota_name') for i in home.get('attention', []) if i.get('rota_name')]
    return found


def test_colleagues_never_read_the_swappers_names(h):
    _, publication_id = published_swap(h)
    first, second = names(h)
    colleague = labels(h, 'staff_three', publication_id)
    assert colleague, 'the third doctor is on the amendment and reads its label'
    assert not [label for label in colleague if first in label or second in label or SUFFIX in label]
    for role in ('staff', 'staff_two', 'coordinator'):
        assert any(first in label and second in label for label in labels(h, role, publication_id)), role


def test_names_stored_before_the_fix_are_redacted_per_reader(h):
    swap, publication_id = published_swap(h)
    first, second = names(h)
    legacy = f'Rota{SUFFIX}{first} ↔ {second}'
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Workspace).where(m.Workspace.id == swap['workspace_id']).values(name=legacy))
        event = db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == 'publication:' + publication_id))
        db.execute(update(m.Notification).where(m.Notification.outbox_id == event).values(title=legacy + ' published'))
        if not db.scalar(select(m.Notification.id).where(m.Notification.outbox_id == event,
                                                         m.Notification.identity_id == h.seed['identities']['staff_three'])):
            db.add(m.Notification(outbox_id=event, identity_id=h.seed['identities']['staff_three'],
                                  title=legacy + ' published', message='The rota is final.'))
    colleague = [n['title'] for n in h.get('staff_three', '/api/notifications')['notifications'] if n['kind'] == 'publication']
    assert 'Rota published' in colleague and not [t for t in colleague if first in t or second in t]
    assert any(t == legacy + ' published' for t in [n['title'] for n in h.get('staff', '/api/notifications')['notifications']])
    rows = {p['id']: p['name'] for p in h.get('staff_three', '/api/publications')['publications']}
    assert first not in rows.get(publication_id, '') and second not in rows.get(publication_id, '')


def test_wishes_and_fairness_use_each_readers_rota_name(h):
    swap, publication_id = published_swap(h)
    first, second = names(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Workspace).where(m.Workspace.id == swap['workspace_id'])
                   .values(name=f'Rota{SUFFIX}{first} ↔ {second}'))
    window = '2026-10-04', '2026-10-11'
    for role, person, full in (('staff_three', 2, False), ('staff', 0, True), ('staff_two', 1, True),
                               ('coordinator', 0, True), ('approver', 0, True), ('auditor', 0, False)):
        settled = h.get(role, '/api/wishes?start={}&end={}'.format(*window))['settled']
        drill = h.get(role, '/api/fairness/sessions?person_id={}&starts_on={}&ends_on={}'.format(
            h.seed['people'][person], *window))['publications']
        listed = f'Rota{SUFFIX}{first} with {second}' if full else 'Rota'
        assert listed in [row['name'] for row in settled], role
        assert [row['name'] for row in drill if row['publication_id'] == publication_id] == [listed], role
        if not full:
            assert not [row['name'] for row in (*settled, *drill) if SUFFIX in row['name']], role


@pytest.mark.parametrize('first, second', [('Staff 01(test)', 'Staff 02(test)'), ('أمينة الاختبار', 'سالم التجربة')])
@pytest.mark.parametrize('between', ['→', '↔', 'to', 'with'])
def test_a_stored_title_loses_both_names_however_they_were_joined(first, second, between):
    """Titles stored earlier hold an arrow, newer ones a word; a long one was cut anywhere at 160 characters."""
    for rota in ('October', 'مناوبات المثال', 'R' * 120, 'R' * 145):
        label = f'{rota}{SUFFIX}{first} {between} {second}'[:160]
        for before, after in (('', ' published'), ('', ' was replaced'), ('Your duties in ', ' changed')):
            shown = neutral_notification_title(before + label + after)
            assert shown == before + rota + after
            assert first not in shown and second not in shown and SUFFIX not in shown


@pytest.mark.parametrize('kind, between', [('give', 'to'), ('exchange', 'with')])
@pytest.mark.parametrize('first, second', [
    ('Benedikta Beispiel-Musterfrau (test)', 'Dr سالم عبد الرحمن التجربة الطويلة (test)'), ('Ann', 'Ben'), ('A' * 160, 'B' * 160)])
@pytest.mark.parametrize('rota', ['October', 'R' * 150, 'مناوبات ' * 18])
def test_a_long_rota_name_gives_way_to_who_gives_and_who_takes(kind, between, first, second, rota):
    row = SimpleNamespace(workspace_id='w', proposer_person_id='a', recipient_person_id='b', kind=kind)
    db = SimpleNamespace(scalars=lambda _: [row], execute=lambda _: SimpleNamespace(all=lambda: [('a', first), ('b', second)]))
    label = rota_names(db, ['approver'], None, {'w': rota})['w']
    own, suffix, people = label.partition(SUFFIX)
    assert len(label) <= 160 and suffix and own and rota.startswith(own.removesuffix('…'))
    if len(first) < 160:  # names of any likely length stay whole
        assert people == f'{first} {between} {second}'
    for title, neutral in ((f'{label} published', f'{own} published'), (f'Your duties in {label} changed', f'Your duties in {own} changed')):
        assert len(title) <= 200 and neutral_notification_title(title) == neutral


@pytest.mark.parametrize('kind, between', [('give', 'to'), ('exchange', 'with')])
def test_a_shortened_name_says_so_and_a_label_that_fits_is_left_alone(kind, between):
    row = SimpleNamespace(workspace_id='w', proposer_person_id='a', recipient_person_id='b', kind=kind)
    word = lambda letter, length: (letter * length)[:length - 1] + letter.lower()
    lengths = sorted({*range(1, 161, 9), 2, 62, 63, 64, 65, 66, 120, 125, 126, 127, 128, 129, 160})
    for rota in (word('R', n) for n in (1, 7, 19, 20, 21, 60, 145, 160)):
        for first in (word('G', n) for n in lengths):
            for second in (word('T', n) for n in lengths):
                db = SimpleNamespace(scalars=lambda _: [row], execute=lambda _: SimpleNamespace(all=lambda: [('a', first), ('b', second)]))
                label = rota_names(db, ['approver'], None, {'w': rota})['w']
                own, suffix, people = label.partition(SUFFIX)
                giver, taker = people.split(f' {between} ')
                assert len(label) <= 160 and suffix, label
                for shown, whole in ((own, rota), (giver, first), (taker, second)):
                    assert shown == whole or shown.endswith('…') and len(shown) > 1 and whole.startswith(shown[:-1]), label
                room = 160 - len(f'{SUFFIX} {between} ') - min(len(rota), 20)
                if len(first) + len(second) <= room:  # both fit: whole, and only the rota's name makes room
                    left = 160 - len(SUFFIX + people)
                    assert (giver, taker, own) == (first, second, rota if len(rota) <= left else rota[:left - 1] + '…'), label
                else:
                    shorter, longer = sorted(((first, giver), (second, taker)), key=lambda pair: len(pair[0]))
                    assert longer[1] != longer[0] and (shorter[1] == shorter[0] or len(shorter[0]) > room // 2), label


def test_rota_words_survive_publication_and_swap_but_stored_people_do_not(h):
    name = 'Ward · swap week October'
    source = _build_source_pair(h, third=True, name=name)
    original = source[3]['workspace']
    assert original['name'] == name
    assert h.detail(original['id'])['workspace']['name'] == name
    swap, pid = published_swap(h, source)
    first, second = names(h)
    wid = swap['workspace_id']
    assert h.detail(wid)['workspace']['name'] == f'{name}{SUFFIX}{first} with {second}'
    assert h.get('staff_three', '/api/publications/' + pid)['snapshot']['workspace']['name'] == name
    with transaction(h.app.state.engine, write=True) as db:
        assert db.get(m.Workspace, wid).name == name
        event = db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == 'publication:' + pid))
        reader = h.seed['identities']['staff_three']
        note = db.scalar(select(m.Notification).where(m.Notification.outbox_id == event,
                                                      m.Notification.identity_id == reader))
        # Unchanged colleagues may not receive the publication. Seed the earlier stored notice explicitly.
        if note is None:
            note = m.Notification(outbox_id=event, identity_id=reader, title=name + ' published', message='The rota is final.')
            db.add(note)
            db.flush()
        note_id = note.id
    for stored, expected in ((name, name), (name[:-3], 'Ward'), (name + SUFFIX + first + ' ↔ ' + second, name),
                             (name + SUFFIX + first[:4], name)):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, wid).name = stored
            db.get(m.Notification, note_id).title = stored + ' published'
        with transaction(h.app.state.engine) as db:
            assert rota_names(db, (), None, {wid: stored})[wid] == expected
        titles = {n['id']: n['title'] for n in h.get('staff_three', '/api/notifications')['notifications']}
        assert titles[note_id] == expected + ' published'


def test_non_swap_amendment_built_on_swap_publication_never_leaks_swappers(h):
    from apps.api.auth import Actor
    from apps.api.services.published_changes import new_workspace
    from apps.worker.main import publication_labels

    name = 'Ward · swap week October'
    source = _build_source_pair(h, third=True, name=name)
    swap, swap_pid = published_swap(h, source)
    first, second = names(h)
    legacy = f'{name}{SUFFIX}{first} ↔ {second}'

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, swap['workspace_id']).name = legacy
        pub = db.get(m.Publication, swap_pid)
        actor = Actor(identity_id=h.seed['identities']['coordinator'], organisation_id=h.seed['organisation_id'],
                      department_id=h.seed['department_id'], person_id=h.seed['people'][0], roles=('coordinator',),
                      display_name='Coordinator', session_id='test-session')
        fresh_amend = new_workspace(db, actor, pub)
        assert fresh_amend.name == name
        assert first not in fresh_amend.name and second not in fresh_amend.name

        # Legacy non-swap amendment (base_publication_id set, no SwapRequest) that already stored swapper names.
        legacy_amend = m.Workspace(
            department_id=h.seed['department_id'], created_by=actor.identity_id, last_edited_by=actor.identity_id,
            name=legacy, starts_on=pub.starts_on, ends_on=pub.ends_on, base_publication_id=pub.id,
        )
        db.add(legacy_amend)
        db.flush()
        legacy_pub = m.Publication(
            department_id=h.seed['department_id'], workspace_id=legacy_amend.id, sequence=pub.sequence + 1,
            current=False, starts_on=pub.starts_on, ends_on=pub.ends_on, published_by=actor.identity_id,
            snapshot=pub.snapshot, validation=pub.validation, fingerprint=pub.fingerprint,
        )
        db.add(legacy_pub)
        db.flush()
        event = m.Outbox(department_id=h.seed['department_id'], event_key='publication:' + legacy_pub.id,
                         kind='publication', payload={'publication_id': legacy_pub.id})
        db.add(event)
        db.flush()
        note = m.Notification(outbox_id=event.id, identity_id=h.seed['identities']['staff_three'],
                              title=legacy + ' published', message='The rota is final.')
        db.add(note)
        db.flush()
        amend_id, note_id = legacy_amend.id, note.id
        assert rota_names(db, (), None, {amend_id: legacy})[amend_id] == name
        assert publication_labels(db, legacy_pub) == (set(), name, name)

    assert h.detail(amend_id)['workspace']['name'] == name
    listed = {row['id']: row['name'] for row in h.get('auditor', '/api/workspaces')['workspaces']}
    assert listed[amend_id] == name
    titles = {n['id']: n['title'] for n in h.get('staff_three', '/api/notifications')['notifications']}
    assert titles[note_id] == name + ' published'
    assert first not in titles[note_id] and second not in titles[note_id]


def test_chained_swaps_on_rota_with_swap_words_preserve_root_name_and_hide_swappers(h):
    name = 'Ward · swap week October'
    source = _build_source_pair(h, third=True, name=name)
    swap1, pid1 = published_swap(h, source)
    first, second = names(h)
    with transaction(h.app.state.engine, write=True) as db:
        pub1 = db.get(m.Publication, pid1)
        w2 = m.Workspace(
            department_id=h.seed['department_id'], created_by=h.seed['identities']['coordinator'],
            last_edited_by=h.seed['identities']['coordinator'], name=f'{name}{SUFFIX}{first} ↔ {second}',
            starts_on=pub1.starts_on, ends_on=pub1.ends_on, base_publication_id=pub1.id,
        )
        db.add(w2)
        db.flush()
        s1 = db.get(m.SwapRequest, swap1['id'])
        s2 = m.SwapRequest(
            department_id=h.seed['department_id'], publication_id=pub1.id, workspace_id=w2.id,
            proposer_id=s1.proposer_id, proposer_person_id=s1.proposer_person_id,
            recipient_id=s1.recipient_id, recipient_person_id=s1.recipient_person_id,
            first_assignment_id=s1.first_assignment_id, second_assignment_id=s1.second_assignment_id,
            expires_at=s1.expires_at, reason=s1.reason, kind='exchange', status='published',
        )
        db.add(s2)
        db.flush()
        w2_id = w2.id
        assert rota_names(db, (), None, {w2_id: w2.name})[w2_id] == name
        assert rota_names(db, ('coordinator',), None, {w2_id: w2.name})[w2_id] == f'{name}{SUFFIX}{first} with {second}'
        w2.name = name
        db.flush()
        assert rota_names(db, (), None, {w2_id: w2.name})[w2_id] == name


def test_legacy_truncated_and_varied_notification_titles_stay_safe():
    own = 'Ward · swap week October'
    first, second = 'Staff 01(test)', 'Staff 02(test)'
    # Truncated before " published": cannot be verified as a complete known wording, so stays safely short.
    assert neutral_notification_title(f'{own}{SUFFIX}{first[:4]}', own) == 'Ward'
    assert neutral_notification_title(f'Ward{SUFFIX}{first} ↔ {second[:3]}', 'Ward') == 'Ward'
    # "changed" and "goes on" wordings: verified own name survives; unverified/cut stays safely short.
    assert neutral_notification_title(f'Your duties in {own}{SUFFIX}{first} ↔ {second} changed', own) == f'Your duties in {own} changed'
    assert neutral_notification_title(f'Your duties in {own}{SUFFIX}{first[:4]} changed', own) == f'Your duties in {own} changed'
    assert neutral_notification_title(f'Your duties in Ward{SUFFIX}{first} ↔ {second} changed') == 'Your duties in Ward changed'
    assert neutral_notification_title(f'Your duty in {own}{SUFFIX}{first} ↔ {second} goes on', own) == f'Your duty in {own} goes on'
    assert neutral_notification_title(f'Your duty in {own}{SUFFIX}{first[:4]} goes on', own) == f'Your duty in {own} goes on'
    assert neutral_notification_title(f'Your duty in Ward{SUFFIX}{first} ↔ {second} goes on') == 'Your duty in Ward goes on'
