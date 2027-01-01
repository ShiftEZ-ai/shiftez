"""The interactive schedule page as a reader gets it: chosen and saved in the real dialog, then opened from disk with no network."""
import csv
import io
import json
from pathlib import Path
import re

import pypdfium2
import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s
from packages.web_assets import WEB, bundle_directory

from .export_layout_support import days, people, run, schedule, session
from .governance_support import identity
from .test_browser import browser, holding, live_server, navigate, pause_clock, sign_in, wait_held  # noqa: F401
from .test_browser_export_layouts import choose, open_dialog, save
from .test_browser_qa_planner import checked_rota, settled
from .test_browser_schedule_export_xlsx_csv import _published_two_session_rota

pytestmark = pytest.mark.browser

UNDER = """() => { let n = 0; const wrong = []; for (const b of document.querySelectorAll('.g [data-of]')) { n++;
    const r = b.getBoundingClientRect(), h = document.querySelector(`.h[data-day="${b.dataset.of}"]`).getBoundingClientRect(), c = (r.left + r.right) / 2;
    if (c < h.left || c > h.right) wrong.push(b.textContent); } return {n, wrong, wide: document.documentElement.scrollWidth - innerWidth}; }"""


def held_by(path):
    """The one object a saved page draws."""
    return json.loads(re.search(r'id="page-data">(.*?)</script>', path.read_text(encoding='utf-8'), re.S)[1])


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
        expect(dialog.get_by_role('status')).to_contain_text(re.compile(r'\d+ (person|people) · \d+ sessions? · \d+ days?'))
        expect(dialog.get_by_role('status')).to_contain_text('Draft, not published')
        expect(dialog.locator('#export-summary > *')).to_have_class('sr-only')  # the card shows it, so the foot repeats nothing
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
    held = held_by(path)
    assert held['places'] == [] and held['sessions'] and not [x for x in held['sessions'] if 'l' in x]
    assert not [x['name'] for x in h.get('admin', '/api/catalogues')['locations'] if json.dumps(x['name']) in json.dumps(held)]
    reader = browser.new_context(offline=True, viewport={'width': 1440, 'height': 900}, accept_downloads=True)
    faults, asked = [], []
    try:
        view = reader.new_page()
        view.on('pageerror', lambda e: faults.append(str(e))); view.on('console', lambda m: faults.append(m.text) if m.type in ('error', 'warning') else None)
        # Nothing but the file itself: no address, and no other file beside it on the disk.
        view.on('request', lambda r: asked.append(r.url) if r.url != path.as_uri() and not r.url.startswith(('data:', 'blob:')) else None)
        view.goto(path.as_uri())
        expect(view.locator('.bar .draft')).to_have_text('QA planner · Draft, not published')  # the draft's own name goes with Status
        expect(view.locator('.g.grid .s').first).to_be_visible()
        # A line says what is chosen, and its page marks it.
        settings(view)
        expect(line(view, 'Sort').locator('.val')).to_have_text('Time')
        line(view, 'Show').click()
        expect(view.get_by_role('group', name='Names', exact=True).locator('[aria-pressed=true]')).to_have_text('Full')
        view.get_by_role('button', name='Back', exact=True).click()
        view.get_by_role('button', name='Collapse all', exact=True).click(); view.keyboard.press('Escape')
        expect(view.locator('.g.grid .s')).to_have_count(0)
        view.locator('.band button').first.click()
        expect(view.locator('.g.grid .s').first).to_be_visible()
        for name in ('Grid', 'People', 'Coverage'):
            view.get_by_role('navigation', name='Views').get_by_role('button', name=name, exact=True).click()
            for width in (1440, 1000):
                view.set_viewport_size({'width': width, 'height': 900})
                at = view.evaluate(UNDER)
                assert at['n'] and not at['wrong'] and at['wide'] <= 0, (name, width, at)
        view.set_viewport_size({'width': 1440, 'height': 900})
        view.get_by_role('navigation', name='Views').get_by_role('button', name='People', exact=True).click()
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
        view.get_by_role('navigation', name='Views').get_by_role('button', name='Grid', exact=True).click()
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
        expect(dialog.get_by_text('Marks who is absent on a duty, never why', exact=True)).to_have_count(1 if struck else 0)
        parts = dialog.get_by_role('region', name='In the page', exact=True).get_by_role('checkbox')
        expect(parts.first).to_be_visible()
        assert set(parts.evaluate_all('ns => ns.map(n => n.name)')) == {s.PRINT_PAGE_PARTS[k] for k in offered}
        # Leave the network-backed choice until last, then save the page it draws.
        for key in sorted(offered.intersection(s.PRINT_PAGE_ASKED), key=lambda k: (k == 'rotations', k)):
            box = dialog.get_by_role('checkbox', name=s.PRINT_PAGE_PARTS[key], exact=True)
            expect(box).not_to_be_checked()
            if key == 'rotations':
                action = dialog.get_by_role('button', name='Save HTML', exact=True)
                expect(action).to_be_enabled()
                with holding(page) as held:
                    timeline = re.compile(r'/api/timeline\?')
                    held.hold(timeline)
                    pause_clock(page)  # The delayed progress message cannot disable Save for us.
                    box.check()
                    wait_held(page, held[timeline])
                    expect(action).to_be_disabled()
                    page.clock.resume()
            else:
                box.check()
            expect(box).to_be_checked()
        web = save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8')
        expect(dialog).to_have_count(0)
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


# ---- The page alone: a file made from made-up sessions by the app's own writer, opened from disk ----
ASSETS = Path(__file__).resolve().parents[1] / 'apps/web/public/assets'
STYLE = '\n'.join((ASSETS / name).read_text(encoding='utf-8') for name in ('raised_marks.css', 'load_bar.css', 'schedule_page.css'))  # as page_file.ts joins them
WRITE = """const page = pageData({...input.src, name: pageNames(input.src.schedule)}, input.parts || PAGE_PARTS, true);
    return pageFile(page, 'Schedule', {css: input.css, tokens: '', font: '', program: input.program}, 'organisation department').then(file => ({file, store: file.match(/"store":"([^"]+)"/)[1]}));"""


def made(client_modules, tmp_path, data, parts=None, **more):
    there = {q['person_id'] for x in data['sessions'] for q in x['participants']}
    src = {'schedule': data, 'title': 'Own title', 'department': 'Own department', 'period': 'Own period', 'draft': True, 'status': 'Own status', 'by': 'Own author', 'filters': ['Location: Clinic A'],
           'left': {'names': ['Clinic A'], 'on': True, 'sessions': [x['id'] for x in data['sessions']], 'people': sorted(there) + ['away-1', 'away-2']}, 'made': '7 Dec 2026, 03:00', 'revision': 14, **more}
    out = run(client_modules, WRITE, {'src': src, 'parts': parts, 'css': STYLE, 'program': (bundle_directory(WEB) / 'schedule_page.js').read_text(encoding='utf-8')},
              pageData='page_data', pageNames='page_data', PAGE_PARTS='page_data', pageFile='page_file')
    path = tmp_path / 'page.html'
    path.write_text(out['file'], encoding='utf-8')
    return path.as_uri(), out['store']


def read_page(browser, url, script='', **options):
    context = browser.new_context(offline=True, viewport={'width': 1440, 'height': 900}, accept_downloads=True, **options)
    page = context.new_page()
    page.faults = []
    page.on('pageerror', lambda e: page.faults.append(str(e)))
    if script:
        page.add_init_script(script)
    page.goto(url)
    return context, page


def view_as(page, view, span='Week'):
    page.get_by_role('navigation', name='Views').get_by_role('button', name=view, exact=True).click()
    dates = page.get_by_label('Dates', exact=True)
    if dates.input_value().split()[0] != span.lower() and dates.locator('optgroup').count() > 1:
        chosen(page, Period=span)


# The page of the one window each choice is on; a list of its own is a page further.
AT = {'Period': 'Layout', 'Layout': 'Layout', 'Columns': 'Layout', 'Size': 'Layout', 'Long text': 'Layout', 'Two in a day': 'Layout', 'Names': 'Show', 'Start times': 'Show', 'Names in a session': 'Show',
      'Group by': 'Group', 'Then by': 'Group', 'Order': 'Group', 'Colour by': 'Colour', 'Count': 'Figures/Last column', 'Show as': 'Figures/Last column', 'Number': 'Figures/Last column'}


def settings(page, *path):
    """The settings window, opened at a page of it by the lines that lead there."""
    page.get_by_role('button', name='View settings', exact=True).click()
    for name in path:
        line(page, name).click()


def line(page, name):
    return page.get_by_role('dialog').locator('.mi').filter(has=page.locator('span:first-of-type', has_text=re.compile(f'^{re.escape(name)}$')))


def choose_in(page, name, value):
    """One choice of the page shown: side by side, or on a page of its own."""
    ways = page.get_by_role('dialog').get_by_role('group', name=name, exact=True)
    if ways.count():
        ways.get_by_role('button', name=value, exact=True).click()
    else:
        line(page, name).click()
        line(page, value).click()


def chosen(page, **choices):
    """Choices of the settings window, by their names."""
    settings(page)
    for name, value in choices.items():
        name = name.replace('_', ' ')
        steps = AT[name].split('/')
        for step in steps:
            line(page, step).click()
        choose_in(page, name, value)
        for _ in steps:
            page.get_by_role('button', name='Back', exact=True).click()
    page.keyboard.press('Escape')


def sorted_by(page, *names):
    """The sort, from nothing; none is an order by hand."""
    page.get_by_role('button', name='Sort', exact=True).click()
    window = page.get_by_role('dialog')
    line(page, 'My order').click()
    for name in names:
        line(page, 'Add sort').click()
        line(page, name.removesuffix(' up')).click()
        if name.endswith(' up'):
            window.get_by_role('button', name=re.compile('descending$')).last.click()
    page.keyboard.press('Escape')


def narrowed(page, prop, *values):
    """A property narrowed to these values alone."""
    page.get_by_role('button', name='Filter', exact=True).click()
    line(page, prop).click()
    window = page.get_by_role('dialog')
    clear = window.get_by_role('button', name='Clear', exact=True)
    if clear.count():
        clear.click()
    for value in values:
        window.get_by_role('checkbox', name=re.compile('^' + re.escape(value))).check()
    page.keyboard.press('Escape')


def test_every_printed_page_says_it_is_a_draft_and_names_its_days(browser, client_modules, tmp_path):
    """A draft of many duties and people on several sheets of paper: each sheet can stand alone, and no row is lost."""
    period, who = days('2026-12-01', 14), people(80)
    data = schedule([session(n * 14 + d, day, [f'p{(n * 14 + d) % 60 + 18:03}'], start=f'{6 + n % 12:02}:00', type_name=f'Duty number {n:02}', kind=n, service=n % 5) for n in range(48) for d, day in enumerate(period)], who, period)
    context, page = read_page(browser, made(client_modules, tmp_path, data)[0])
    try:
        for view, span in (('Grid', 'Week'), ('Grid', 'Month'), ('People', 'Week'), ('Coverage', 'Week')):
            view_as(page, view, span)
            held = page.locator('main').inner_html()
            with pypdfium2.PdfDocument(page.pdf(prefer_css_page_size=True, print_background=True)) as document:
                # The text of a PDF has its spaces where the reader puts them, so everything is compared without any.
                sheets = [re.sub(r'\s', '', document[i].get_textpage().get_text_range()) for i in range(len(document))]
            assert len(sheets) > 1 or view == 'Coverage', (view, span)
            # The last sheet may hold little but the foot, with the key; it is of the same draft all the same.
            for n, text in enumerate(sheets):
                assert text.count('Draft,notpublished') == 1 and 'Owntitle' in text and text.count('Filtered:Location:ClinicA·60of62people') == 1, (view, span, n, text[:300])
                if span == 'Week':
                    assert all(day in text for day in ('Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')), (view, n, text[:300])
            if view == 'Grid':
                assert not [n for n in range(48) if sum(text.count(f'Dutynumber{n:02}') for text in sheets) != (1 if span == 'Week' else 3)], span  # 1 to 14 December is in three weeks
            expect(page.locator('.sheet')).to_have_count(0)
            expect(page.locator('main + footer.foot')).to_have_count(1)
            assert page.locator('main').inner_html() == held
    finally:
        context.close()
    assert page.faults == []


def test_closed_sessions_left_out_are_told_on_the_page_on_paper_and_in_its_csvs_name(browser, client_modules, tmp_path):
    """With Status off they would read as sessions that are on, so they are not in the file: its reader is told how many."""
    period = days('2026-12-07', 7)
    data = schedule([session(n * 7 + d, day, [f'p{18 + n:03}'], start=f'{6 + n % 12:02}:00', type_name=f'Duty number {n:02}', kind=n, closed=n == 47 and d < 2) for n in range(48) for d, day in enumerate(period)], people(80), period)
    said = 'Filtered: 2 closed sessions left out'
    for parts, line in ((['title', 'people', 'duty', 'time'], said), (['title', 'people', 'duty', 'time', 'status'], '')):
        context, page = read_page(browser, made(client_modules, tmp_path, data, parts, filters=[], left=None)[0])
        try:
            expect(page.locator('p.left')).to_have_text([line] if line else [])
            assert line == '' or 'closed' not in page.locator('main').inner_text().lower()
            with pypdfium2.PdfDocument(page.pdf(prefer_css_page_size=True, print_background=True)) as document:
                sheets = [re.sub(r'\s', '', document[i].get_textpage().get_text_range()) for i in range(len(document))]
            assert len(sheets) > 1 and [text.count('leftout') for text in sheets] == [bool(line)] * len(sheets), sheets[0][:300]
            page.get_by_role('button', name='View settings', exact=True).click()
            with page.expect_download() as got:
                page.get_by_role('button', name='Save what is shown (CSV)', exact=True).click()
            assert got.value.suggested_filename.endswith(' filtered.csv') == bool(line), got.value.suggested_filename
            rows = list(csv.DictReader(io.StringIO(open(got.value.path(), encoding='utf-8-sig', newline='').read())))
            assert len(rows) == 7 * 48 - (2 if line else 0) and 'left out' not in json.dumps(rows)
        finally:
            context.close()
        assert page.faults == []


def test_someone_absent_on_a_duty_never_reads_as_working(browser, client_modules, tmp_path):
    """Staff, a month's square, the person's window, its hours and the CSV say what the week's Grid says. A closed session is
    closed in the CSV, people kept back are said to be there, and what comes next is in the order of the days."""
    period = days('2026-12-07', 14)
    data = schedule([session(0, period[8], ['p018']), session(1, period[1], [{'person_id': 'p018', 'absent': True}, {'person_id': 'p019', 'supervisor_person_id': 'p018'}], kind=1, type_name='Missed duty'), session(2, period[3], ['p018', {'person_id': 'p019', 'participation': 'trainee', 'team_problem': {'words': 'Needs supervisor', 'open': True}}], kind=2, type_name='Kept duty'),
                     session(3, period[2], ['p018'], closed=True, kind=3, type_name='Shut duty'), session(4, period[0], [], kind=4, type_name='Hidden duty')], people(20), period, people_partial=True)
    context, page = read_page(browser, made(client_modules, tmp_path, data)[0])
    try:
        view_as(page, 'Grid')
        expect(page.locator('.s .gone bdi')).to_have_text('Person 018 Sample')
        expect(page.locator('.s', has_text='People not shown')).to_have_count(1)
        # Nobody works with someone who is absent.
        page.locator('.s[data-tip^="Missed duty"]').click()
        expect(page.get_by_role('dialog')).to_contain_text('with Person 018 Sample (absent)')
        page.keyboard.press('Escape')
        view_as(page, 'Grid', 'Month')
        chosen(page, Columns='Fit screen')
        square = page.get_by_role('button', name=re.compile('^Missed duty, 8 December: Person 018 Sample .absent., Person 019 Sample$'))
        expect(square).to_have_text('1')
        expect(page.get_by_role('button', name='Hidden duty, 7 December: People not shown', exact=True)).to_have_text('+')
        assert 'No one' not in page.locator('main').inner_html()
        view_as(page, 'People')
        gone = page.locator('.k.gone')
        expect(gone).to_have_count(1); expect(gone).to_have_attribute('data-tip', re.compile('Missed duty.*Absent on this duty'))
        person = page.locator('.g.staff > .r', has_text='Person 018')
        # Eight hours on each of two duties: the one they are away from is not worked.
        # The column is of the days shown, one duty in this week; the window is of the whole file.
        load = person.locator('xpath=following-sibling::*[contains(@class,"load")][1]')
        expect(load).to_have_text('8')
        view_as(page, 'People', 'Month')
        expect(load).to_have_text('16')
        person.click()
        window = page.get_by_role('dialog')
        expect(window.locator('.ld-of')).to_contain_text('2 duties')
        expect(window.locator('.ld-top > b')).to_have_text('16')
        assert window.locator('.up span > b').all_inner_texts() == ['Missed duty', 'Kept duty', 'Duty 0']
        expect(window.locator('.up.gone')).to_contain_text('Absent on this duty')
        page.keyboard.press('Escape')
        view_as(page, 'Grid', 'Month')
        page.get_by_role('button', name='View settings', exact=True).click()
        with page.expect_download() as got:
            page.get_by_role('button', name='Save what is shown (CSV)').click()
        rows = list(csv.DictReader(io.StringIO(Path(got.value.path()).read_text(encoding='utf-8-sig'))))
        assert [(r['Date'], r['Duty'], r['Status'], r['People']) for r in rows] == [
            (period[0], 'Hidden duty', 'Draft', 'People not shown'), (period[1], 'Missed duty', 'Draft', 'Person 018 Sample (Absent on this duty); Person 019 Sample'),
            (period[2], 'Shut duty', 'Closed', ''), (period[3], 'Kept duty', 'Draft', 'Person 018 Sample; Person 019 Sample (Trainee, Needs supervisor)'), (period[8], 'Duty 0', 'Draft', 'Person 018 Sample')]
    finally:
        context.close()
    assert page.faults == []


def csv_of(page, name):
    """The CSV a button gives: its file name and its rows."""
    with page.expect_download() as got:
        page.get_by_role('button', name=name, exact=True).click()
    return got.value.suggested_filename, list(csv.DictReader(io.StringIO(Path(got.value.path()).read_text(encoding='utf-8-sig'))))


def test_whoever_is_there_for_a_part_has_their_own_times_wherever_a_time_is_said(browser, client_modules, tmp_path):
    """Grid, Staff, a session's and a person's window, a month's square, the totals, the calendar and a phone. The data is that of
    tests/test_client_page_data.py, which compares it with the app's own sheet."""
    from .test_client_page_data import partly_there
    url = made(client_modules, tmp_path, partly_there(), filters=[], left=None)[0]
    context, page = read_page(browser, url)
    window, row = page.get_by_role('dialog'), lambda who: page.locator('.g.staff > .r', has_text=who)
    tips = lambda who: row(who).evaluate("n => {const out = []; for (let x = n.nextElementSibling; x && !x.matches('.r,.band'); x = x.nextElementSibling) for (const k of x.querySelectorAll('.k')) out.push([k.dataset.tip.split(' · ').at(-1), k.matches('.night')]); return out;}")
    hours = lambda who: row(who).locator('xpath=following-sibling::*[contains(@class,"load")][1]').inner_text().strip()
    try:
        view_as(page, 'Grid')
        first = page.locator('.s', has_text='Person 021').first
        assert [' '.join(x.split()) for x in first.locator(':scope > span').all_inner_texts()] == ['Person 018 Sample 08:00–12:00', 'Person 019 Sample 08:00–10:00, 14:00–16:00', 'Person 021 Sample']
        first.click()
        assert [x.split(' · ')[0] for x in window.locator('.up small').all_inner_texts()][:2] == ['08:00–12:00', '08:00–10:00, 14:00–16:00']
        page.keyboard.press('Escape')
        view_as(page, 'People')
        # Who leaves a night before midnight does not work the night.
        assert tips('Person 018') == [['08:00–12:00', False], ['08:00–08:00 +1 day', True], ['20:00–23:00', False]]
        assert tips('Person 019') == [['08:00–10:00, 14:00–16:00', False], ['08:00–08:00 +2 days', True]]
        assert tips('Person 020') == [['02:00–08:00', True], ['23:00–04:00', True]]
        assert [hours(f'Person 0{n}') for n in (18, 19, 20, 21)] == ['31', '52', '12', '33']
        row('Person 019').click()
        expect(window.locator('.ld-top > b')).to_have_text('52')
        assert window.locator('.ld-key > b').all_inner_texts() == ['48 h', '4 h']
        assert [x.split(' · ')[0] for x in window.locator('.up small').all_inner_texts()] == ['08:00–10:00, 14:00–16:00', '08:00–08:00 +2 days']
        name, rows = csv_of(page, 'Calendar (CSV)')
        # A row for each stretch, so a calendar has the gap free, with the date each ends on.
        assert name == 'Person 019 Sample (draft, not published).csv'
        assert [(r['Date'], r['Start'], r['End date'], r['End']) for r in rows] == [('2026-10-20', '08:00', '2026-10-20', '10:00'), ('2026-10-20', '14:00', '2026-10-20', '16:00'), ('2026-10-22', '08:00', '2026-10-24', '08:00')]
        page.keyboard.press('Escape')
        row('Person 020').click()
        assert [(r['Date'], r['Start'], r['End date'], r['End']) for r in csv_of(page, 'Calendar (CSV)')[1]] == [('2026-10-24', '02:00', '2026-10-24', '08:00'), ('2026-10-24', '23:00', '2026-10-25', '04:00')]
        page.keyboard.press('Escape')
    finally:
        context.close()
    assert page.faults == []
    context, page = read_page(browser, url, 'Date.now = () => Date.parse("2026-10-24T09:00:00Z"); {const D = Date; window.Date = class extends D {constructor(...a) {super(...(a.length ? a : [D.now()]));}};}')
    try:  # Today is the 24th, 10:00: the duty of 48 hours, over since 08:00, is still one of today; the one of the 20th is not.
        view_as(page, 'People')
        page.locator('.g.staff > .r', has_text='Person 019').click()
        assert page.get_by_role('dialog').locator('.up span > b').all_inner_texts() == ['Duty 2']
    finally:
        context.close()
    assert page.faults == []


def test_a_csv_with_fewer_rows_than_the_days_shown_is_named_filtered(browser, client_modules, tmp_path):
    """A search or a filter inside the page, as the app's own files say it; whole, the name says nothing."""
    from .test_client_page_data import partly_there
    context, page = read_page(browser, made(client_modules, tmp_path, partly_there(), filters=[], left=None)[0])

    def save():
        page.get_by_role('button', name='View settings', exact=True).click()
        saved = csv_of(page, 'Save what is shown (CSV)')
        page.keyboard.press('Escape')
        return saved

    try:
        name, rows = save()
        assert (name, len(rows)) == ('schedule (draft, not published).csv', 5)
        assert rows[0]['People'] == 'Person 018 Sample (08:00–12:00); Person 019 Sample (08:00–10:00, 14:00–16:00); Person 021 Sample' and [r['End date'] for r in rows[1:3]] == ['2026-10-22', '2026-10-24']
        narrowed(page, 'Time of day', 'Night')
        name, rows = save()
        assert name == 'schedule (draft, not published) filtered.csv' and len(rows) < 5
        narrowed(page, 'Time of day')
        page.locator('input[type=search]').fill('Person 020')
        expect(page.locator('.chip')).to_have_count(1)
        name, rows = save()
        assert (name, len(rows)) == ('schedule (draft, not published) filtered.csv', 2)
    finally:
        context.close()
    assert page.faults == []


def test_a_missing_team_lead_never_reads_as_a_full_day(browser, client_modules, tmp_path):
    """Everyone needed is there but nobody leads: the week, the month, Coverage, the session's window and the CSV all say it.
    Published cover that is not of today is said at the head."""
    period = days('2026-12-07', 14)
    data = schedule([session(0, period[0], ['p018'], cover='met', role_known='lead', type_name='Led duty'), session(1, period[1], ['p019'], cover='met', kind=1, type_name='Full duty')], people(20), period)
    context, page = read_page(browser, made(client_modules, tmp_path, data)[0])
    try:
        view_as(page, 'Grid')
        expect(page.locator('.s', has_text='Person 018').locator('.open')).to_have_text('Needs a team lead')
        expect(page.locator('.h[data-day="0"] .lack')).to_have_text('!')
        expect(page.locator('.h[data-day="0"]')).to_have_attribute('aria-label', 'Monday 7 December, 1 needs a team lead')
        expect(page.locator('.h[data-day="1"] .lack')).to_have_count(0)
        expect(page.locator('.key')).to_contain_text('!Needs a team lead')
        page.locator('.s', has_text='Person 018').click()
        expect(page.get_by_role('dialog').locator('.facts')).to_contain_text('Also neededA team lead')
        page.keyboard.press('Escape')
        view_as(page, 'Grid', 'Month')
        chosen(page, Columns='Fit screen')
        expect(page.locator('.k.lacks')).to_have_attribute('data-tip', re.compile('^Led duty .*Needs a team lead$'))
        for span, said in (('Week', '1/1 !'), ('Month', '!')):
            view_as(page, 'Coverage', span)
            expect(page.locator('.cover .q.short')).to_have_text([said])
            expect(page.locator('.cover .q.short')).to_have_attribute('data-tip', '1 of 1 places filled · 1 needs a team lead')
        narrowed(page, 'Status', 'Needs a team lead')
        page.get_by_role('button', name='View settings', exact=True).click()
        with page.expect_download() as got:
            page.get_by_role('button', name='Save what is shown (CSV)').click()
        rows = list(csv.DictReader(io.StringIO(Path(got.value.path()).read_text(encoding='utf-8-sig'))))
        assert [(r['Duty'], r['Also needed']) for r in rows] == [('Led duty', 'Needs a team lead')]
        assert page.faults == []
    finally:
        context.close()
    context, page = read_page(browser, made(client_modules, tmp_path, {**data, 'checked': False}, draft=False, status='Published', check='Showing the check from publication')[0])
    try:
        expect(page.locator('.who')).to_contain_text('Published · Showing the check from publication')
        expect(page.get_by_role('navigation', name='Views').get_by_role('button', name='Coverage')).to_have_count(0)
    finally:
        context.close()


def test_today_is_the_departments_day(browser, client_modules, tmp_path):
    """Half past one in the morning in Riyadh, read in Los Angeles where it is still the day before."""
    period = days('2026-12-07', 14)
    data = schedule([session(i, d, ['p018'], zone='Asia/Riyadh') for i, d in enumerate(period)], people(19), period, zone='Asia/Riyadh')
    url, _ = made(client_modules, tmp_path, data)
    context = browser.new_context(offline=True, timezone_id='America/Los_Angeles')
    try:
        page = context.new_page()
        page.clock.set_fixed_time('2026-12-16T22:30:00Z')
        page.goto(url)
        expect(page.locator('.h.now')).to_have_attribute('aria-label', 'Thursday 17 December')
    finally:
        context.close()


def test_what_a_browser_kept_never_leaves_the_page_empty(browser, client_modules, tmp_path):
    """Entries that are damaged, of another shape or of another file: the page opens, and good choices are still taken."""
    period = days('2026-12-07', 14)
    url, store = made(client_modules, tmp_path, schedule([session(i, d, ['p018'], service=i % 2) for i, d in enumerate(period)], people(19), period))
    broken = ['not json', '5', '"text"', '[]', '[null, 3, {"name": "Mine", "state": 5}, {"name": 7}]', '{"on": {"service": 5}, "group": [], "max": "x", "quick": {}}', '{"on": 3, "view": null, "names": {}}', '{"on": {"service": ["Service 1", 4, "Gone"]}, "view": "staff", "span": "decade"}']
    for kept in broken:
        script = f"for (const k of ['view', 'saved']) localStorage.setItem({json.dumps('schedule-page:' + store + ':')} + k, {json.dumps(kept)}); localStorage.setItem('schedule-page:theme', {json.dumps(kept)});"
        context, page = read_page(browser, url, script)
        try:
            expect(page.locator('.g .r').first).to_be_visible()
            view_as(page, 'Grid', 'Month')
            chosen(page, Columns='Fit screen')
            expect(page.locator('.k')).to_have_count(7 if 'Service 1' in kept else 14)
            assert page.faults == [], kept
        finally:
            context.close()


def test_what_a_search_leaves_out_stays_out_in_every_view(browser, client_modules, tmp_path):
    """Rows are kept between two searches. Ten people share each duty's line, so a line kept from before would bring back
    sessions the name is not on: in each view, by week and month, and back again, only that person's are drawn."""
    period = days('2026-12-01', 31)
    # Every day two duties; the person is on the early one of each fifth day.
    data = schedule([session(d * 2 + k, day, [f'p{18 + (d * 3 + k * 7) % 25:03}', 'p050' if not k and d % 5 == 0 else f'p{60 + d % 10:03}'], start=f'{8 + 5 * k:02}:00', hours=4, kind=k, type_name=('Early', 'Late')[k])
                     for d, day in enumerate(period) for k in range(2)], people(80), period)
    context, page = read_page(browser, made(client_modules, tmp_path, data)[0])
    on = {'Week': 2, 'Month': 7}  # 1 and 6 December; every fifth day of the month
    # Of each block: what it says, with what it tells on hover; of Coverage: the places needed in all.
    drawn = "() => [...document.querySelectorAll('main .s,main .k')].map(n => n.textContent + ' ' + n.dataset.tip)"
    needed = "() => [...document.querySelectorAll('main .q')].reduce((a, n) => a + Number(n.dataset.tip.match(/of (\\d+) places/)[1]), 0)"
    try:
        view_as(page, 'Grid', 'Month')
        while not page.get_by_role('button', name='Earlier', exact=True).is_disabled():
            page.get_by_role('button', name='Earlier', exact=True).click()
        whole = {}
        for span in ('Week', 'Month'):
            view_as(page, 'Coverage', span)
            whole[span] = page.evaluate(needed)
            view_as(page, 'Grid', span)
        assert len(page.evaluate(drawn)) == 62
        page.locator('.find input').fill('person 050')
        expect(page.locator('.chip')).to_be_visible()
        for view, span in (('Grid', 'Month'), ('Grid', 'Week'), ('People', 'Week'), ('Coverage', 'Week'), ('Grid', 'Week'), ('People', 'Month'), ('Grid', 'Month'), ('Coverage', 'Month')):
            view_as(page, view, span)
            if view == 'Coverage':
                assert page.evaluate(needed) == 2 * on[span] < whole[span], (span, whole)  # each session needs two
                continue
            found = page.evaluate(drawn)
            assert len(found) == on[span] and all('Early' in x for x in found), (view, span, found)
            if view == 'People':
                expect(page.locator('main button.r')).to_have_count(1)
            else:
                assert all('050' in x for x in found), (view, span, found)
        page.locator('.find input').fill('')
        expect(page.locator('.chip')).to_have_count(0)
        view_as(page, 'Grid', 'Month')
        assert len(page.evaluate(drawn)) == 62
    finally:
        context.close()
    assert page.faults == []


def test_a_search_draws_only_what_it_changes(browser, client_modules, tmp_path):
    """150 people over a month: a key makes a small part of the elements, and shows what drawing it all again would show."""
    period = days('2026-12-01', 31)
    data = schedule([session(n, period[n % 31], [f'p{(n * 3 + i) % 132 + 18:03}' for i in range(3)], kind=n % 9, service=n % 12, type_name=f'Duty number {n % 9}') for n in range(900)], people(150), period)
    count = "let made = 0; const was = Document.prototype.createElement; Document.prototype.createElement = function (...a) { made++; return was.apply(this, a); }; window.made = () => { const n = made; made = 0; return n; };"
    context, page = read_page(browser, made(client_modules, tmp_path, data)[0], count)
    try:
        for view, text in (('People', 'person 04'), ('Grid', 'number 4')):
            view_as(page, view, 'Month')
            page.evaluate('made()')
            chosen(page, Colour_by='Duty')
            settings(page, 'Colour', 'Colour by')
            page.evaluate('made()')
            line(page, 'Service').click()
            whole = page.evaluate('made()')
            page.keyboard.press('Escape'); page.evaluate('made()')
            page.locator('.find input').fill(text)
            expect(page.locator('.chip')).to_be_visible()
            key = page.evaluate('made()')
            assert key * 5 < whole, (view, key, whole)
            found = page.locator('main').inner_html()
            for name in ('Duty', 'Service'):
                chosen(page, Colour_by=name)
            assert page.locator('main').inner_html() == found and 'erson' in found, view
            page.locator('.find input').fill('')
            expect(page.locator('.chip')).to_have_count(0)
    finally:
        context.close()
    assert page.faults == []


def crowded():
    """A department at its fullest: 14 services, 26 duty types with long names, 160 people, a whole month."""
    period = days('2026-12-01', 31)
    return schedule([session(n, period[n % 31], [f'p{(n * 7 + i * 31) % 160 + 18:03}' for i in range(n % 3 + 1)], start=f'{6 + n % 12:02}:00', hours=4, kind=n % 26, service=n % 14,
                             type_name=f'Duty type with a long name {n % 26:02}', cover='met' if n % 5 else 'short') for n in range(980)], people(178), period)


@pytest.mark.parametrize('size', [(1440, 900), (1180, 760), (390, 844)], ids=['desktop', 'laptop', 'phone'])
def test_a_full_department_leaves_the_screen_to_the_schedule(browser, client_modules, tmp_path, size):
    """One bar and nothing below: neither the key nor the choices take room from the schedule, however much there is to explain."""
    context, page = read_page(browser, made(client_modules, tmp_path, crowded(), filters=[], left=None)[0])
    page.set_viewport_size({'width': size[0], 'height': size[1]})
    try:
        phone = size[0] < 700
        for view in ('Grid', 'People', 'Coverage'):
            for span in ('Week', 'Month'):
                view_as(page, view, span)
                box = page.locator('main').bounding_box()
                assert box['height'] >= size[1] * (.75 if phone else .92), (view, span, box)
                assert page.evaluate('document.documentElement.scrollWidth') <= size[0], (view, span)
        # The key opens when asked and names every duty its codes stand for; the schedule behind it still answers.
        chosen(page, **({'Layout': 'Columns'} if phone else {}))
        view_as(page, 'People', 'Month')
        chosen(page, Columns='Fit screen')
        key = page.get_by_role('complementary', name='Key')
        expect(key).to_be_hidden()
        page.get_by_role('button', name='Key', exact=True).click()
        expect(key).to_contain_text('Duty type with a long name 25')
        page.keyboard.press('Escape')
        expect(key).to_be_hidden()
    finally:
        context.close()
    assert page.faults == []


def test_a_month_has_the_names_of_a_week_and_scrolls_or_fits_as_chosen(browser, client_modules, tmp_path):
    context, page = read_page(browser, made(client_modules, tmp_path, crowded(), filters=[], left=None)[0])
    try:
        # More than two weeks open as a month.
        expect(page.get_by_label('Dates', exact=True)).to_have_value('month 0')
        first = page.locator('.g.grid .s').first
        expect(first).to_contain_text('Sample')
        wide = "() => [document.querySelector('main').scrollWidth, document.querySelector('main').clientWidth]"
        whole, room = page.evaluate(wide)
        assert whole > room * 2
        # The duty stays in sight while the days move.
        page.locator('main').evaluate('n => { n.scrollLeft = 2000; }')
        assert page.locator('.g.grid .r').first.bounding_box()['x'] == 0
        chosen(page, Columns='Balanced')
        middle = page.evaluate(wide)[0]
        assert room < middle < whole
        chosen(page, Columns='Fit screen')
        assert page.evaluate(wide)[0] <= room
        assert page.locator('.h[data-day]').count() == 31
        # No label runs into the first day.
        assert page.evaluate("() => [...document.querySelectorAll('.g .r')].every(n => n.scrollWidth <= n.clientWidth + 1 || getComputedStyle(n).overflowX === 'hidden')")
    finally:
        context.close()
    assert page.faults == []


def test_the_sum_is_of_the_days_and_sessions_shown(browser, client_modules, tmp_path):
    period = days('2026-12-07', 14)
    data = schedule([session(0, period[0], ['p018'], cover='met', service=0), session(1, period[1], ['p019'], cover='short', kind=1, service=1), session(2, period[8], ['p018'], cover='met', service=2)], people(20), period)
    context, page = read_page(browser, made(client_modules, tmp_path, data, filters=[], left=None)[0])
    said = page.locator('.sum')
    try:
        view_as(page, 'Grid', 'Week')
        expect(said).to_have_text('Services2All sessions1/2')
        view_as(page, 'Grid', 'Month')
        expect(said).to_have_text('Services3All sessions2/3')
        page.locator('.find input').fill('Person 019')
        expect(said).to_have_text('Services1All sessions0/1')
        page.locator('.find input').fill('')
        # Two kinds of duty told apart by a name, or by ticking them; and only the figures asked for.
        chosen_kind = page.get_by_label('Name of the first kind', exact=True)
        settings(page, 'Figures')
        chosen_kind.fill('Duty 0')
        chosen_kind.press('Tab')
        page.keyboard.press('Escape')
        expect(said).to_contain_text('Duty 02/2')
        expect(said).to_contain_text('Shifts0/1')
        settings(page, 'Figures')
        for name in ('Services', 'Duty 0', 'Shifts', 'All sessions'):
            page.get_by_role('switch', name=name, exact=True).click()
        page.keyboard.press('Escape')
        expect(said).to_be_hidden()
        settings(page)
        page.get_by_role('button', name='Reset view', exact=True).click()
        page.keyboard.press('Escape')
        expect(said).to_be_visible()
    finally:
        context.close()
    assert page.faults == []


# What spills out of its box, is cut without a sign, or stands in another size than its like.
SPILLS = """() => {const out = [], main = document.querySelector('main'), seen = n => n.getClientRects().length > 0;
  for (const n of document.querySelectorAll('.bar *,main *')) {
    if (!seen(n) || n.closest('svg') || n.matches('option,optgroup,select,.g,.c')) continue;
    const s = getComputedStyle(n);
    if (n.clientWidth && s.overflowX === 'visible' && s.display !== 'inline' && n.scrollWidth > n.clientWidth + 1) out.push('spills ' + n.className + ' ' + n.textContent.slice(0, 40));
    if (n.matches('.k,.s')) {const c = n.closest('.c').getBoundingClientRect(), r = n.getBoundingClientRect(); if (r.left < c.left - 1 || r.right > c.right + 1 || r.top < c.top - 1 || r.bottom > c.bottom + 1) out.push('outside its day ' + n.textContent);}}
  const sizes = new Set([...document.querySelectorAll('.staff .k')].map(n => {const r = n.getBoundingClientRect(), c = n.closest('.c').getBoundingClientRect(); return Math.round(r.height) + ' ' + Math.round(r.left - c.left);}));
  if (sizes.size > 1) out.push('pills of ' + [...sizes].join(', '));
  const last = main.querySelector('.h.c9'), edge = last ? last.getBoundingClientRect().left : main.getBoundingClientRect().left + main.clientWidth;
  for (const h of main.querySelectorAll('.h[data-day]')) {const r = h.getBoundingClientRect(); if (r.left < edge - 2 && r.right > edge + 2) out.push('a day cut at the edge');}
  if (document.documentElement.scrollWidth > innerWidth) out.push('the page is wider than the screen');
  return [...new Set(out)].slice(0, 8);}"""


def halved():
    """People with a morning and an afternoon on one day, an all-day duty, leave with and without a duty on it, and rotations."""
    period = days('2026-12-01', 31)
    data = schedule([x for d, day in enumerate(period) for x in (
        session(d * 4, day, ['p018', 'p019'], start='08:00', hours=4, type_name='Early clinic', service=0),
        session(d * 4 + 1, day, ['p018'] if d % 3 else ['p020'], start='13:00', hours=4, kind=1, type_name='Late clinic', service=1),
        session(d * 4 + 2, day, ['p021'], start='08:00', hours=9, kind=2, type_name='Outreach visit to community clinics', service=2),
        session(d * 4 + 3, day, ['p020'] if d % 3 else ['p019'], start='20:00', hours=11, kind=3, type_name='Night shift', service=2))], people(40), period)
    return data, period


def halved_page(browser, client_modules, tmp_path):
    """The file as the app's own writer makes it, with leave, rotations and the department's order of ranks."""
    data, period = halved()
    out = run(client_modules, WRITE.replace('...input.src,', '...input.src, away: new Map(input.away.map(([id, d]) => [id, new Set(d)])),'), {
        'src': {'schedule': data, 'title': 'Own title', 'department': 'Own department', 'period': 'Own period', 'draft': True, 'status': 'Own status', 'by': 'Own author', 'filters': [], 'left': None,
                'made': '7 Dec 2026, 03:00', 'revision': 14, 'ranks': ['Rank 1', 'Rank 7', 'Rank 0'],
                'rotations': [{'person_id': 'p018', 'first': period[4], 'last': period[13], 'name': 'Cardiology rotation', 'hue': 'coral'}, {'person_id': 'p018', 'first': period[14], 'last': '2027-01-20', 'name': 'Research block', 'hue': 'green'}]},
        'away': [['p020', period[1:6]], ['p021', period[24:27]]], 'parts': None, 'css': STYLE, 'program': (bundle_directory(WEB) / 'schedule_page.js').read_text(encoding='utf-8')},
        pageData='page_data', pageNames='page_data', PAGE_PARTS='page_data', pageFile='page_file')
    path = tmp_path / 'halved.html'
    path.write_text(out['file'], encoding='utf-8')
    return read_page(browser, path.as_uri())


def row_of(page, who):
    return page.locator('.g.staff > .r', has_text=who)


def cell_of(page, who, day):
    """One day's cell of somebody: each row is a name, its days, its last column."""
    return row_of(page, who).locator(f'xpath=following-sibling::*[contains(concat(" ", @class, " "), " c ")][{day}]')


def test_a_morning_and_an_afternoon_stand_in_their_own_halves(browser, client_modules, tmp_path):
    context, page = halved_page(browser, client_modules, tmp_path)
    try:
        view_as(page, 'People', 'Month')
        both, morning = cell_of(page, 'Person 018', 2), cell_of(page, 'Person 018', 1)
        expect(both.locator('.half')).to_have_text(['Early clinic', 'Late clinic'])
        # A day with the morning alone keeps the afternoon's place, so a free one is seen.
        expect(morning.locator('.half')).to_have_text(['Early clinic', ''])
        assert morning.locator('.k').bounding_box()['height'] == both.locator('.k').first.bounding_box()['height']
        # Who never has two on a day has one row; what goes on past noon is not in a half.
        expect(cell_of(page, 'Person 021', 1).locator('.half')).to_have_count(0)
        chosen(page, Two_in_a_day='Stacked')
        expect(page.locator('.half')).to_have_count(0)
        expect(both.locator('.k')).to_have_text(['Early clinic', 'Late clinic'])
        chosen(page, Start_times='Shown')
        expect(both.locator('.k')).to_have_text(['08:00 Early clinic', '13:00 Late clinic'])
    finally:
        context.close()
    assert page.faults == []


def days_under(band):
    return band.evaluate("n => {const r = n.getBoundingClientRect(); return [...document.querySelectorAll('.h[data-day]')].filter(h => {const b = h.getBoundingClientRect(), x = (b.left + b.right) / 2; return x > r.left && x < r.right;}).map(h => Number(h.dataset.day) + 1);}")


def test_leave_and_rotations_are_bands_over_their_days(browser, client_modules, tmp_path):
    context, page = halved_page(browser, client_modules, tmp_path)
    try:
        view_as(page, 'People', 'Month')
        chosen(page, Columns='Fit screen')
        bands = page.locator('.rot')
        expect(bands).to_have_text(['Cardiology rotation', 'Research block'])
        assert days_under(bands.nth(0)) == list(range(5, 15)) and days_under(bands.nth(1)) == list(range(15, 32))
        # Away on 2 to 6 December: on duty in the night of the 3rd and 6th, whose pills are marked and not covered.
        leave = page.locator('.off')
        taken = sorted(d for n in leave.all() for d in days_under(n))
        marked = page.locator('.k.clash')
        clash = sorted({int(n.get_attribute('data-of')) + 1 for n in marked.all()})
        assert not set(taken) & set(clash) and set(taken) | set(clash) == {*range(2, 7), *range(25, 28)} and clash
        expect(marked.first).to_have_attribute('data-tip', re.compile('Away on this day'))
        # The Grid says who is away, by day and by name; the bands of a rotation are the Staff view's.
        view_as(page, 'Grid', 'Month')
        chosen(page, Columns='Wide')
        expect(page.locator('.c.out').nth(1)).to_have_text('Person 020 Sample')
        page.locator('.find input').fill('Person 018')
        expect(page.locator('.c.out')).to_have_count(0)
    finally:
        context.close()
    assert page.faults == []


def names_in(page):
    return page.locator('.g.staff > .r b').all_inner_texts()


def test_groups_and_sorts_stand_one_in_another_and_an_order_by_hand_is_kept(browser, client_modules, tmp_path):
    context, page = halved_page(browser, client_modules, tmp_path)
    try:
        view_as(page, 'People', 'Month')
        bands = page.locator('.g.staff > .band bdi')
        expect(bands).to_have_text(['Rank 1', 'Rank 0'])  # the department's order, not the alphabet's
        chosen(page, Then_by='Main service')
        assert len(bands.all_inner_texts()) > 2
        chosen(page, Group_by='None')
        sorted_by(page, 'Hours')
        assert names_in(page)[0] == 'Person 021 Sample' and len(names_in(page)) == 4
        page.locator('.h.c9 .sorter').click()
        line(page, 'Fewest first').click()
        page.keyboard.press('Escape')
        assert names_in(page)[-1] == 'Person 021 Sample'
        # By hand: with the keys, with the handle's own window, and by dragging.
        sorted_by(page)
        start = names_in(page)
        row_of(page, start[0]).focus()
        page.keyboard.press('Alt+ArrowDown')
        moved = [start[1], start[0], *start[2:]]
        assert names_in(page) == moved
        row_of(page, moved[3]).locator('.grip').click()
        page.get_by_role('button', name='Move first', exact=True).click()
        page.keyboard.press('Escape')
        top = [moved[3], *moved[:3]]
        assert names_in(page) == top
        grip, target = row_of(page, top[2]).locator('.grip').bounding_box(), row_of(page, top[0]).bounding_box()
        page.mouse.move(grip['x'] + 6, grip['y'] + 8)
        page.mouse.down()
        page.mouse.move(target['x'] + 30, target['y'] + 4, steps=5)
        page.mouse.up()
        hand = [top[2], top[0], top[1], top[3]]
        assert names_in(page) == hand
        # A view of one's own has the order with it, stands among the tabs, and names no one in the browser's store.
        page.get_by_role('button', name='All views', exact=True).click()
        expect(page.get_by_role('button', name='Favourite: Grid', exact=True)).to_have_attribute('aria-pressed', 'true')
        page.get_by_role('button', name='Favourite: Coverage', exact=True).click()
        page.get_by_label('Name this view', exact=True).fill('Ward order')
        page.get_by_role('button', name='Save view', exact=True).click()
        page.keyboard.press('Escape')
        tabs = page.get_by_role('navigation', name='Views')
        expect(tabs.get_by_role('button')).to_have_text(['Grid', 'People', 'Ward order'])
        tabs.get_by_role('button', name='Grid', exact=True).click()
        page.reload()
        tabs.get_by_role('button', name='Ward order', exact=True).click()
        assert names_in(page) == hand
        assert 'Person' not in page.evaluate('JSON.stringify({...localStorage})')
    finally:
        context.close()
    assert page.faults == []


def last_of(page, who):
    return ' '.join(row_of(page, who).locator('xpath=following-sibling::*[contains(@class,"load")][1]').inner_text().split())


def test_the_last_column_counts_what_is_asked(browser, client_modules, tmp_path):
    context, page = halved_page(browser, client_modules, tmp_path)
    try:
        view_as(page, 'People', 'Month')
        assert last_of(page, 'Person 018') == str(31 * 4 + 20 * 4)
        chosen(page, Count='Clinics and shifts')
        expect(page.locator('.h.c9')).to_have_text('ClinicsShifts')
        assert (last_of(page, 'Person 018'), last_of(page, 'Person 019')) == ('51 0', '31 11')
        chosen(page, Count='Nights and days')
        assert last_of(page, 'Person 019') == '11 31'
        chosen(page, Count='None')
        expect(page.locator('.h.c9')).to_have_count(0)
    finally:
        context.close()
    assert page.faults == []


MONTH = '1–31 Dec 2026'


def bar_of(page, who):
    return row_of(page, who).locator('xpath=following-sibling::*[contains(@class,"load")][1]')


def test_the_bar_says_what_it_stands_for_and_is_drawn_as_asked(browser, client_modules, tmp_path):
    """Its card on hover and kept by a press: how much of the target, what is left or over, each duty, and what lowered it."""
    data, _ = halved()
    targets = [{'person_id': 'p018', 'have': 204, 'amount': 216, 'period': MONTH, 'full': 288, 'note': 'Reduced from 288 · 18 of 24 days'},
               {'person_id': 'p021', 'have': 279, 'amount': 270, 'period': MONTH}]
    url, _ = made(client_modules, tmp_path, data, targets=targets)
    context, page = read_page(browser, url)
    try:
        view_as(page, 'People', 'Month')
        bars, under, over = page.locator('.g.staff > .load'), bar_of(page, 'Person 018'), bar_of(page, 'Person 021')
        expect(under).to_have_text('204 / 216')
        expect(over.locator('b.over svg')).to_have_count(1)
        under.hover()
        card = page.get_by_role('tooltip')
        expect(card.locator('.ld-of')).to_have_text(f'Hours · {MONTH} · 51 duties')
        expect(card.locator('.ld-top')).to_have_text('204of 216 h12 h left')
        expect(card.locator('p')).to_have_text('Reduced from 288 · 18 of 24 days')
        # The target is of these very duties: they fill its bar. What was taken off is hatched after it.
        expect(card.locator('.ld-key > b')).to_have_text(['124 h', '80 h'])
        expect(card.locator('.mix > s:not(.past)')).to_have_count(1)
        under.get_by_role('button').click()
        window = page.get_by_role('dialog')
        expect(window.locator('.ld-top')).to_have_text('204of 216 h12 h left')
        window.get_by_role('button', name=re.compile('^Open Person')).click()
        expect(window.locator('.cal')).to_be_visible()
        expect(window.locator('.ld p')).to_have_text('Reduced from 288 · 18 of 24 days')
        page.keyboard.press('Escape')
        # The head opens all there is to choose of the column.
        page.locator('.h.c9 .sorter').click()
        choose_in(page, 'Number', 'Left')
        page.keyboard.press('Escape')
        expect(under).to_have_text('12 left')
        expect(over).to_have_text('9 over')
        chosen(page, Show_as='Bar')
        assert set(bars.all_inner_texts()) <= {'', '0'} and bars.locator('.mix').count() > 1
        chosen(page, Show_as='Number')
        expect(bars.locator('.mix')).to_have_count(0)
        page.reload()
        expect(bars.locator('.mix')).to_have_count(0)
    finally:
        context.close()
    assert page.faults == []


def test_a_target_of_other_work_never_reads_as_the_duties_shown(browser, client_modules, tmp_path):
    """A target of some duties only, or of days the file does not hold, keeps the check's own hours; the duties shown stand apart."""
    data, _ = halved()
    targets = [{'person_id': 'p018', 'have': 30, 'amount': 36, 'period': MONTH, 'some': True}, {'person_id': 'p019', 'have': 900, 'amount': 1000, 'period': '1 Nov – 31 Dec 2026'},
               # Of some duties only: the same number is still not proof that it is these.
               {'person_id': 'p021', 'have': 279, 'amount': 270, 'period': MONTH, 'some': True}]
    url, _ = made(client_modules, tmp_path, data, targets=targets)
    context, page = read_page(browser, url)
    try:
        view_as(page, 'People', 'Month')
        for who, row, top, shown in (('Person 018', '30 / 36', '30of 36 h6 h left', '204h'), ('Person 019', '900 / 1000', '900of 1000 h100 h left', '245h'), ('Person 021', '279 / 270', '279of 270 h9 h over', '279h')):
            expect(bar_of(page, who)).to_have_text(row)
            assert 'Shown here: ' in bar_of(page, who).get_by_role('button').get_attribute('aria-label')
            bar_of(page, who).hover()
            card = page.get_by_role('tooltip').locator(':scope > .ld')

            def apart(at, top=top, shown=shown):
                expect(at.locator(':scope > .ld-top')).to_have_text(top)
                expect(at.locator(':scope > .ld-key')).to_have_count(0)  # no duty is said to be in the target
                expect(at.locator(':scope > .mix > i')).to_have_count(1)
                expect(at.locator(':scope > .ld > .ld-of')).to_contain_text('Shown here · ')
                expect(at.locator(':scope > .ld > .ld-top')).to_have_text(shown)
                expect(at.locator(':scope > .ld > .ld-key')).to_have_count(1)
            apart(card)
            row_of(page, who).click()
            apart(page.get_by_role('dialog').locator('.sec > .ld'))
            page.keyboard.press('Escape')
    finally:
        context.close()
    assert page.faults == []


def test_without_hours_nobody_is_said_to_work_none(browser, client_modules, tmp_path):
    """Hours left out of the file: a target says its own, and whoever has none has their duties counted, never nought hours."""
    data, _ = halved()
    parts = ['title', 'period', 'status', 'duty', 'service', 'time', 'people', 'targets']
    url, _ = made(client_modules, tmp_path, data, parts=parts, targets=[{'person_id': 'p018', 'have': 204, 'amount': 216, 'period': MONTH}])
    context, page = read_page(browser, url)
    try:
        assert not [x for x in held_by(tmp_path / 'page.html')['sessions'] if 'h' in x]
        view_as(page, 'People', 'Month')
        chosen(page, Count='Hours')
        for who, row, cards in (('Person 018', '204 / 216', ['Hours · ' + MONTH, 'Duties']), ('Person 021', '—', ['Duties'])):
            expect(bar_of(page, who)).to_have_text(row)
            bar_of(page, who).hover()
            expect(page.get_by_role('tooltip').locator('.ld-of')).to_have_text(cards)
            expect(page.get_by_role('tooltip').locator('.ld-top > b').last).to_have_text('51' if who == 'Person 018' else '31')
            row_of(page, who).click()
            expect(page.get_by_role('dialog').locator('.ld-of')).to_have_text(cards)
            expect(page.get_by_role('dialog')).not_to_contain_text('0 h')
            page.keyboard.press('Escape')
        expect(bar_of(page, 'Person 021').locator('.mix')).to_have_count(0)
        assert 'Hours: not known, Duties: 31' in bar_of(page, 'Person 021').get_by_role('button').get_attribute('aria-label')
    finally:
        context.close()
    assert page.faults == []


@pytest.mark.parametrize('size', [(1440, 900), (1024, 700), (390, 844)], ids=['desktop', 'small', 'phone'])
def test_nothing_spills_and_every_pill_is_of_one_size(browser, client_modules, tmp_path, size):
    context, page = halved_page(browser, client_modules, tmp_path)
    page.set_viewport_size({'width': size[0], 'height': size[1]})
    try:
        if size[0] < 700:
            chosen(page, Layout='Columns')
        for view in ('Grid', 'People', 'Coverage'):
            view_as(page, view, 'Month')
            for columns in ('Wide', 'Balanced', 'Fit screen'):
                chosen(page, Columns=columns)
                assert page.evaluate(SPILLS) == [], (view, columns)
    finally:
        context.close()
    assert page.faults == []


def teams_page(browser, client_modules, tmp_path):
    """Two supervisors on one duty with trainees written in any order, somebody with no team, and a trainee who is with another supervisor the next day."""
    period = days('2026-12-07', 7)

    def under(who, head):
        return {'person_id': who, 'participation': 'trainee', 'supervisor_person_id': head}

    data = schedule([session(0, period[0], [under('p025', 'p018'), 'p018', under('p026', 'p019'), 'p019', 'p020', under('p027', 'p018')], type_name='Taught clinic', service=0),
                     session(1, period[1], ['p019', under('p025', 'p019')], kind=1, type_name='Ward day', service=1), session(2, period[2], ['p020'], kind=2, type_name='Lone duty', service=1)], people(28), period)
    return read_page(browser, made(client_modules, tmp_path, data, filters=[], left=None)[0])


def test_a_trainee_stands_beneath_their_own_supervisor_and_says_with_whom(browser, client_modules, tmp_path):
    context, page = teams_page(browser, client_modules, tmp_path)
    try:
        view_as(page, 'Grid')
        chosen(page, Names_in_a_session='All')
        block = page.locator('.s').first
        assert block.locator('.p').evaluate_all("ns => ns.map(n => [n.textContent.slice(7, 10), ['sup', 'tr', 'in'].filter(c => n.classList.contains(c)).join(' ')])") == [
            ['018', 'sup'], ['025', 'tr in'], ['027', 'tr in'], ['019', 'sup'], ['026', 'tr in'], ['020', '']]
        # Seen, not only said: a supervisor is bolder, and whoever is with them begins further in.
        weight, left = "n => Number(getComputedStyle(n).fontWeight)", lambda n: block.locator('.p').nth(n).bounding_box()['x']
        assert block.locator('.p.sup').first.evaluate(weight) > block.locator('.p.tr').first.evaluate(weight) and left(1) > left(0) == left(3) == left(5)
        view_as(page, 'People')
        trainee, head = cell_of(page, 'Person 025', 1).locator('.k'), cell_of(page, 'Person 018', 1).locator('.k')
        expect(trainee.locator('.mate')).to_have_text('Person 018 Sample')
        expect(head.locator('.mate')).to_have_text('Person 025 Sample+1')
        expect(head).to_have_attribute('aria-label', re.compile('Supervising Person 025 Sample, Person 027 Sample'))
        expect(cell_of(page, 'Person 025', 2).locator('.mate')).to_have_text('Person 019 Sample')
        # Pointed at, everybody on that session is marked.
        trainee.hover()
        expect(page.locator('.k.together')).to_have_count(6)
        # In teams: a supervisor heads their rows, and somebody with two is in both, each with its own duties alone.
        chosen(page, Group_by='Supervision team')
        assert page.locator('.g.staff > .r').evaluate_all("ns => ns.map(n => n.querySelector('b').textContent.slice(7, 10) + (n.matches('.lead') ? ' heads' : n.matches('.under') ? ' under' : ''))") == [
            '018 heads', '025 under', '027 under', '019 heads', '025 under', '026 under', '020']
        expect(page.locator('.g.staff > .band bdi')).to_have_text(['No team'])
        assert [last_of_row(page, n) for n in (1, 4)] == ['8', '8']
        # Off, nobody is said to be with anybody.
        settings(page, 'Show')
        page.get_by_role('switch', name='Supervision teams', exact=True).click()
        page.keyboard.press('Escape')
        view_as(page, 'Grid')
        expect(page.locator('.p:is(.sup, .tr, .in)')).to_have_count(0)
    finally:
        context.close()
    assert page.faults == []


def last_of_row(page, n):
    return page.locator('.g.staff > .load').nth(n).inner_text().strip()


def test_any_property_narrows_groups_and_colours_and_the_browser_keeps_no_name(browser, client_modules, tmp_path):
    context, page = teams_page(browser, client_modules, tmp_path)
    pills = page.locator('.pills')
    try:
        view_as(page, 'People')
        expect(pills).to_be_hidden()
        # What is asked of a person is asked of them, not of whoever they share a duty with.
        narrowed(page, 'Supervision team', 'Person 019')
        assert sorted(x[7:10] for x in names_in(page)) == ['019', '025', '026']
        expect(pills.locator('.chip')).to_have_text(['Supervision team: Person 019 Sample'])
        pills.get_by_role('button', name='Supervision team: Person 019 Sample').click()
        page.get_by_role('dialog').get_by_role('button', name='None of', exact=True).click()
        page.keyboard.press('Escape')
        assert '026' not in {x[7:10] for x in names_in(page)}
        pills.get_by_role('button', name='Reset', exact=True).click()
        expect(pills).to_be_hidden()
        # A colour for one value, and a rule that comes before it.
        chosen(page, Colour_by='Supervision team')
        settings(page, 'Colour', 'Person 018 Sample')
        page.get_by_role('button', name='Brown', exact=True).click()
        page.keyboard.press('Escape')
        expect(cell_of(page, 'Person 025', 1).locator('.k')).to_have_class(re.compile(r'\bbrown\b'))
        settings(page, 'Colour', 'Add rule', 'Duty')
        page.get_by_role('checkbox', name=re.compile('^Taught clinic')).check()
        page.get_by_role('button', name='Green', exact=True).click()
        page.keyboard.press('Escape')
        expect(cell_of(page, 'Person 025', 1).locator('.k')).to_have_class(re.compile(r'\bgreen\b'))
        # A hidden group is told, and comes back.
        view_as(page, 'Grid')
        settings(page, 'Group')
        page.get_by_role('switch', name='Service 1', exact=True).click()
        page.keyboard.press('Escape')
        expect(page.locator('.g.grid .s')).to_have_count(1)
        expect(pills).to_contain_text('1 group hidden')
        view_as(page, 'People')
        narrowed(page, 'Supervision team', 'Person 018')
        page.reload()
        expect(pills).to_contain_text('Supervision team: Person 018 Sample')
        assert 'Person' not in page.evaluate('JSON.stringify({...localStorage})')
    finally:
        context.close()
    assert page.faults == []


def test_overtime_is_marked_filtered_and_has_views_of_its_own(browser, client_modules, tmp_path):
    """Each mark stands in its own colour at the end of a name; what comes with the page is what this schedule has: its department
    of several services, and overtime as rows of people and as a grid."""
    period = days('2026-12-07', 7)
    late = {'person_id': 'p018', 'overtime': True}
    data = schedule([session(0, period[0], [late, {'person_id': 'p019', 'team_lead': True}], type_name='Early duty', service=0, open_places=1),
                     session(1, period[1], ['p018', 'p020'], kind=1, type_name='Ward day', service=1), session(2, period[2], ['p021'], kind=2, type_name='Lone duty', service=2)], people(28), period)
    for x, name in zip(data['sessions'], ('Walk-in Eye Clinic', 'Virtual Eye Clinic', 'Ward'), strict=False):
        x['service_name'] = name
    context, page = read_page(browser, made(client_modules, tmp_path, data, filters=[], left=None)[0])
    tabs, pills = page.get_by_role('navigation', name='Views').get_by_role('button'), page.locator('.pills')
    try:
        expect(tabs).to_have_text(['Grid', 'People', 'Coverage', 'Eye Clinic', 'OT People', 'OT Grid'])
        pill = page.locator('.g.grid .s', has_text='Person 019').locator('.p', has_text='Person 018')
        expect(pill.locator('.mk')).to_have_text('OT')
        expect(pill.locator('.mk')).to_have_class('mk amber')
        expect(page.locator('.g.grid .p', has_text='Person 019').locator('.mk')).to_have_class('mk indigo')
        # A ready view is narrowed when it opens; what narrowed it goes with it.
        view_as(page, 'OT People')
        assert [x[7:10] for x in names_in(page)] == ['018']
        expect(cell_of(page, 'Person 018', 1).locator('.k')).to_have_accessible_name(re.compile('Overtime'))
        expect(cell_of(page, 'Person 018', 2).locator('.k')).to_have_class(re.compile(r'\bdim\b'))
        view_as(page, 'OT Grid')
        expect(page.locator('.g.grid .s')).to_have_count(1)
        expect(page.locator('.h[data-day="1"] .lack')).to_have_count(0)
        view_as(page, 'Eye Clinic')
        expect(page.locator('.g.grid .s')).to_have_count(2)
        expect(pills).to_contain_text('Service: Virtual Eye Clinic, Walk-in Eye Clinic')
        view_as(page, 'People')
        expect(pills).to_be_hidden()
        assert len(names_in(page)) == 4
        # Narrowed by hand it is a filter as any other, and grouped by role each role has its own duties.
        narrowed(page, 'Role', 'Team lead')
        assert [x[7:10] for x in names_in(page)] == ['019']
        pills.get_by_role('button', name='Reset', exact=True).click()
        chosen(page, Group_by='Role')
        expect(page.locator('.band bdi')).to_have_text(['Overtime', 'Team lead', 'No role'])
        expect(page.locator('.g .k')).to_have_count(5)
        # A narrow screen keeps the name and that it is a draft; the views without room are behind the last button.
        page.set_viewport_size({'width': 760, 'height': 800})
        expect(page.locator('.who .draft')).to_be_visible()
        assert page.evaluate("[...document.querySelectorAll('.who,.who>*')].every(n => n.scrollWidth <= n.clientWidth + 1)")
    finally:
        context.close()
    assert page.faults == []
