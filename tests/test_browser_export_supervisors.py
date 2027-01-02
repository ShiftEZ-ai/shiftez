"""Recorded supervisors on paper (schedule_export.ts, planner_people.ts, team_view.ts): the People image names each paired
duty's supervisor on a line of its own, whole and never cut, at desktop and phone width, with Supervision teams as its
switch; the Service image continues a row taller than a page on the next pages at whole sessions, teams or trainees,
never shrunk and never past its paper (Week and Month, Tree and Box); a staff reader's image holds only the pairs their
own schedule shows; a group image keeps the People image's line."""
import csv
import io
from pathlib import Path
import re
import zipfile
from dataclasses import replace

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.api.main import create_app
from .test_browser import browser, live_server, sign_in, navigate, planner_tool, view_settings, close_popover, show_names, route_fetch  # noqa: F401
from .test_browser_qa_planner import settled
from .test_browser_schedule_cards import paired
from .test_browser_export_display import format_as
from .test_browser_schedule_export import open_export, whole
from .test_browser_team_box import supervision_layout

pytestmark = pytest.mark.browser
START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
# One word wider than a day column: it widens its day rather than break or end in "…".
LONG_WORD = 'Fictionalsupervisingconsultantnorthumberland'
# A duty name over two lines in the row's head at 200 %.
LONG_DUTY = 'Fictional large teaching clinic for every trainee on the programme this week'
PAGER = '4471'  # a contact part: rows show it, a supervisor's line never does
# Each paper row whose name column is narrower than the view's default (200 px, unzoomed) or whose name runs past it
# into the first day.
# The paper People grids' name columns, in layout px (computed styles: the preview scales the pages, and the paper's own
# zoom scales them again, in client rects only): each grid's --pg-head, how many rows have a name and a first day, and
# the rows whose name column is narrower than `least` or whose name runs past the first day's left edge (both edges as
# drawn, in the same space).
NAME_COLUMN = '''(p,least)=>{const grids=[...p.querySelectorAll('.export-page .people-grid:not(.tl-grid)')];
  const rows=grids.flatMap(g=>[...g.querySelectorAll(':scope>.pg-row')]).map(r=>[r.querySelector(':scope>.pg-name'),r.querySelector(':scope>.pg-cell')]).filter(([n,d])=>n&&d);
  return {heads:grids.map(g=>parseFloat(getComputedStyle(g).getPropertyValue('--pg-head'))),rows:rows.length,bad:rows.flatMap(([name,day])=>{
    const width=parseFloat(getComputedStyle(name).width),right=Math.max(...[...name.querySelectorAll('strong,small')].map(n=>n.getBoundingClientRect().right));
    return width<least-1||right>day.getBoundingClientRect().left+1||name.scrollWidth>name.clientWidth+1?[[name.textContent.trim(),Math.round(width)]]:[];})};}'''
# What is really cut in a duty: an ellipsis on an element that holds more than it shows.
REALLY_CUT = '''p=>[...p.querySelectorAll('.export-body .pg-chip, .export-body .pg-chip *')].filter(n=>{const s=getComputedStyle(n);
  return s.textOverflow==='ellipsis'&&s.overflowX!=='visible'&&n.scrollWidth>n.clientWidth+1;}).map(n=>n.className)'''


def names(h):
    return {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}


def test_people_image_names_each_supervisor_whole_and_supervision_teams_switches_it(browser, live_server, h):
    people_image_lines(browser, live_server, h, {'width': 1440, 'height': 900}, widen=3)


def test_people_image_names_each_supervisor_whole_at_phone_width(browser, live_server, h):
    """A phone saves the same A4 image: the paper copy is drawn in the phone's page, and the name column's narrow-screen
    rules never reach it."""
    people_image_lines(browser, live_server, h, {'width': 390, 'height': 844})


def people_image_lines(browser, live_server, h, viewport, widen=0):
    w = paired(h)
    trainee, supervisor = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, supervisor).display_name = LONG_WORD
        db.get(m.Person, supervisor).pager = PAGER
    context, page = sign_in(browser, live_server, 'coordinator', viewport); errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        navigate(page, f"schedule/people/2026-10-04?edit={w['id']}"); settled(page)
        show_names(page, 'full')
        panel = view_settings(page.locator('.planner-toolbar'), 'Properties')
        panel.locator('.vs-row', has_text='Person label').click()
        panel.get_by_label('Add to the name', exact=True).select_option('pager')
        expect(panel.locator('.vs-prop[data-part="pager"]')).to_have_count(1)
        close_popover(page)
        grid = page.get_by_role('grid', name='Duties by person and day')
        # The screen's name column is the view's own: narrower on a phone, so the days have room; or as wide as the view
        # is set (its Row headings grip, kept with the view).
        for _ in range(widen):
            grid.get_by_role('separator', name='Resize Row headings', exact=True).press('Shift+ArrowRight')
        screen = grid.locator('.pg-name').first.evaluate('n=>Math.round(n.getBoundingClientRect().width)')
        assert screen > 200 if widen else screen == (128 if viewport['width'] <= 720 else 200), screen
        # On screen the chip keeps the supervisor's code beside ↳; its name and card say who in full.
        with_lead = grid.get_by_role('button', name=re.compile(r'Paired teaching clinic · .*4 Oct 2026 .* · with ' + LONG_WORD))
        expect(with_lead.locator('.pr')).to_have_text(re.compile('^↳ '))
        expect(with_lead.locator('.pr')).not_to_have_text(re.compile(LONG_WORD))
        dialog, preview = open_export(page)
        mark = preview.locator('.export-page .pg-chip .pr')
        expect(mark).to_have_count(1)
        # On paper: the supervisor's name as their own row reads it, without the label's contact parts, on a line of its own
        # under the code, whole; the row keeps the whole label (issue 2174).
        row_name = preview.locator('.export-page .pg-name strong', has_text=LONG_WORD).first.inner_text().strip()
        assert row_name.startswith(LONG_WORD) and PAGER in row_name, row_name
        expect(mark).to_have_text('↳ ' + LONG_WORD)
        expect(preview.locator(f'.export-page .pg-chip[aria-label*="{PAGER}"]')).to_have_count(0)
        assert mark.evaluate('n=>getComputedStyle(n).display') == 'block'
        assert preview.evaluate(REALLY_CUT) == []
        assert mark.evaluate('n=>n.scrollWidth<=n.clientWidth+1'), 'the name is clipped'
        # The long word widens its own day: its cell is wider than a day with no supervisor named.
        widths = preview.evaluate('''p=>{const cells=[...p.querySelectorAll('.export-page .pg-cell')];
            const w=n=>n.getBoundingClientRect().width,has=cells.filter(c=>c.querySelector('.pr'));
            return [Math.max(...has.map(w)),Math.min(...cells.filter(c=>!c.querySelector('.pr')).map(w))];}''')
        assert widths[0] > widths[1] + 1, widths
        # The paper's name column is the desktop one (or the view's own width) at any screen width, and widens for a word
        # longer than it: no name runs into the first day (issue 2173).
        least = screen if widen else 200
        column = preview.evaluate(NAME_COLUMN, least)
        assert column['heads'] and all(abs(w - least) <= 1 for w in column['heads']), column   # the view's, not the phone's
        assert column['rows'] > 1 and column['bad'] == [], column
        # A trainee whose supervisor is not on the session keeps TR and no name (the key below the rows has its own TR).
        alone = preview.locator('.export-body .pg-chip.alone')
        expect(alone).to_have_count(1)
        expect(alone.locator('.pr')).to_have_count(0)
        expect(preview).to_contain_text('On the same session as their supervisor')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)
        # Supervision teams off: no ↳ on screen or on paper; the duty's name still says who.
        panel = view_settings(page.locator('.planner-toolbar'), 'Properties')
        expect(panel.get_by_label('Show Supervision teams as', exact=True)).to_have_count(0)  # People has no Tree or Box
        panel.get_by_role('button', name='Hide Supervision teams', exact=True).click()
        close_popover(page)
        expect(grid.locator('.pr')).to_have_count(0)
        expect(with_lead).to_have_count(1)
        dialog, preview = open_export(page)
        expect(preview.locator('.export-page .pg-chip')).not_to_have_count(0)
        expect(preview.locator('.export-page .pr')).to_have_count(0)
        expect(preview.locator(f'.export-page .pg-chip[aria-label*="with {LONG_WORD}"]')).to_have_count(1)
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        assert not errors
    finally:
        context.close()


def big_team(h, trainees=20):
    """One supervisor with a team taller than an A4 page at 200 % with wide margins: every trainee names them, in one
    session, at the contract's largest team (trainees_per_supervisor)."""
    # About 100 fixture commands in one window: the command rate limit has its own tests (test_rate_limits.py).
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, rate_commands_per_minute=10_000)
    h.app, h.clients = create_app(h.settings), {}
    people = [h.configure('people', {'display_name': 'Fictional Team Supervisor'})['record']['id']]
    people += [h.configure('people', {'display_name': f'Fictional Team Trainee {i:02}'})['record']['id'] for i in range(trainees)]
    for i, person in enumerate(people):
        h.command('coordinator', 'membership.create', {'person_id': person, 'starts_on': '2020-01-01',
            'category_id': h.seed['trainee_category'] if i else h.seed['category']})
        h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': h.seed['services'][0],
            'starts_on': '2020-01-01'})
    h.command('credentialer', 'grant.create', {'person_id': people[0], 'capability_id': h.seed['supervisor_capability'],
        'starts_on': '2020-01-01', 'evidence': 'Synthetic supervision qualification'})
    typ = h.configure('assignment_types', {'name': LONG_DUTY, 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': trainees}}})['record']['id']
    parts = [{'person_id': p, 'start': START, 'end': END,
              **({'participation': 'supervisor'} if i == 0 else {'participation': 'trainee', 'supervisor_person_id': people[0]})}
             for i, p in enumerate(people)]
    return h.shift(h.workspace('Fictional large team print week', '2026-10-04', '2026-10-11'), typ=typ, people=parts)['workspace']


# A page's drawn height and its paper's (the document's --ph): a page is at least as tall as its paper and grows with
# what it holds, so only the two together tell a page that runs off its paper.
PAPER = '''p=>{const q=document.createElement('div');q.style.height=getComputedStyle(p).getPropertyValue('--ph');p.after(q);
  const r=[p.getBoundingClientRect().height,q.getBoundingClientRect().height];q.remove();return r;}'''


def big_team_pages(page):
    """The export at 200 % with Wide margins (20 mm): its pages, counted once the summary says the same count."""
    dialog, preview = open_export(page)
    dialog.get_by_label('Scale', exact=True).select_option('custom')
    zoom = dialog.get_by_label('Zoom (%)', exact=True)
    zoom.fill('200'); zoom.dispatch_event('change')
    dialog.get_by_role('radiogroup', name='Margins').get_by_role('radio', name='Wide', exact=True).click()
    pages = preview.locator('.export-page')
    expect(preview.locator('.export-doc')).to_have_attribute('style', re.compile(r'--pm:\s*20mm'))
    whole(preview)
    count = pages.count()
    expect(dialog.locator('.export-summary')).to_contain_text(f'{count} pages')
    return dialog, preview, [pages.nth(k) for k in range(count)]


def the_team_continues(preview, pages):
    """Never shrunk; every trainee once, on whole lines; the supervisor's line on each page the team is on (two or more),
    never alone at a page's end, and saying it continues after the first; every page within its paper; the day in one
    column throughout. Returns the pages with the team."""
    assert {float(b.evaluate("b=>getComputedStyle(b).zoom")) for b in preview.locator('.export-body').all()} == {2.0}
    for k, p in enumerate(pages):
        drawn, paper = p.evaluate(PAPER)
        assert drawn <= paper + 1, f'page {k + 1} runs off its paper: {drawn} > {paper}'
    # The rows only: the key repeated below them on every page draws a sample team box of its own.
    trainees = [t.strip() for t in preview.locator('.export-body .team-box .tm-tr .pchip-name').all_text_contents()]
    assert sorted(trainees) == [f'Fictional Team Trainee {i:02}' for i in range(20)], trainees
    held = [p for p in pages if p.locator('.export-body .team-box').count()]
    assert len(held) >= 2, 'the team fits one page: nothing is continued'
    for k, p in enumerate(held):
        box = p.locator('.export-body .team-box')
        expect(box).to_have_count(1)
        expect(box.locator('.tm-sup')).to_contain_text('Fictional Team Supervisor')
        assert box.locator('.tm-tr').count() >= 1, f'part {k + 1} ends with the supervisor alone'
        expect(box.locator('.tm-sup .export-cont')).to_have_count(1 if k else 0)
        if k:
            expect(box.locator('.tm-sup .export-cont')).to_have_text(' (continued)')
    lefts = {round(p.evaluate('''p=>p.querySelector('.export-body .team-box').closest('.wk-cell').getBoundingClientRect().left
        -p.getBoundingClientRect().left''')) for p in held}
    assert len(lefts) == 1, lefts
    return held


def test_a_team_taller_than_a_page_continues_on_the_next_page_never_shrunk(browser, live_server, h):
    w = big_team(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}"); settled(page)
        show_names(page, 'full')
        dialog, preview, pages = big_team_pages(page)
        assert len(the_team_continues(preview, pages)) == len(pages)
        # Later pages say they continue on the row's head too, after the whole of a name longer than two lines: the
        # screen's two-line clamp never hides the mark on paper (issue 2173).
        for p in pages[1:]:
            name = p.locator('.wk-rowhead .clamp-2').first
            expect(name).to_have_text(re.compile(f'^{re.escape(LONG_DUTY)} \\(continued\\)$'))
            lines = name.evaluate('n=>[n.scrollHeight<=n.clientHeight+1,Math.round(n.getBoundingClientRect().height/parseFloat(getComputedStyle(n).lineHeight))]')
            assert lines[0] and lines[1] > 2, lines
        expect(pages[0].locator('.export-cont')).to_have_count(0)
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


@pytest.mark.parametrize('view, form', [('week', 'box'), ('month', 'tree'), ('month', 'box')])
def test_a_team_taller_than_a_page_continues_in_month_and_as_a_box(browser, live_server, h, view, form):
    """The other team form (Box), and Month, where a day's teams sit in its service's block under the day's number: the
    team continues as in Week's Tree, and each part of the day draws its number and its service's name again."""
    w = big_team(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/{view}/2026-10-04?edit={w['id']}"); settled(page)
        show_names(page, 'full')
        if form != 'tree':
            supervision_layout(page, form)
        dialog, preview, pages = big_team_pages(page)
        held = the_team_continues(preview, pages)
        for p in held:
            expect(p.locator('.export-body .team-box')).to_have_class(re.compile(rf'(^| ){form}( |$)'))
            if view == 'month':
                day = p.locator('.export-body .sp-mo-cell').filter(has=p.page.locator('.team-box'))
                expect(day.locator('.sp-mo-dayhead .sp-day-num')).to_have_text('4')
                expect(day.locator('.sp-block-head')).to_have_count(1)
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


# The paper renderer's pages for one session of a supervisor and `n` trainees on the first day, at 100 % on A4 landscape,
# grouped by service (then by location when `then` is 'location'), after `fill` trainees of another team in a service
# drawn above it: per (n, fill), the most a page runs past its paper, the pages with group headers and no row, the pages
# whose last row is a group header, the trainees drawn, the pages the team is on and the summary's count of continued rows.
SWEEP = r"""async ({mode, repeat, layout, sizes, then = 'none', fills = [0]}) => {
  const {pagesOf} = await (await window.importBundle('page_code.js')).exportCode.load();
  const {STANDARD} = await window.importBundle('print_presets.js');
  const day = '2026-10-01', start = day + 'T08:00:00Z', end = day + 'T12:00:00Z';
  const days = mode === 'week' ? ['2026-10-01', '2026-10-02', '2026-10-03', '2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07']
    : Array.from({length: 31}, (_, k) => `2026-10-${String(k + 1).padStart(2, '0')}`);
  const out = [];
  const team = (people, key, n) => {
    people[key] = {id: key, display_name: 'Fictional Team Supervisor'};
    const participants = [{id: key + 'a', person_id: key, start, end, participation: 'supervisor'}];
    for (let k = 0; k < n; k++) {
      people[key + k] = {id: key + k, display_name: `Fictional Team Trainee ${String(k).padStart(2, '0')}`};
      participants.push({id: `${key}a${k}`, person_id: key + k, start, end, participation: 'trainee', supervisor_person_id: key});
    }
    return participants;
  };
  for (const fill of fills) for (const n of sizes) {
    const people = {}, participants = team(people, 'sup', n), filler = fill ? team(people, 'fil', fill) : [];
    const data = {mode, days, week_start: 0, weekend_days: [4, 5], timezone: 'UTC', people, label: {parts: ['full']},
      group_by: 'service', then_by: then, sort_by: 'time', colour_by: 'type', staffing: false, checked: true, checks: true,
      show_pairs: true, team_layout: layout, marks: 'icons',
      properties: [{key: 'label', on: true}, {key: 'time', on: true}, {key: 'supervisor', on: true, form: layout}],
      sessions: [{id: 's1', day, start, end, time: '08:00–12:00', hours: '4 h', type_id: 'dt1', type_name: 'Fictional clinic',
        type_code: 'FC', service_ids: ['sv1'], service_name: 'Fictional service', location_id: 'l1', location_name: 'Room 1',
        colour: 'teal', colour_key: {key: 'c:t:dt1', label: 'Fictional clinic', colour: 'teal'}, participants},
        ...(fill ? [{id: 's0', day, start, end, time: '08:00–12:00', hours: '4 h', type_id: 'dt1', type_name: 'Fictional clinic',
          type_code: 'FC', service_ids: ['sv0'], service_name: 'A fictional service', location_id: 'l0', location_name: 'Room 0',
          colour: 'teal', colour_key: {key: 'c:t:dt1', label: 'Fictional clinic', colour: 'teal'}, participants: filler}] : [])]};
    const r = pagesOf([{title: 'Week', period: 'October 2026', department: 'Department', status: 'Published', draft: false,
      by: 'Coordinator', filters: [], view: document.createElement('div'), data}],
      {...STANDARD, scale: 'custom', scale_percent: 100, repeat_headers: repeat});
    document.body.append(r.doc);
    const pages = [...r.doc.querySelectorAll(':scope>.export-page')];
    const q = document.createElement('div'); q.style.height = getComputedStyle(pages[0]).getPropertyValue('--ph');
    r.doc.append(q); const paper = q.getBoundingClientRect().height; q.remove();
    const rowsOf = p => [...p.querySelectorAll('.export-body .wk-row:not(.wk-head)')];
    out.push({n, fill, pages: pages.length, tall: r.tall, ends: pages.filter(p => rowsOf(p).at(-1)?.matches('.wk-group')).length,
      over: Math.max(...pages.map(p => p.getBoundingClientRect().height - paper)),
      lone: pages.filter(p => p.querySelector('.export-body .wk-group') && !p.querySelector('.export-body .sp-row')).length,
      trainees: r.doc.querySelectorAll('.export-body .tm-tr').length,
      held: pages.filter(p => p.querySelector('.export-body .team-box')).length});
    r.doc.remove();
  }
  return out;
}"""


@pytest.mark.parametrize('mode', ['week', 'month'])
def test_a_team_near_a_page_tall_stays_on_its_paper_with_or_without_repeated_headers(browser, live_server, mode):
    """Issue 2173 review: a team from well under to well over a page, as the first row (under the title and, in Week,
    its service's group header) with headers repeated or not, in Tree and Box: no page runs past its paper or ends on a
    group header alone, every trainee is drawn once, and the summary counts the row only when it continues. In Week, also
    under a service and a location header (Then by), after another service's team: the two headers open a page together
    with the team's first part, wherever the team falls."""
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, route='schedule/week')
    try:
        page.wait_for_function('() => typeof window.importBundle === "function"')
        for repeat in (True, False):
            for layout in ('tree', 'box'):
                got = page.evaluate(SWEEP, {'mode': mode, 'repeat': repeat, 'layout': layout, 'sizes': list(range(6, 46))})
                case = f'{mode}, repeat {repeat}, {layout}'
                assert [r['n'] for r in got if r['over'] > 1] == [], (case, [r for r in got if r['over'] > 1])
                assert [r['n'] for r in got if r['lone']] == [], (case, [r for r in got if r['lone']])
                assert all(r['trainees'] == r['n'] for r in got), (case, got)
                assert [r['n'] for r in got if r['tall'] != (r['held'] > 1)] == [], (case, got)
                assert {r['held'] > 1 for r in got} == {True, False}, (case, 'the sizes never cross a page', got)
                assert [r['n'] for r in got if r['ends']] == [], (case, [r for r in got if r['ends']])
                if mode != 'week':
                    continue
                # Nested headers: the team's size swept under a fixed team above, then the team above swept over a team
                # taller than a page.
                for sizes, fills in ((list(range(6, 46, 3)), [12]), ([40], list(range(2, 40)))):
                    got = page.evaluate(SWEEP, {'mode': mode, 'repeat': repeat, 'layout': layout, 'sizes': sizes,
                                                'then': 'location', 'fills': fills})
                    case = f'{mode}, repeat {repeat}, {layout}, then by location, sizes {sizes[0]}.., fills {fills[0]}..'
                    bad = [r for r in got if r['over'] > 1 or r['lone'] or r['ends'] or r['trainees'] != r['n'] + r['fill']]
                    assert bad == [], (case, bad)
    finally:
        context.close()


# A copied grid (as a view that is not redrawn for paper gives one) with exact heights, at 200 %: a header row, then a row
# whose one day holds a team of `n` trainees `size` px tall each, in a cell with 12 px of padding above and below, under
# a supervisor and a row head whose names end near their box's edge, so " (continued)" adds a line; a child with no
# height in the day and in the team; optionally, after the grid, a text with no box of its own (display: contents)
# that fits under no row; else a short row after it. Per size: the most a page runs past its paper, how many pages draw
# each empty child, the trainees drawn, the pages, and whether the short row left the team's last page with room for it.
GRID = r"""async ({sizes, n, notes}) => {
  const {pagesOf} = await (await window.importBundle('page_code.js')).exportCode.load();
  const {STANDARD} = await window.importBundle('print_presets.js');
  const make = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; };
  const out = [];
  for (const size of sizes) {
    const view = make('div'), grid = make('div', 'wk-grid'); grid.style.setProperty('--days', '1');
    const head = make('div', 'wk-row wk-head'); head.append(make('div', 'wk-corner', 'Duty'), make('div', 'wk-day', 'Thu 1'));
    const row = make('div', 'wk-row'), rowhead = make('div', 'wk-rowhead'), label = make('span', 'clamp-2', 'Fictional clinic');
    rowhead.style.width = '9ch'; rowhead.append(label);
    const cell = make('div', 'wk-cell'); cell.style.padding = '12px 4px';
    const team = make('div', 'team-box tree'); team.dataset.shift = 's1';
    const sup = make('div', 'tm-row tm-sup'), chip = make('span', 'pchip'); chip.style.display = 'inline-block'; chip.style.width = '16ch';
    chip.append(make('span', 'pchip-name', 'Fictional Lead')); sup.append(chip);
    const kids = make('div', 'tm-kids');
    for (let k = 0; k < n; k++) { const t = make('div', 'tm-row tm-tr', `Trainee ${k}`); t.style.height = size + 'px'; t.style.overflow = 'hidden'; kids.append(t); }
    team.append(sup, kids, make('span', 'x-empty-team'));
    cell.append(team, make('span', 'x-empty-day'));
    row.append(rowhead, cell); grid.append(head, row); view.append(grid);
    if (!notes) { const next = make('div', 'wk-row'), day = make('div', 'wk-cell'), note = make('div', 'x-short', 'Fictional note');
      day.append(note); next.append(make('div', 'wk-rowhead', 'Fictional short duty'), day); grid.append(next); }
    if (notes) { const after = make('div', '', Array.from({length: 24}, (_, k) => `Fictional note line ${k + 1}`).join('\n'));
      after.style.display = 'contents'; after.style.whiteSpace = 'pre-line'; view.append(after); }
    const r = pagesOf([{title: 'Week', period: 'October 2026', department: 'Department', status: 'Published', draft: false,
      by: 'Coordinator', filters: [], view}], {...STANDARD, scale: 'custom', scale_percent: notes ? 100 : 200});
    document.body.append(r.doc);
    const pages = [...r.doc.querySelectorAll(':scope>.export-page')];
    const q = document.createElement('div'); q.style.height = getComputedStyle(pages[0]).getPropertyValue('--ph');
    r.doc.append(q); const paper = q.getBoundingClientRect().height; q.remove();
    const on = sel => pages.filter(p => p.querySelector('.export-body ' + sel)).length;
    // The short row on a page after the team's last, though that page had room for it (12 px: the page plan's slack).
    const stranded = ps => { const last = ps.filter(p => p.querySelector('.export-body .tm-tr')).at(-1), at = ps.find(p => p.querySelector('.export-body .x-short'));
      if (!at || at === last) return false;
      const day = at.querySelector('.export-body .x-short').closest('.wk-cell');
      const cellOf = Math.max(day.getBoundingClientRect().height, day.previousElementSibling.getBoundingClientRect().height);
      const free = last.querySelector('.export-foot').getBoundingClientRect().top - last.querySelector('.export-body').getBoundingClientRect().bottom;
      return free > cellOf + 12; };
    out.push({size, pages: pages.length, over: Math.max(...pages.map(p => p.getBoundingClientRect().height - paper)),
      emptyTeam: on('.x-empty-team'), emptyDay: on('.x-empty-day'), trainees: r.doc.querySelectorAll('.export-body .tm-tr').length,
      notes: pages.filter(p => p.textContent.includes('Fictional note line 24')).length, stranded: stranded(pages)});
    r.doc.remove();
  }
  return out;
}"""


def test_a_copied_grid_keeps_every_part_on_its_paper_and_each_child_once(browser, live_server):
    """Issue 2173 review, on a grid copied as drawn (exact heights, 200 %): a cut team's parts stay on their paper with the
    day's padding as drawn at the zoom and the " (continued)" lines they add; a child with no height, in the day or in the
    team, is drawn with one part only; a short row after the team shares its last page when it fits there; and text after
    the rows with no box of its own (display: contents) that fits under no row gets a page of its own rather than run off
    the last."""
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, route='schedule/week')
    try:
        page.wait_for_function('() => typeof window.importBundle === "function"')
        got = page.evaluate(GRID, {'sizes': list(range(14, 41, 2)), 'n': 24, 'notes': False})
        assert [r['size'] for r in got if r['over'] > 1] == [], [r for r in got if r['over'] > 1]
        assert all(r['pages'] > 1 and r['trainees'] == 24 for r in got), got
        assert all(r['emptyTeam'] == 1 and r['emptyDay'] == 1 for r in got), got
        assert [r['size'] for r in got if r['stranded']] == [], got
        notes = page.evaluate(GRID, {'sizes': [14], 'n': 24, 'notes': True})
        assert notes[0]['over'] <= 1 and notes[0]['notes'] == 1, notes
    finally:
        context.close()


def test_a_staff_readers_image_holds_only_their_own_pairs(browser, live_server, h):
    """No API change: the image draws what the reader's schedule read returns, so a staff trainee's image names their
    supervisor and never a fellow trainee on the same team. This guards the server's read boundary, not the drawing: it
    passed before the image drew supervisors too."""
    mine, supervisor, fellow = h.seed['people'][:3]
    typ = h.configure('assignment_types', {'name': 'Paired image scope', 'starts_on': '2020-01-01', 'definition': {'supervision': {
        'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
        'trainees_per_supervisor': 2}}})['record']
    h.publish(h.shift(h.workspace(), START, END, typ=typ['id'], people=[
        {'person_id': mine, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': fellow, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': supervisor, 'start': START, 'end': END, 'participation': 'supervisor'}])['workspace'])
    who = names(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/week/2026-10-04')
        dialog, preview = open_export(page)
        expect(preview).to_contain_text(who[supervisor])
        expect(preview).not_to_contain_text(who[fellow])
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


TRAINEE, SUPERVISOR = 'Fictional Trainee (test)', 'Fictional Supervisor (test)'
# Every page saved as an image, as drawn for it (pagePng's offscreen copy): per page, its duties' day, name and line.
SAVED = '''()=>{window.saved=[];new MutationObserver(ms=>{for(const m of ms)for(const n of m.addedNodes)
  if(n instanceof HTMLElement&&n.isConnected&&n.matches('.export-offscreen.export-png')&&n.querySelector('.export-doc'))
    window.saved.push([...n.querySelectorAll('.export-doc>.export-page')].map(p=>[...p.querySelectorAll('.export-body .people-grid .pg-chip')]
      .map(c=>[c.closest('.pg-cell')?.dataset.day||'',c.getAttribute('aria-label')||'',c.querySelector('.pr')?.textContent||''])));})
  .observe(document.body,{childList:true});}'''


def paired_weeks(h):
    """Published: a trainee and their named supervisor on one duty on 4 Oct and again on 11 Oct, and a People view
    whose filter is the two of them."""
    trainee, supervisor = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, trainee).display_name = TRAINEE
        db.get(m.Person, supervisor).display_name = SUPERVISOR
    typ = h.configure('assignment_types', {'name': 'Paired group clinic', 'starts_on': '2020-01-01', 'definition': {'supervision': {
        'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
        'trainees_per_supervisor': 1}}})['record']['id']
    w = h.workspace('Paired group weeks', '2026-10-04', '2026-10-18')
    for day in ('04', '11'):
        s, e = f'2026-10-{day}T08:00:00+03:00', f'2026-10-{day}T12:00:00+03:00'
        w = h.shift(w, s, e, typ=typ, people=[
            {'person_id': trainee, 'start': s, 'end': e, 'participation': 'trainee', 'supervisor_person_id': supervisor},
            {'person_id': supervisor, 'start': s, 'end': e, 'participation': 'supervisor'}])['workspace']
    h.publish(w)
    h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': 'Supervised pair', 'definition': {
        'planner': {'mode': 'person', 'range': 'week', 'week_start': 0, 'filters': {'person_ids': [trainee, supervisor]}}}})


def each_group(page):
    """Print or export of the People view as images of Each group › Supervised pair, 4–17 Oct, a page per week."""
    dialog, preview = open_export(page)
    dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
    dialog.get_by_label('Range', exact=True).select_option('dates')
    group = dialog.get_by_role('group', name='Dates', exact=True)
    for field, day in (('First day', '2026-10-04'), ('Last day', '2026-10-17')):
        group.get_by_label(field, exact=True).fill(day)
        group.get_by_label(field, exact=True).press('Tab')
    dialog.get_by_label('Page break', exact=True).select_option('week')
    dialog.get_by_role('radiogroup', name='Images for').get_by_role('radio', name='Each group', exact=True).click()
    dialog.get_by_role('button', name=re.compile('^Add group')).click()
    page.locator('.picker').get_by_role('option', name=re.compile('^Supervised pair')).check()
    page.keyboard.press('Escape')
    expect(dialog.get_by_label('Group and page', exact=True)).to_contain_text('Supervised pair · page 1 of 2')
    return dialog, preview


def duty(preview, who):
    return preview.locator('.export-body .people-grid .person-group').filter(
        has=preview.page.locator('.pg-name', has_text=who)).locator('.pg-chip')


def test_group_images_keep_the_supervisor_line_of_the_people_image(browser, live_server, h):
    """Issue 2456: a trainee's duty on a group image keeps the People image's supervisor line (↳ and the print name), on
    every page with its own duty, in the preview and in the saved images; the key names it; Supervision teams off, no line."""
    paired_weeks(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}); errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        navigate(page, 'schedule/people/2026-10-04?edit=none'); settled(page)
        show_names(page, 'full')
        dialog, preview = each_group(page)
        for n, day in ((1, '2026-10-04'), (2, '2026-10-11')):
            dialog.get_by_label('Group and page', exact=True).select_option(label=f'Supervised pair · page {n} of 2')
            lined = duty(preview, TRAINEE)
            expect(lined).to_have_count(1)
            expect(lined.locator('xpath=..')).to_have_attribute('data-day', day)
            expect(lined.locator('.pr')).to_have_text('↳ ' + SUPERVISOR)
            expect(lined).to_have_attribute('aria-label', re.compile(f'^{re.escape(TRAINEE)} · (.+ · )?with {re.escape(SUPERVISOR)}( · |$)'))
            expect(lined).not_to_have_attribute('aria-label', re.compile('↳'))
            # The supervisor's own duty draws no line.
            expect(duty(preview, SUPERVISOR)).to_have_count(1)
            expect(duty(preview, SUPERVISOR).locator('.pr')).to_have_count(0)
            expect(preview.locator('.export-page')).to_contain_text('On the same session as their supervisor')
        page.evaluate(SAVED)
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save images', exact=True).click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            images = [n for n in bundle.namelist() if n.endswith('.png')]
        saved = page.evaluate('window.saved')
        assert len(images) == len(saved) == 2, (images, saved)
        for drawn, day in zip(saved, ('2026-10-04', '2026-10-11')):  # each image is drawn from its own page alone
            assert len(drawn) == 1, drawn
            assert sorted((d, line) for d, _, line in drawn[0]) == [(day, ''), (day, '↳ ' + SUPERVISOR)], drawn
            label = next(a for _, a, line in drawn[0] if line)
            assert label.startswith(TRAINEE + ' · ') and f'with {SUPERVISOR}' in label and '↳' not in label, label
        expect(dialog).to_have_count(0)
        # Supervision teams off: the People image draws no line, so neither does the group image, nor its key.
        panel = view_settings(page.locator('.planner-toolbar'), 'Properties')
        panel.get_by_role('button', name='Hide Supervision teams', exact=True).click()
        close_popover(page)
        dialog, preview = each_group(page)
        expect(duty(preview, TRAINEE)).to_have_count(1)
        expect(preview.locator('.export-page .pr')).to_have_count(0)
        expect(duty(preview, TRAINEE)).not_to_have_attribute('aria-label', re.compile(' with '))
        expect(preview.locator('.export-page')).not_to_contain_text('On the same session as their supervisor')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        assert not errors
    finally:
        context.close()


def test_a_group_image_draws_no_line_when_the_reply_carries_no_pairing(browser, live_server, h):
    """The group image never works a pairing out: a sessions reply without the trainee's recorded supervisor (as a role
    that is not given it would read) draws no line, though both are on the same duty."""
    paired_weeks(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})

    def unpaired(route):
        response = route_fetch(route)
        body = response.json()
        for shift in body['shifts']:
            for p in shift['participants']:
                p.pop('supervisor_person_id', None)
        route.fulfill(response=response, json=body)
    try:
        page.route('**/api/schedule/sessions?**', unpaired)
        navigate(page, 'schedule/people/2026-10-04?edit=none'); settled(page)
        show_names(page, 'full')
        # The reply is the one drawn: on screen the trainee is without their supervisor.
        expect(page.get_by_role('grid', name='Duties by person and day').get_by_role(
            'button', name=re.compile(f'^{re.escape(TRAINEE)} · .* · without their supervisor')).first).to_be_visible()
        dialog, preview = each_group(page)
        expect(duty(preview, TRAINEE)).to_have_count(1)
        expect(preview.locator('.export-page .pr')).to_have_count(0)
        expect(duty(preview, TRAINEE)).not_to_have_attribute('aria-label', re.compile(' with '))
        expect(preview.locator('.export-page')).not_to_contain_text('On the same session as their supervisor')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_paper_and_data_say_which_trainee_has_no_supervisor(browser, live_server, h):
    """The screen marks a team's problem with an icon and a tip; Week and Month on paper and the List's CSV say it in words,
    a missing supervisor in the dashed box of an open place, whole and inside its day."""
    from .test_browser_team_box import T5, fixture, open_view
    w, _ = fixture(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, route=f"schedule/week/2026-10-04?edit={w['id']}")
    try:
        for view in ('Week', 'Month'):
            open_view(page, w, view, open_first=False)
            dialog, preview = open_export(page)
            said = preview.locator('.export-body .sp-need')
            expect(said).to_have_count(4)
            assert sorted(said.all_text_contents()) == ['3 · limit 2', 'Needs supervisor', 'Supervisor not on this session', 'Unpaired'], view
            expect(preview.locator('.export-body .team-box', has_text='Needs supervisor')).to_contain_text(T5)
            assert said.evaluate_all("""ns => ns.filter(n => n.scrollWidth > n.clientWidth + 1 || n.getBoundingClientRect().right > n.closest('.wk-cell').getBoundingClientRect().right + 1
                || n.classList.contains('gap') && getComputedStyle(n).borderTopStyle !== 'dashed').map(n => n.textContent)""") == [], view
            page.keyboard.press('Escape')
            expect(dialog).to_have_count(0)
        open_view(page, w, 'List', open_first=False)
        dialog, _ = open_export(page)
        format_as(dialog, 'Data (CSV)')
        with page.expect_download() as got:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        people = [r['People'] for r in csv.DictReader(io.StringIO(Path(got.value.path()).read_text(encoding='utf-8-sig'), newline=''))]
        assert [p for p in people if 'Needs supervisor' in p] == [p for p in people if T5 in p] != [], people
    finally:
        context.close()


def test_a_published_sheet_counts_who_fills_no_place_and_marks_nobody(browser, live_server, h):
    """One of two people on a published duty loses the clinic's eligibility after it is issued. The Schedule marks them; paper,
    which may hang on a wall, says so beside the count alone, and so do its data. Once both have lost it, the number would
    point at them, and the open place says enough."""
    from .test_browser_published_changes import published
    day, _ = published(h)
    pair = h.seed['people'][:2]

    def lose(person):
        with transaction(h.app.state.engine) as db:
            row = db.query(m.Eligibility).filter_by(department_id=h.seed['department_id'], person_id=person, service_id=h.seed['services'][0]).one()
            target, revision = row.id, row.revision
        h.command('credentialer', 'eligibility.end', {'ends_on': day.isoformat(), 'reason': 'Authorisation ends before the duty'}, target, revision)
    lose(pair[0])
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, route=f'schedule/week/{day.isoformat()}?edit=none')
    try:
        settled(page)
        expect(page.locator('#schedule-view .pchip .iss-mark').first).to_be_visible()
        dialog, preview = open_export(page)
        body = preview.locator('.export-body')
        for layout in ('As on screen', 'Services by day', 'People by day'):
            dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio', name=layout, exact=True).click()
            expect(body.get_by_text('1 not counted', exact=True).first).to_be_visible()
            expect(body.locator('abbr', has_text='NC')).to_have_count(0)
            expect(preview.locator('.export-key').first).to_contain_text('On duty without filling a place')
        dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio', name='List', exact=True).click()
        format_as(dialog, 'Data (CSV)')
        with page.expect_download() as got:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        people = [r['People'] for r in csv.DictReader(io.StringIO(Path(got.value.path()).read_text(encoding='utf-8-sig'), newline=''))]
        assert [p for p in people if p.endswith('; 1 not counted')] == [p for p in people if 'not counted' in p] != [], people
        lose(pair[1])
        page.reload(); settled(page)
        expect(page.locator('#schedule-view .pchip .iss-mark')).to_have_count(2)
        dialog, preview = open_export(page)
        for layout in ('Services by day', 'People by day', 'As on screen'):
            dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio', name=layout, exact=True).click()
            expect(preview.locator('.export-page').first).to_contain_text(re.compile('open'))
            expect(preview).not_to_contain_text('not counted')
    finally:
        context.close()


def test_published_paper_waits_for_todays_cover_and_says_when_it_has_none(browser, live_server, h):
    """The Schedule draws published days first and today's cover when it lands. Paper is kept, so it waits for that read; when
    the read fails, every sheet says it shows the check from publication, as the screen does, and counts no places filled.
    With Status off that is still said, and the switch for closed sessions, which then draws nothing, is gone."""
    from .test_browser_published_changes import published
    day, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        held, answer = [], {'how': 'hold'}
        def cover(route):
            if answer['how'] == 'hold':
                held.append(route)
            elif answer['how'] == 'fail':
                route.fulfill(status=500, json={'error': {'code': 'INTERNAL_ERROR', 'message': 'Not now'}})
            else:
                route.continue_()
        page.route(re.compile(r'/api/publications/[^/]+/coverage$'), cover)
        navigate(page, f'schedule/week/{day.isoformat()}?edit=none')
        settled(page)
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        planner_tool(page, 'Export…')
        preview = dialog.get_by_role('img', name='Preview of the pages', exact=True)
        expect(preview.get_by_text('Drawing…', exact=True)).to_be_visible()
        assert held and preview.locator('.export-page').count() == 0
        answer['how'] = 'pass'
        for route in held:
            route.continue_()
        layouts = dialog.get_by_role('radiogroup', name='Layout', exact=True)
        layouts.get_by_role('radio', name='Services by day', exact=True).click()
        expect(preview.locator('.xl-cover').first).to_be_visible()
        expect(preview).not_to_contain_text('check from publication')
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        answer['how'] = 'fail'
        page.reload()
        expect(page.locator('#schedule-view[data-live-unavailable]')).to_be_visible()
        dialog, preview = open_export(page)
        layouts = dialog.get_by_role('radiogroup', name='Layout', exact=True)
        for layout in ('As on screen', 'Services by day', 'Coverage bars'):
            layouts.get_by_role('radio', name=layout, exact=True).click()
            expect(preview.locator('.export-page').first).to_contain_text('Showing the check from publication')
            expect(preview.locator('.xl-cover')).to_have_count(0)
            assert not re.search(r'\d+/\d+|places filled', preview.locator('.export-page').first.inner_text()), layout
        dialog.locator('.export-custom summary').click()
        expect(dialog.get_by_role('checkbox', name='Closed sessions', exact=True)).to_be_visible()
        dialog.get_by_role('checkbox', name='Status', exact=True).uncheck()
        expect(dialog.get_by_role('checkbox', name='Closed sessions', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('checkbox', name='Status', exact=True)).to_be_focused()
        expect(preview.locator('.export-page').first).to_contain_text('Showing the check from publication')
    finally:
        context.close()
