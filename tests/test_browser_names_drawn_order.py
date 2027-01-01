"""Who leaves stands before who joins, as drawn: names in Arabic or Latin letters around the arrow of a published change,
measured on the screen (the text itself always holds them in order)."""
import os
from datetime import timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import now
from .browser_seed import seeded
from .governance_support import identity
from .test_browser import browser, live_server, navigate, reads_settled, restart_app, sign_in  # noqa: F401
from .test_browser_requests import published

pytestmark = pytest.mark.browser
SIZES = {'desktop': {'width': 1440, 'height': 900}, 'phone': {'width': 390, 'height': 844}}
SHOTS = os.getenv('NAMES_SHOTS')  # a folder: a picture of each measured part
NAMES = {
    'Arabic': ('أمينة الاختبار', 'سالم التجربة', 'ليلى المثال'),
    'Arabic, then Latin': ('أمينة الاختبار', 'Benno Sample', 'Carla Sample'),
    'Latin, then Arabic': ('Anna Sample', 'سالم التجربة', 'ليلى المثال'),
    'Latin': ('Anna Sample', 'Benno Sample', 'Carla Sample'),
}
# Measured on the phone, where lines are short.
MORE = {
    'title and brackets': ('Dr أمينة الاختبار (test)', 'Dr سالم التجربة (test)', 'د. ليلى المثال (test)'),
    'digits': ('أمينة 1', 'سالم 22', 'ليلى 333'),
    'very long': ('أمينة بنت عبد الرحمن بن سليمان الاختبار الطويل جدا', 'سالم بن عبد العزيز بن إبراهيم التجربة الطويلة جدا', 'ليلى بنت محمد بن عبد الله المثال الطويل جدا'),
}
# The first line on the screen in `box` that holds these words in this order, and whether each is drawn before the next
# (left to right, line by line).
DRAWN = """(box, words) => {
  const holds = n => {let from = 0; return words.every(w => {const i = n.textContent.indexOf(w, from); from = i + w.length; return i >= 0;});};
  const line = [...box.querySelectorAll('h1, strong, small, span')].find(n => holds(n) && ![...n.children].some(holds) && n.checkVisibility());
  if (!line) return 'not there: ' + box.textContent;
  const at = word => {
    const walk = document.createTreeWalker(line, NodeFilter.SHOW_TEXT), range = document.createRange();
    for (let n; (n = walk.nextNode());) {const i = n.data.indexOf(word); if (i >= 0) {range.setStart(n, i); range.setEnd(n, i + word.length);
      const parts = [...range.getClientRects()], top = Math.min(...parts.map(r => r.top)), first = parts.filter(r => r.top - top <= 4);
      return {top, left: Math.min(...first.map(r => r.left)), right: Math.max(...first.map(r => r.right))};}}
  };
  const boxes = words.map(at);
  return boxes.every((b, i) => !i || b.top > boxes[i - 1].top + 4 || Math.abs(b.top - boxes[i - 1].top) <= 4 && b.left >= boxes[i - 1].right - 1);
}"""


@seeded
def changed_rota(h):
    """A published rota: on Monday two people leave and one joins, Tuesday and Wednesday are swapped, one moves to Friday."""
    p, w = h.seed['people'], h.workspace('Names in order')
    for day, people in ((5, p[:2]), (6, p[:1]), (7, p[1:2]), (9, p[:1])):
        w = h.shift(w, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00', people=people)['workspace']
    pub = h.publish(w)['publication_id']
    monday, tuesday, wednesday, friday = sorted(
        h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts'], key=lambda s: s['start'])
    seat = lambda s, person: next(x['id'] for x in s['participants'] if x['person_id'] == person)
    revision = None
    for change in ({'kind': 'replace', 'shift_id': monday['id'], 'assignment_id': seat(monday, p[0]), 'person_id': p[2]},
                   {'kind': 'swap', 'shift_id': tuesday['id'], 'assignment_id': seat(tuesday, p[0]),
                    'target_shift_id': wednesday['id'], 'target_assignment_id': seat(wednesday, p[1])},
                   {'kind': 'move', 'shift_id': monday['id'], 'assignment_id': seat(monday, p[1]), 'target_shift_id': friday['id']}):
        reply = h.command('coordinator', 'publication.change', {**change, 'reason': 'Arrange the week'}, target=pub, revision=revision)
        revision = reply['workspace']['revision']
    return pub, monday, revision


def call(h, names):
    with transaction(h.app.state.engine, write=True) as db:
        for person, name in zip(h.seed['people'], names):
            row = db.get(m.Person, person)
            row.display_name, row.revision = name, row.revision + 1


def in_pairs(size):
    kinds = list(NAMES if size == 'desktop' else {**NAMES, **MORE})
    return [(size, kinds[i:i + 2]) for i in range(0, len(kinds), 2)]


@pytest.mark.parametrize('size, kinds', [case for size in SIZES for case in in_pairs(size)], ids=lambda x: x if isinstance(x, str) else ' and '.join(x))
def test_who_leaves_is_drawn_before_who_joins(browser, live_server, h, size, kinds):
    pub, monday, revision = changed_rota(h)
    got, sets = {}, {kind: {**NAMES, **MORE}[kind] for kind in kinds}

    def measure(page, where, box, lines):
        expect(box).to_be_visible()
        reads_settled(page)
        for what, words in lines.items():
            got[f'{where} · {what}'] = box.evaluate(DRAWN, words)
        if SHOTS:
            folder = Path(SHOTS)
            folder.mkdir(parents=True, exist_ok=True)
            box.screenshot(path=str(folder / f'{size} - {where}.png'))

    context, page = sign_in(browser, live_server, 'coordinator', SIZES[size])
    try:
        for kind, names in sets.items():
            first, second, third = names
            call(h, names)
            restart_app(page)
            navigate(page, f"schedule/week/2026-10-05?edit=none&shift={monday['id']}&panel=session")
            panel = page.locator('.dock-panel')
            replaced = {'replace': [first, '→', third], 'move': [second, '→', 'Fri']}
            measure(page, f'{kind} - session', panel, replaced)
            got[f'{kind} - session · Undo'] = panel.get_by_role('button', name=f'Undo: {first} to {third}', exact=True).count() == 1
            navigate(page, 'schedule/week/2026-10-05?edit=none')
            page.locator('.pc-chip').click()
            changes = page.locator('.dock-panel.pc-panel')
            expect(changes.locator('.pc-changes li')).to_have_count(3)
            measure(page, f'{kind} - change list', changes, {**replaced, 'swap': [first, '⇄', second]})
            got[f'{kind} - change list · Undo'] = changes.get_by_role(
                'button', name=f'Undo this change: {first} with {second}', exact=True).count() == 1
    finally:
        context.close()
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Arrange the week'}, target=pub, revision=revision)
    context, page = sign_in(browser, live_server, 'approver', SIZES[size])
    try:
        for kind, names in sets.items():
            first, second, third = names
            call(h, names)
            restart_app(page)
            navigate(page, 'schedule?approve=' + sent['workspace']['id'])
            changes = page.get_by_role('region', name='What changes').last
            # Monday's absence note repeats the first name after the arrow, so a search
            # across duties can mistake that row for Wednesday's half of the swap.
            for day, lines in {
                'Mon 5 Oct': {'one leaves': [first, '→', third], 'another leaves': [second, '→', third]},
                'Tue 6 Oct': {'swap, one duty': [first, '→', second]},
                'Wed 7 Oct': {'swap, the other': [second, '→', first]},
                'Fri 9 Oct': {'move': ['Open place', '→', second]},
            }.items():
                duty = changes.get_by_role('listitem').filter(has=page.locator('small', has_text=day))
                measure(page, f'{kind} - approver {day}', duty, lines)
    finally:
        context.close()
    assert got == dict.fromkeys(got, True)


@pytest.mark.parametrize('kind, rota', [('give', 'October'), ('give', 'مناوبات المثال'), ('exchange', 'مناوبات المثال')],
                         ids=['give-away', 'give-away in an Arabic rota', 'exchange in an Arabic rota'])
def test_the_approver_of_a_swap_sees_who_gives_first_everywhere(browser, live_server, h, kind, rota):
    """The rota is named after the two people: Home, its title, the approval and its changes say the same."""
    giver, taker = h.seed['people'][:2]
    identity(h, 'staff_two', ['staff'], taker)
    publication = published(h, days=2)
    first, second, _ = NAMES['Arabic']
    call(h, NAMES['Arabic'])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, db.get(m.Publication, publication).workspace_id).name = rota
    step = lambda role, name, swap, **more: h.command(role, 'swap.' + name, {'reason': 'Agreed', **more}, swap['id'], swap['revision'])['swap']
    duties = {role: h.get(role, '/api/swaps/options')['assignments'][0]['assignment_id'] for role in ('staff', 'staff_two')}
    swap = h.command('staff', 'swap.offer', {'kind': kind, 'publication_id': publication, 'assignment_id': duties['staff'],
        'recipient_person_id': taker, 'expires_at': (now() + timedelta(days=1)).isoformat(), 'reason': 'Agreed'})['swap']
    swap = step('staff_two', 'accept', swap) if kind == 'give' else step('staff_two', 'counteroffer', swap, assignment_id=duties['staff_two'])
    swap = step('staff', 'confirm', swap)
    context, page = sign_in(browser, live_server, 'approver', SIZES['desktop'])
    try:
        named = [rota, 'swap', first, ' to ' if kind == 'give' else ' with ', second]
        navigate(page, 'home')
        reads_settled(page)
        got = {'home': page.locator('#main').evaluate(DRAWN, named)}
        if SHOTS:
            page.screenshot(path=str(Path(SHOTS) / f'{kind} - {rota} - home.png'))
        navigate(page, 'schedule?approve=' + swap['workspace_id'])
        dialog = page.locator('dialog[open]')
        expect(dialog.get_by_role('region', name='What changes')).to_be_visible()
        reads_settled(page)
        got |= {'title': page.locator('.rota-switcher').evaluate(DRAWN, named), 'approval': dialog.evaluate(DRAWN, named),
                'changes': dialog.get_by_role('region', name='What changes').evaluate(DRAWN, [first, '→', second])}
        if SHOTS:
            page.screenshot(path=str(Path(SHOTS) / f'{kind} - {rota} - approval.png'))
        assert got == dict.fromkeys(got, True)
    finally:
        context.close()
