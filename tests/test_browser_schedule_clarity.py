"""The Schedule at a glance, with very short and very long names: Coverage's gaps stand out in words while covered cells
stay quiet, People shows a person per line, the Day names each duty and marks now, and the List keeps its people in view."""
import re

import pytest
from playwright.sync_api import expect

from .legend_guard import assert_legend_matches
from .test_browser import browser, live_server, reads_settled, sign_in  # noqa: F401
from .test_browser_person_hover import reads_whole
from .test_browser_schedule import at, checked, show

pytestmark = pytest.mark.browser
VIEW = '#schedule-view'
LONG_DUTY = 'Paediatric multidisciplinary assessment and family review'
LONG_PERSON = 'Maria del Carmen Fernández-Echeverría y Montenegro'


def rota(h):
    """From Sat 3 Oct (the test clock's today, 09:00 local): a short and a long duty of two places each, both filled on
    Saturday; on Sunday, the week after it, the short one is filled and the long one has an open place."""
    service, people = h.seed['services'][0], []
    for name in ('Li Wu', LONG_PERSON):
        pid = h.configure('people', {'display_name': name})['record']['id']
        h.command('coordinator', 'membership.create', {'person_id': pid, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
        h.command('credentialer', 'eligibility.create', {'person_id': pid, 'service_id': service, 'starts_on': '2026-01-01', 'ends_on': None})
        people.append(pid)
    duty = {name: h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 2}]}})['record']['id'] for name in ('AM', LONG_DUTY)}
    w = h.workspace('Clarity rota', '2026-10-03', '2026-10-10')
    w = h.shift(w, *at(3, '08', '10'), people=people, typ=duty[LONG_DUTY])['workspace']
    others = h.seed['people'][:2]
    w = h.shift(w, *at(3, '14', '18'), people=others, typ=duty['AM'])['workspace']
    w = h.shift(w, *at(4, '08', '10'), people=people[:1], typ=duty[LONG_DUTY])['workspace']
    w = h.shift(w, *at(4, '14', '18'), people=others, typ=duty['AM'])['workspace']
    return checked(h, w), people


def no_sideways_page(page):
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (1100, 'dark')])
def test_coverage_leads_with_its_gaps_in_words_and_keeps_covered_cells_quiet(browser, live_server, h, width, scheme):
    draft, _ = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900})
    page.emulate_media(color_scheme=scheme)
    try:
        show(page, f"schedule/coverage/2026-10-04?edit={draft['id']}")
        table = page.locator(f'{VIEW} .coverage-table')
        gap = table.get_by_role('button', name=re.compile(rf'^{LONG_DUTY}, 4 Oct 2026: 1 open 1.2, 1 of 2 places filled · Mandatory headcount gap'))
        expect(gap.locator('strong')).to_have_text('1 open')
        covered = table.get_by_role('button', name=re.compile(r'^AM, 4 Oct 2026: 2.2, 2 of 2 places filled · Covered'))
        expect(covered).to_have_text('')  # a tick alone; the count and the words are its name
        expect(covered.locator('[data-icon=check]')).to_be_visible()
        # The gap is filled and the covered cell is not: emphasis as well as words.
        fill = 'n => getComputedStyle(n).backgroundColor'
        assert covered.evaluate(fill) == 'rgba(0, 0, 0, 0)' != gap.evaluate(fill)
        # The day and the duty say it in words too.
        expect(table.get_by_role('columnheader', name='Open', exact=True)).to_be_visible()
        expect(table.locator('tr.cov-sum td.cov-total .short').first).to_have_text('1')
        # Nothing is cut: the words fit their cell, and the long duty is whole (on two lines when the page is narrow).
        assert gap.evaluate('n => n.scrollWidth <= n.clientWidth && n.scrollHeight <= n.clientHeight')
        name = table.locator('.cov-name .clamp-2', has_text=LONG_DUTY)
        assert name.evaluate('n => n.scrollWidth <= n.clientWidth && n.scrollHeight <= n.clientHeight + 1')
        no_sideways_page(page)
        assert_legend_matches(page, VIEW, expect_marks=['full', 'short', 'none'])
        # A gap is one key press from filling it.
        gap.focus()
        page.keyboard.press('Enter')
        expect(page.locator('.side-panel:not([hidden]), .dock-panel').last).to_contain_text(LONG_DUTY)
    finally:
        context.close()


def test_people_are_one_line_each_and_a_long_name_keeps_its_code(browser, live_server, h):
    draft, (short, long) = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/people/2026-10-03?edit={draft['id']}")
        head = lambda pid: page.locator(f'{VIEW} .pg-row[data-row-person="{pid}"] .pg-name')
        box = lambda n: n.evaluate('n => {const r = n.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom];}')
        expect(head(short).locator('strong')).to_have_text('Li Wu')
        # Name and code on one line, in a row that is still a full target.
        name, code, row = box(head(short).locator('strong')), box(head(short).locator('small')), box(head(short))
        assert code[0] >= name[2] and code[1] < name[3]
        assert 24 <= row[3] - row[1] <= 36, row
        # The long name fills the column and keeps its code under it, inside the column.
        name, code, column = box(head(long).locator('strong')), box(head(long).locator('small')), box(head(long))
        assert code[1] >= name[3] - 2 and code[2] <= column[2] and name[2] <= column[2]
        # The cut name can be read whole: its card says it at once, and still does when the card's facts cannot be read.
        page.route('**/api/people/*/card', lambda route: route.abort('failed'))
        with page.expect_event('requestfailed', lambda r: r.url.endswith('/card')):
            head(long).locator('strong').hover()
            expect(page.locator('.hovercard.who-card .who-name')).to_have_text(LONG_PERSON)
        reads_whole(page, head(long).locator('strong'), LONG_PERSON)
        # The group's people and hours sit beside its name.
        group = page.locator(f'{VIEW} .pg-group-head').first
        assert box(group.locator('.wk-count'))[0] - box(group.locator('strong'))[2] <= 12
        no_sideways_page(page)
    finally:
        context.close()


def test_the_day_names_a_short_duty_and_its_now_line_moves(browser, live_server, h):
    draft, _ = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    line = page.locator(f'{VIEW} .sd-track .sd-now')
    try:
        show(page, f"schedule/day/2026-10-03?edit={draft['id']}")
        bar = page.locator(f'{VIEW} .sd-bar').filter(has_text=LONG_DUTY)
        # The two-hour strip is far shorter than the duty's name; the caption under it says the name whole, in its own block.
        strip, words, duty = bar.locator('.sd-span'), bar.locator('.sd-words'), bar.locator('.sd-part').first
        expect(duty).to_have_text(LONG_DUTY)
        side = lambda n, k: n.evaluate(f'n => n.getBoundingClientRect().{k}')
        assert side(strip, 'right') < side(duty, 'right') <= side(bar, 'right')
        assert side(words, 'top') >= side(strip, 'bottom')
        assert side(strip, 'height') >= 8, 'a bar thick enough to read its length'
        assert strip.evaluate('n => getComputedStyle(n).borderTopStyle') == 'dashed'  # a draft
        assert bar.evaluate('n => n.scrollWidth <= n.clientWidth')
        # Blocks that share a lane never meet.
        blocks = page.evaluate("""() => [...document.querySelectorAll('#schedule-view .sd-track')].flatMap(t => {
            const r = [...t.querySelectorAll('.sd-bar')].map(b => b.getBoundingClientRect());
            return r.flatMap((a, i) => r.slice(i + 1).filter(b => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom));})""")
        assert not blocks, blocks
        # What and who stand above when.
        assert side(bar.locator('.truncate'), 'top') < side(bar.locator('time'), 'top')
        # Now crosses the strip of the duty that is on (09:00 in an 08:00-10:00 session), and is in the key.
        inside = '''() => {const x = document.querySelector('#schedule-view .sd-track .sd-now').getBoundingClientRect().left,
            b = [...document.querySelectorAll('#schedule-view .sd-bar')].find(n => n.textContent.includes('08:00')).querySelector('.sd-span').getBoundingClientRect();
            return b.left < x && x < b.right;}'''
        expect(line.first).to_be_attached()
        assert page.evaluate(inside)
        assert_legend_matches(page, VIEW, expect_marks=['now'])
        # The line keeps the server's time, so a reply would put the page's moved clock right again: none can come, and
        # those already on their way (the drawn view's own late reads) are in before the clock moves.
        context.set_offline(True)
        reads_settled(page)
        page.clock.fast_forward('02:00:00')
        page.wait_for_function('() => !(' + inside + ')()')
        context.set_offline(False)
        # Only today has a now.
        show(page, f"schedule/day/2026-10-04?edit={draft['id']}")
        expect(page.locator(f'{VIEW} .sd-bar').first).to_be_visible()
        expect(line).to_have_count(0)
    finally:
        context.close()


def test_week_says_only_what_nothing_else_does_and_the_list_keeps_its_people_in_view(browser, live_server, h):
    draft, _ = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-04?edit={draft['id']}")
        # The headcount gap is the "1 open" place: said once to the eye, in full to a screen reader.
        state = page.locator(f'{VIEW} .wk-coverage-state', has_text='Mandatory headcount gap')
        expect(state).to_have_class(re.compile(r'\bsr-only\b'))
        expect(page.locator(f'{VIEW} .pchip.gap').first).to_be_visible()

        show(page, f"schedule/list/2026-10-03?edit={draft['id']}")
        row = page.locator('[data-table=planner-list] tbody tr').filter(has_text=LONG_DUTY).first
        pills = row.locator('td[data-col=people] .pchip')
        expect(pills).to_have_count(2)
        # A long name's pill is capped, its whole name in its tip, so whoever comes first is clear of the row's pinned
        # menu, on a small laptop too (the order of a session's people is not fixed).
        clear = '''() => {const cell = [...document.querySelectorAll('[data-table=planner-list] tbody tr')]
            .find(r => r.querySelectorAll('td[data-col=people] .pchip').length === 2)?.querySelector('td[data-col=people]');
            if (!cell) return false;
            const edge = cell.closest('tr').lastElementChild.getBoundingClientRect().left - cell.getBoundingClientRect().left;
            return [...cell.querySelectorAll('.pchip')].every(p => p.getBoundingClientRect().width + 16 <= edge);}'''
        for width in (1440, 1100):
            page.set_viewport_size({'width': width, 'height': 900})
            page.wait_for_function(clear)
            # The long duty takes the room there is, then more lines: none of it is cut.
            duty = row.locator('td[data-col=duty] .truncate')
            expect(duty).to_have_text(LONG_DUTY)
            assert duty.evaluate('n => n.scrollHeight <= n.clientHeight + 1 && n.scrollWidth <= n.clientWidth + 1'), width
        no_sideways_page(page)
    finally:
        context.close()


def test_a_phone_opens_on_today_with_its_tools_out_of_the_way(browser, live_server, h):
    draft, _ = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844})
    try:
        show(page, f"schedule/month/2026-10-03?edit={draft['id']}")
        bar = page.locator('.planner-toolbar')
        # One row: the dates, and one button for Search, view and filters.
        assert bar.bounding_box()['height'] <= 64
        expect(bar.locator('.dt-search, .dt-saved, .dt-tool')).to_have_count(4)
        for hidden in bar.locator('.dt-search, .dt-saved, .dt-tool').all():
            expect(hidden).to_be_hidden()
        # Today first; the days before it are one line, which opens them.
        first = page.locator(f'{VIEW} .ag-head').first
        expect(first).to_contain_text('Sat 3 Oct')
        expect(first).to_contain_text('Today')
        earlier = page.get_by_role('button', name=re.compile('^Earlier: Thu 1 Oct – Fri 2 Oct'))
        earlier.click()
        expect(page.locator(f'{VIEW} .ag-day').first).to_have_attribute('aria-label', '1 Oct 2026')
        # One button opens Search and the tools under the dates, reached next by the keyboard.
        tools = bar.get_by_role('button', name=re.compile('^Search, view and filters'))
        tools.click()
        expect(tools).to_have_attribute('aria-expanded', 'true')
        for name in ('Saved views', 'Filter', 'View settings'):
            expect(bar.get_by_role('button', name=re.compile('^' + name))).to_be_visible()
        # A search in use stays in sight when the rest is folded away: a list is never narrowed by something hidden.
        bar.locator('.dt-search').fill('Paediatric')  # the long duty, once on each day
        expect(page.locator(f'{VIEW} .ag-item')).to_have_count(2)
        tools.click()
        expect(bar.get_by_role('button', name=re.compile('^View settings'))).to_be_hidden()
        expect(bar.locator('.dt-search')).to_be_visible()
        no_sideways_page(page)
    finally:
        context.close()


def test_the_year_starts_this_month_and_leads_to_each_rota(browser, live_server, h):
    draft, _ = rota(h)
    later = h.workspace('November plan', '2026-11-01', '2026-12-01')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/year/2026-10-03?edit={draft['id']}")
        months = page.locator(f'{VIEW} .sd-ym')
        expect(months).to_have_count(12)
        expect(months.first).to_have_attribute('aria-label', 'October 2026')
        expect(months.last).to_have_attribute('aria-label', 'September 2027')
        expect(page.locator('.planner-toolbar .dt-search')).to_have_count(0)  # nothing in Year to search
        # Next month's draft is in sight though another one is open, and opens from its month.
        november = page.get_by_role('region', name='November 2026', exact=True)
        expect(november.get_by_role('button', name='November plan Draft')).to_be_visible()
        # The first month with nothing planned offers to start it; the later ones say so quietly.
        expect(page.get_by_role('button', name='Plan this month: December 2026', exact=True)).to_be_visible()
        expect(page.get_by_role('button', name=re.compile('^Plan this month'))).to_have_count(1)
        expect(page.get_by_role('button', name='Not planned: start a rota for January 2027', exact=True)).to_be_visible()
        expect(months.nth(3)).not_to_contain_text('Not planned')
        november.get_by_role('button', name='November plan Draft').click()
        expect(page).to_have_url(re.compile(rf"#schedule/month/2026-11-01\?edit={later['id']}"))
    finally:
        context.close()
