"""The interactive schedule page as a reader gets it: chosen and saved in the real dialog, then opened from disk with no network."""
import csv
import io
import json
import re

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s

from .governance_support import identity
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_export_layouts import choose, open_dialog, save
from .test_browser_qa_planner import checked_rota, settled
from .test_browser_schedule_export_xlsx_csv import _published_two_session_rota

pytestmark = pytest.mark.browser

UNDER = """() => { let n = 0; const wrong = []; for (const b of document.querySelectorAll('.g [data-of]')) { n++;
    const r = b.getBoundingClientRect(), h = document.querySelector(`.h[data-day="${b.dataset.of}"]`).getBoundingClientRect(), c = (r.left + r.right) / 2;
    if (c < h.left || c > h.right) wrong.push(b.textContent); } return {n, wrong, wide: document.documentElement.scrollWidth - innerWidth}; }"""


def test_the_page_is_chosen_saved_and_read_from_disk_with_no_network(browser, live_server, h, tmp_path):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 1000})
    try:
        navigate(page, 'planner'); settled(page)
        dialog = open_dialog(page)
        choose(dialog, 'Format', 'Web page (HTML)')
        card = dialog.locator('.export-page-card')
        expect(card).to_contain_text('names')
        # What says most of a person is off until it is chosen; the window says what goes in before it is saved.
        for name in ('Leave days', 'Tags', 'Hours target'):
            expect(dialog.get_by_role('checkbox', name=name, exact=True)).not_to_be_checked()
        expect(dialog.get_by_role('status')).to_contain_text(re.compile(r'\d+ (person|people) · \d+ sessions? · \d+ days? · names, times'))
        expect(dialog.get_by_role('status')).to_contain_text('Draft, not published')
        holds = card.locator('.export-page-holds')
        expect(holds.get_by_text('locations', exact=True)).to_be_visible()
        dialog.get_by_role('region', name='In the page', exact=True).get_by_role('checkbox', name='Location', exact=True).uncheck()
        expect(holds.get_by_text('locations', exact=True)).to_have_count(0)
        # Places to fill are another part, and stay.
        expect(holds.get_by_text('open places', exact=True)).to_be_visible()
        path = save(page, dialog, 'Save HTML', tmp_path)
    finally:
        context.close()
    assert '(draft, not published)' in path.name
    # What the card no longer names is not in the file either.
    held = json.loads(re.search(r'id="page-data">(.*?)</script>', path.read_text(encoding='utf-8'), re.S)[1])
    assert held['places'] == [] and held['sessions'] and not [x for x in held['sessions'] if 'l' in x]
    assert not [x['name'] for x in h.get('admin', '/api/catalogues')['locations'] if json.dumps(x['name']) in json.dumps(held)]
    reader = browser.new_context(offline=True, viewport={'width': 1440, 'height': 900}, accept_downloads=True)
    faults, asked = [], []
    try:
        view = reader.new_page()
        view.on('pageerror', lambda e: faults.append(str(e))); view.on('console', lambda m: faults.append(m.text) if m.type in ('error', 'warning') else None)
        view.on('request', lambda r: asked.append(r.url) if not r.url.startswith(('file:', 'data:', 'blob:')) else None)
        view.goto(path.as_uri())
        expect(view.locator('.bar .draft')).to_have_text('Draft, not published')
        expect(view.locator('.g.grid .s').first).to_be_visible()
        # What is chosen is marked, in the row of quick views and in the View window.
        expect(view.locator('.quick .q[aria-pressed=true]')).to_have_text('Everything')
        view.get_by_role('button', name='View', exact=True).click()
        expect(view.get_by_role('radiogroup', name='Names', exact=True).get_by_role('radio', checked=True)).to_have_text('Full')
        view.get_by_role('button', name='Collapse all', exact=True).click(); view.keyboard.press('Escape')
        expect(view.locator('.g.grid .s')).to_have_count(0)
        view.locator('.band button').first.click()
        expect(view.locator('.g.grid .s').first).to_be_visible()
        for name in ('Grid', 'Staff', 'Coverage'):
            view.get_by_role('radio', name=name, exact=True).click()
            for width in (1440, 1000):
                view.set_viewport_size({'width': width, 'height': 900})
                at = view.evaluate(UNDER)
                assert at['n'] and not at['wrong'] and at['wide'] <= 0, (name, width, at)
        view.set_viewport_size({'width': 1440, 'height': 900})
        view.get_by_role('radio', name='Staff', exact=True).click()
        person = view.locator('button.r').first
        name = person.locator('b').inner_text(); person.click()
        window = view.get_by_role('dialog')
        expect(window.get_by_role('heading')).to_have_text(name)
        with view.expect_download() as got:
            window.get_by_role('button', name='Calendar (CSV)').click()
        rows = list(csv.DictReader(io.StringIO(open(got.value.path(), encoding='utf-8-sig', newline='').read())))
        assert rows and 'Location' not in rows[0] and all(name in r['People'] for r in rows)
        view.keyboard.press('Escape'); expect(window).to_have_count(0)
        view.keyboard.press('/'); view.keyboard.type(name.split()[0])
        expect(view.locator('.chip')).to_be_visible()
        view.keyboard.press('Escape'); expect(view.locator('.chip')).to_have_count(0)
        view.set_viewport_size({'width': 390, 'height': 844})
        view.get_by_role('radio', name='Grid', exact=True).click()
        expect(view.locator('.list .s').first).to_be_visible()
        assert view.evaluate('document.documentElement.scrollWidth') <= 390
    finally:
        reader.close()
    assert faults == [] and asked == []


TEAM = {'rank', 'programme', 'tags', 'places', 'open', 'away', 'rotations', 'targets'}


@pytest.mark.parametrize('role', ['staff', 'approver', 'programme_lead', 'auditor'])
def test_each_role_is_offered_and_given_only_what_its_schedule_shows(browser, live_server, h, tmp_path, role):
    """With every part it is offered switched on: the people are those this role reads, and no id of a record is in the file."""
    checked_rota(h); _published_two_session_rota(h)
    if role == 'programme_lead':
        identity(h, role, [role])
    # Both people of the published shared session are away from it since. Whom this role's own Schedule marks, the file marks.
    for person in h.seed['people'][:2]:
        h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'actual_absence', 'start': '2026-10-04T00:00:00+02:00',
            'end': '2026-10-05T00:00:00+02:00', 'private_reason': 'Synthetic absence'})
    offered = {k for k in s.PRINT_PAGE_PARTS if role != 'staff' or k not in TEAM} - ({'away'} if role != 'approver' else set())
    seen = h.get(role, '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    names = {seen['people'][p]['display_name'] for x in seen['shifts'] for p in [a['person_id'] for a in x['participants']] if p in seen['people']}
    context, page = sign_in(browser, live_server, role, {'width': 1440, 'height': 1000})
    try:
        navigate(page, 'schedule/week/2026-10-04')
        expect(page.locator('#schedule-view [data-person]').first).to_be_visible()
        struck = set(page.locator('#schedule-view .pchip.absent[data-person]:not(.lg-mark)').evaluate_all('ns => ns.flatMap(n => n.dataset.person.split(" "))'))
        dialog = open_dialog(page)
        choose(dialog, 'Format', 'Web page (HTML)')
        expect(dialog.get_by_text('Marks who is away on a duty, never why', exact=True)).to_have_count(1 if struck else 0)
        parts = dialog.get_by_role('region', name='In the page', exact=True).get_by_role('checkbox')
        expect(parts.first).to_be_visible()
        assert set(parts.evaluate_all('ns => ns.map(n => n.name)')) == {s.PRINT_PAGE_PARTS[k] for k in offered}
        for key in offered & set(s.PRINT_PAGE_ASKED):
            box = dialog.get_by_role('checkbox', name=s.PRINT_PAGE_PARTS[key], exact=True)
            expect(box).not_to_be_checked(); box.check(); expect(box).to_be_checked()
        web = save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8')
    finally:
        context.close()
    data = json.loads(re.search(r'id="page-data">(.*?)</script>', web, re.S)[1])
    assert names and {re.sub(r' \(\d+\)$', '', p['n']) for p in data['people']} == names
    ids = [*seen['people'], *(x['id'] for x in seen['shifts']), *seen['services'], *seen['locations']]
    assert not [i for i in ids if i in web] and 'Synthetic absence' not in web
    marked = {data['people'][w['p']]['n'] for x in data['sessions'] for w in x.get('w', ()) if 'A' in w.get('m', '')}
    assert marked == {seen['people'][p]['display_name'] for p in struck}
    if role == 'staff':
        assert struck == {h.seed['people'][0]}
        assert not {'away', 'rot', 'goal'} & set(data) and not [p for p in data['people'] if set(p) - {'n'}] and not [x for x in data['sessions'] if {'o', 'q'} & set(x)]
