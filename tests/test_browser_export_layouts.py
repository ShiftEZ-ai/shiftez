"""Print or export › Layout in the real dialog: pick a layout, change its rows and columns, and save it as an image, a web
page and data. What is saved is what the preview shows; choices last; staff get their own duties only; a rota download past
its limit is said before Save, with a way on."""
import csv
import io
import json
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s
from packages.domain.reports import schedule_print

from .governance_support import identity
from .export_layout_support import busy, days, people, schedule, session
from .test_browser import browser, holding, live_server, navigate, planner_tool, sign_in, wait_held  # noqa: F401
from .test_browser_qa_planner import checked_rota, settled
from .test_browser_schedule_export import open_export
from .test_browser_schedule_export_xlsx_csv import _published_two_session_rota

pytestmark = pytest.mark.browser
SESSIONS = re.compile(r'/api/schedule/sessions\?')


def open_dialog(page):
    """The dialog on a format whose preview has no pages."""
    planner_tool(page, 'Export…')
    dialog = page.get_by_role('dialog', name='Print or export', exact=True)
    expect(dialog).to_be_visible()
    return dialog


def choose(dialog, group, name):
    dialog.get_by_role('radiogroup', name=group, exact=True).get_by_role('radio', name=name, exact=True).click()


def save(page, dialog, name, folder):
    """Saves with the button `name`; the file's path and its suggested name."""
    button = dialog.get_by_role('button', name=name, exact=True)
    expect(button).to_be_enabled()
    with page.expect_download() as got:
        button.click()
    path = folder / got.value.suggested_filename
    got.value.save_as(str(path))
    return path


def test_no_two_headings_of_a_sheet_lie_over_each_other(browser, live_server, h):
    """Every design on A4 and on A3; as on screen it is the List, whose headings stay in place while it scrolls. Then the web page."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/list/2026-10-04'); settled(page)
        dialog, preview = open_export(page)
        designs = [x.strip() for x in dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio').all_inner_texts()]
        assert len(designs) == 8
        drawn = "() => !!document.querySelector('.export-preview:not([aria-busy]) .export-page:not([data-earlier])') && !document.querySelector('.export-preview [data-earlier]')"
        over = []
        for paper in ('a4', 'a3'):
            for design in designs:
                if (paper, design) != ('a4', designs[0]):  # what is open first is drawn already
                    preview.locator('.export-page').evaluate_all("ns => ns.forEach(n => n.dataset.earlier = '')")
                    if design == designs[0]:
                        dialog.get_by_label('Paper', exact=True).select_option(paper)
                        page.wait_for_function(drawn)
                        preview.locator('.export-page').evaluate_all("ns => ns.forEach(n => n.dataset.earlier = '')")
                    choose(dialog, 'Layout', design)
                    page.wait_for_function(drawn)
                found = preview.locator('.export-page').evaluate_all("""pages => pages.map(p => {
                  const heads = [...p.querySelectorAll('.export-body :is(th,.wk-head>*,.pg-head>*,.rc-head>*)')].map(n => ({n, r: n.getBoundingClientRect()})).filter(x => x.r.width > 1 && x.r.height > 1);
                  const lap = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
                  return {heads: heads.length, over: heads.flatMap((a, i) => heads.slice(i + 1).filter(b => !a.n.contains(b.n) && lap(a.r, b.r)).map(b => a.n.textContent + ' | ' + b.n.textContent))}; })""")
                assert sum(x['heads'] for x in found) > 1, (paper, design)
                over += [(paper, design, *x['over']) for x in found if x['over']]
        assert not over, over
        # The web page's table is as wide as its heading, not only as wide as its words.
        dialog.get_by_label('Range', exact=True).select_option('week')
        choose(dialog, 'Layout', 'People by day'); choose(dialog, 'Format', 'Web page (HTML)')
        expect(preview.locator('.xl-web thead .xl-day')).to_have_count(7)
        right = 'n => Math.round(n.getBoundingClientRect().right)'
        assert abs(preview.locator('.xl-web .xl-table').evaluate(right) - preview.locator('.xl-web .xl-mast').evaluate(right)) <= 1
    finally:
        context.close()


def test_a_layout_is_chosen_changed_and_saved_as_an_image_a_web_page_and_data(browser, live_server, h, tmp_path):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        expect(dialog.get_by_role('radio', name='As on screen', exact=True).first).to_have_attribute('aria-checked', 'true')
        expect(dialog.get_by_text('Customise', exact=True)).to_have_count(0)  # one step, only when there is a layout

        # Coverage bars: a row per person, a bar for each duty named without its colour, and where a place is open.
        choose(dialog, 'Layout', 'Coverage bars')
        bars = preview.locator('.xl-bars')
        expect(bars).to_be_visible()
        expect(bars.locator('.xl-bar:not(.xl-gap)')).to_have_count(2)
        expect(bars).to_contain_text('Staff 01(test)'); expect(bars).to_contain_text('Staff 02(test)')
        expect(bars.locator('.xl-pseudo')).to_contain_text('Open places')
        expect(bars.locator('.xl-group')).to_have_count(0)
        # A number where a place is open; the day with more people than it needs says how many, not "all filled".
        expect(bars.locator('.xl-cover-row .xl-lack:not(.xl-much)')).to_have_count(1)
        expect(bars.locator('.xl-cover-row .xl-much')).to_have_text(re.compile(r'^\+\d+$'))
        # What a bar says is whole and inside it.
        assert bars.locator('.xl-bar').evaluate_all('''ns => ns.every(n => { const b = n.getBoundingClientRect(); return [...n.children].slice(1).every(c => {
            const r = c.getBoundingClientRect(); return r.top >= b.bottom - 2 || r.left >= b.left - 1 && r.right <= b.right + 1 && r.bottom <= b.bottom + 2; }); })''')
        expect(preview.locator('.export-page').first).to_contain_text('Draft, not published')
        # A bar lies where its times say: four hours are a sixth of its day.
        ratio = bars.locator('.xl-bar').first.evaluate('n => (n.getBoundingClientRect().width + 2) / n.closest("td").getBoundingClientRect().width')
        assert abs(ratio - 4 / 24) < .02

        # Rows and columns directly, then swapped; each choice settles and draws at once, and focus stays on its control.
        choose(dialog, 'Layout', 'People by day')
        dialog.get_by_text('Customise', exact=True).click()
        dialog.get_by_label('Columns', exact=True).select_option('service')
        expect(dialog.get_by_label('Columns', exact=True)).to_be_focused()
        expect(preview.locator('.xl-table thead')).to_contain_text('Continuity clinic')
        dialog.get_by_role('button', name='Swap rows and columns', exact=True).click()
        expect(dialog.get_by_label('Rows', exact=True)).to_have_value('service')
        expect(preview.locator('.export-title')).to_have_text('Services by person')
        # The key says the times while cells are compact; written out, each duty says its own until it is hidden.
        expect(preview.locator('.xl-table .xl-time')).to_have_count(0)
        dialog.get_by_role('checkbox', name='Compact cells', exact=True).uncheck()
        expect(preview.locator('.xl-table .xl-time').first).to_be_visible()
        dialog.get_by_role('button', name='Hide Time', exact=True).click()
        expect(preview.locator('.xl-table .xl-time')).to_have_count(0)
        expect(preview.locator('.xl-table')).to_be_visible()

        # The image is a PNG of the page drawn.
        choose(dialog, 'Format', 'Image (PNG)')
        image = save(page, dialog, 'Save PNG', tmp_path)
        assert image.read_bytes().startswith(b'\x89PNG\r\n\x1a\n') and image.stat().st_size > 10_000
        assert 'Services by person' in image.name and '(draft, not published)' in image.name

        # The choices last for the session, and the same ones make the web page and the data.
        dialog, preview = open_export(page)
        expect(preview.locator('.export-title')).to_have_text('Services by person')
        choose(dialog, 'Format', 'Web page (HTML)')
        expect(preview.locator('.xl-web .xl-table')).to_be_visible()
        expect(dialog.get_by_role('region', name='Page', exact=True)).to_have_count(0)
        web = save(page, dialog, 'Save HTML', tmp_path)
        expect(dialog).to_have_count(0)

        # It opens on its own: no network, no scripts, its own headers, readable on a phone without scrolling sideways.
        alone = browser.new_context(offline=True, java_script_enabled=False, viewport={'width': 390, 'height': 800})
        try:
            sheet, asked = alone.new_page(), []
            sheet.on('request', lambda r: asked.append(r.url))
            sheet.goto(web.as_uri())
            assert asked == [web.as_uri()]
            expect(sheet.get_by_role('heading', name='Services by person', exact=True)).to_be_visible()
            expect(sheet.locator('.export-status')).to_have_text('Draft, not published')
            expect(sheet.locator('th[scope=col]').first).to_have_count(1)
            expect(sheet.locator('.xl-table')).to_contain_text('Staff 01(test)')
            assert sheet.locator('.xl-web').evaluate('n => n.scrollWidth <= 390 && getComputedStyle(n).backgroundColor === "rgb(255, 255, 255)"')
            left = 'n => Math.round(n.getBoundingClientRect().left)'  # what the page is and whose, under each other
            assert sheet.locator('.export-draft-name').evaluate(left) == sheet.locator('.export-title').evaluate(left)
            sheet.set_viewport_size({'width': 1280, 'height': 800})
            expect(sheet.get_by_role('columnheader', name='Staff 01(test)', exact=True)).to_be_visible()
        finally:
            alone.close()

        dialog = open_dialog(page)
        choose(dialog, 'Format', 'Data (CSV)')
        expect(dialog.get_by_role('radiogroup', name='Rows', exact=True)).to_have_count(0)
        data = save(page, dialog, 'Save CSV', tmp_path)
        rows = list(csv.reader(io.StringIO(data.read_text(encoding='utf-8-sig'))))
        assert rows[0][:2] == ['Rank', 'Service'] and {'Staff 01(test)', 'Staff 02(test)'} <= set(rows[0])
    finally:
        context.close()


def test_a_preset_keeps_its_layout_and_a_paper_preset_keeps_the_one_chosen(browser, live_server, h):
    checked_rota(h)
    layout = {'kind': 'list', 'rows': 'person', 'title': 'Who works when'}
    h.command('coordinator', 'table_view.create', {'table_key': 'schedule_print', 'name': 'Who list', 'definition': {'print': {'layout': layout}}})
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        choose(dialog, 'Layout', 'Coverage bars')
        expect(preview.locator('.xl-bars')).to_be_visible()
        # A built-in preset is a paper choice.
        dialog.get_by_role('button', name=re.compile('^Preset: ')).click()
        page.get_by_role('menu', name='Presets', exact=True).get_by_role('menuitemradio', name=re.compile('^Handout')).click()
        expect(preview.locator('.export-doc.grey .xl-bars')).to_be_visible()
        expect(dialog.get_by_role('button', name=re.compile('^Preset: Handout'))).not_to_have_attribute('aria-label', re.compile('changed'))
        # A saved one holds the layout, as the server stores it.
        dialog.get_by_role('button', name=re.compile('^Preset: ')).click()
        page.get_by_role('menu', name='Presets', exact=True).get_by_role('menuitemradio', name=re.compile('^Who list')).click()
        expect(preview.locator('.export-title').first).to_have_text('Who works when')
        expect(preview.locator('.xl-list')).to_be_visible()
        expect(dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio', name='List', exact=True)).to_have_attribute('aria-checked', 'true')
    finally:
        context.close()


def test_a_long_drawing_says_how_long_and_can_be_cancelled(browser, live_server, h):
    """A big month takes a while: the preview says for how long, Cancel ends it with the dialog and its choices kept,
    nothing half drawn can be saved, and Draw again draws it."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        choose(dialog, 'Layout', 'Coverage bars')
        expect(preview.locator('.xl-bars')).to_be_visible()
        waiting, action = dialog.locator('.export-waiting'), dialog.get_by_role('button', name='Print…', exact=True)
        expect(waiting).to_be_hidden()
        with holding(page) as held:
            held.hold(SESSIONS)
            dialog.get_by_label('Range', exact=True).select_option('month')
            wait_held(page, held[SESSIONS])
            expect(waiting).to_have_text(re.compile(r'^Drawing the pages · 0:0\d Cancel$'))
            waiting.get_by_role('button').click()
            expect(dialog.get_by_role('status')).to_have_text('Nothing to save · cancelled')
            expect(action).to_be_disabled()
            held.release(SESSIONS)
        expect(preview.locator('.export-page')).to_have_count(0)  # what arrives after Cancel is not drawn
        expect(dialog.get_by_label('Range', exact=True)).to_have_value('month')
        again = waiting.get_by_role('button', name='Draw again', exact=True)
        expect(again).to_be_focused()
        again.click()
        expect(preview.locator('.xl-bars').first).to_be_visible()
        expect(action).to_be_enabled(); expect(waiting).to_be_hidden()
    finally:
        context.close()


# For each page: what its bars say, what its key explains and shows, and any part of a bar that is cut or on its edge.
BARS_READ = """pages => pages.map(p => {
    const text = n => n.textContent.trim(), bars = [...p.querySelectorAll('.xl-bar:not(.lg-mark)')], key = p.querySelector('.export-key'), look = n => n && getComputedStyle(n).backgroundColor;
    const tight = bars.flatMap(b => { const o = b.getBoundingClientRect(), z = o.width / b.offsetWidth; return [...b.children].slice(1).filter(c => { const r = c.getBoundingClientRect();
        return r.left < o.left + 2 * z || r.right > o.right - 2 * z || r.top < o.top - z || r.bottom > o.bottom + 2 * z; }).map(text); });
    return {tight, bars: bars.length, said: [...new Set(bars.flatMap(b => [...b.children].slice(1).map(text)))].filter(x => x && !/^[×\\d]/.test(x)).sort(),
        key: [...key.querySelectorAll('.xl-code')].map(text).sort(), words: text(key),
        read_only: [...new Set(bars.filter(b => b.matches('.xl-context')).map(look))], read_only_key: look(key.querySelector('.xl-bar.xl-context')),
        nights: [...new Set(bars.filter(b => b.matches('.xl-night')).map(look))], night_key: look(key.querySelector('.xl-night'))};
})"""


# Lays synthetic data out as pages in the real page, and reads them with READ.
BARS_PAGES = """async ({data, next}) => {
    const {pagesOf} = await (await window.importBundle('page_code.js')).exportCode.load(), {STANDARD} = await window.importBundle('print_presets.js'), x = await window.importBundle('export_layout.js');
    const layout = x.normaliseLayout({...x.LAYOUTS.find(l => l.key === 'bars').layout, ...next});
    const {doc} = pagesOf([{title: 'Coverage bars', period: 'December 2026', department: 'Department', status: 'Published', draft: false, by: 'Coordinator', filters: [],
        view: document.createElement('div'), schedule: data, layout, days: {asked: data.days, shown: data.days}}], {...STANDARD, layout});
    document.body.append(doc); try { return (READ)([...doc.querySelectorAll('.export-page')]); } finally { doc.remove(); }
}"""


@pytest.mark.parametrize('next_', [{}, {'colour_by': 'type'}, {'group_by': 'service'}, {'properties': [{'key': 'code', 'on': True}, {'key': 'duty', 'on': True}]}],
                         ids=['service', 'type', 'grouped', 'code and duty'])
def test_the_key_of_bars_explains_what_is_drawn_and_no_more(browser, live_server, h, next_):
    """A month of 44 people on its pages: every code in a page's key is said by a bar on that page and every code said is in
    the key; no word is cut or touches its bar's edge; a published bar says the same letters as the rest, in grey."""
    checked_rota(h)
    data = busy(44, 222)
    for i, x in enumerate(data['sessions']):
        x['type_code'] = ['WR', 'PMA', 'RPM', 'A'][i % 4] + str(i % 9)
        x['context'] = i < 20
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        pages = page.evaluate(BARS_PAGES.replace('READ', BARS_READ), {'data': data, 'next': next_})
    finally:
        context.close()
    assert len(pages) >= 2 and sum(p['bars'] for p in pages) > 200
    for p in pages:
        assert p['tight'] == []
        said = [w for w in p['said'] if not w.startswith(('Duty ', 'Emergency department'))]  # a duty's name needs no key
        assert p['key'] == said and said
        if p['read_only']:
            assert p['read_only'] == [p['read_only_key']] and 'Published, read-only' in p['words']
        assert (p['night_key'] in p['nights']) if p['nights'] else p['night_key'] is None
    if next_.get('group_by'):  # its days are as wide as the longest code, so a group of long ones is not left blank
        assert {'PMA', 'RPM', 'WR'} <= {w.rstrip('0123456789') for p in pages for w in p['said']}
    if not next_:  # one kind of code on the sheet: the coverage's
        assert not [w for p in pages for w in p['said'] if re.match(r'(WR|PMA|RPM|A)\d', w)]
    assert any(p['read_only'] for p in pages) and any(p['nights'] for p in pages)


HEADS = """async ({small, large}) => {
    const {pagesOf} = await (await window.importBundle('page_code.js')).exportCode.load(), {STANDARD} = await window.importBundle('print_presets.js'), x = await window.importBundle('export_layout.js'), out = [];
    const cases = [[small, true, ['key'], 'normal'], [large, true, ['key'], 'normal'], [large, true, ['key', 'title', 'period'], 'narrow'], [large, false, ['key', 'title', 'period'], 'normal'], [large, false, ['key', 'status'], 'wide']];
    for (const {key, layout} of x.LAYOUTS) for (const [data, draft, include, margins] of cases) {
        const {doc} = pagesOf([{title: 'Own title', period: 'Own period', department: 'Own department', status: 'Own rota', draft, by: 'Coordinator', filters: [], view: document.createElement('div'),
            schedule: data, layout, days: {asked: data.days, shown: data.days}}], {...STANDARD, layout, include, margins, ...(data === large ? {scale: 'custom', scale_percent: 130} : {})});
        document.body.append(doc);
        try { out.push({key, large: data === large, draft, named: include.includes('title'), pages: [...doc.querySelectorAll('.export-page')].map(p => {
            const box = p.getBoundingClientRect(), mm = 96 / 25.4, body = p.querySelector('.export-body').getBoundingClientRect(), run = p.querySelector('.export-run'), at = run?.getBoundingClientRect();
            const marks = [...p.querySelectorAll('.export-status.draft')].map(n => { const r = n.getBoundingClientRect(), c = getComputedStyle(n);
                return {said: n.textContent, seen: r.width > 40 && r.left >= box.left && r.right <= box.right + 1 && r.top >= box.top + 5 * mm - 1 && r.bottom <= body.top, look: [c.fontSize, c.fontWeight, c.color].join(' ')}; });
            return {marks, head: !!p.querySelector('.export-head'), run: run && {said: run.textContent, tall: at.height, clear: at.top - box.top >= 5 * mm - 1 && at.bottom <= body.top}, own: /Own (title|period|department|rota)/.test(p.outerHTML), over: p.scrollHeight - Math.round(p.offsetHeight)}; })}); } finally { doc.remove(); }
    }
    return out; }"""


def test_every_page_says_at_its_head_what_it_is_when_and_that_it_is_a_draft(browser, live_server, h):
    """A page can be hung up alone. One page or many, whatever the margins; what is off is nowhere on it, and a published page with
    nothing to say has no head."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        who, period = people(8), days('2026-12-07', 7)
        small = schedule([session(i, d, [f'p{i:03}']) for i, d in enumerate(period)], who, period)
        got = page.evaluate(HEADS, {'small': small, 'large': busy(60, 300)})
    finally:
        context.close()
    assert len(got) == 35
    for sheet in got:
        pages, draft = sheet['pages'], sheet['draft']
        assert len(pages) >= 3 if sheet['large'] else len(pages) == 1, (sheet['key'], len(pages))
        assert all(p['over'] <= 1 for p in pages), sheet
        assert all([m['said'] for m in p['marks']] == ['Draft, not published'] * draft and all(m['seen'] for m in p['marks']) for p in pages), sheet
        assert len({m['look'] for p in pages for m in p['marks']}) == draft, sheet  # as large and as red as on the first page
        if not sheet['named'] and draft:
            assert not any(p['own'] for p in pages), sheet
        # A period without a year is written as its dates; a sheet in parts of its columns says which part it is.
        name, mark = r'Own title · .*2026( · (.+ · )?Part \d+ of \d+)?' if sheet['named'] else '', 'Draft, not published' if draft else ''
        assert pages[0]['head'] and any(not p['head'] for p in pages[1:]) == sheet['large'], sheet
        for p in pages:  # a page that begins a part of the dates has the whole head, as the first has
            if p['head'] or not name and not mark:
                assert p['run'] is None, (sheet['key'], p)
            else:
                assert p['run'] and re.fullmatch(name + mark, p['run']['said']) and p['run']['tall'] < 20 and p['run']['clear'], (sheet['key'], p)


def test_what_include_leaves_out_is_in_no_file_and_no_name(browser, live_server, h, tmp_path):
    """Title, Period and Status off, for a draft in the real dialog: each format's name and content are neutral, and still a draft's."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        choose(dialog, 'Layout', 'Coverage bars')
        expect(preview.locator('.xl-bars')).to_be_visible()
        for name in ('Title', 'Period', 'Status'):
            dialog.get_by_role('checkbox', name=name, exact=True).uncheck()
        expect(preview.locator('.export-title')).to_have_count(0)
        expect(preview.locator('.export-page .export-status.draft')).to_have_text('Draft, not published')
        for kind, button, suffix in (('Image (PNG)', 'Save PNG', '.png'), ('Web page (HTML)', 'Save HTML', '.html'), ('Data (CSV)', 'Save CSV', '.csv')):
            choose(dialog, 'Format', kind)
            path = save(page, dialog, button, tmp_path)
            assert path.name == f'Schedule (draft, not published){suffix}'
            if suffix == '.html':
                web = path.read_text(encoding='utf-8')
                assert '<title>Schedule (draft, not published)</title>' in web and 'Draft, not published' in web and 'Coverage bars' not in web and '<caption' not in web
            if suffix == '.csv':
                head, *rows = csv.reader(io.StringIO(path.read_text(encoding='utf-8-sig')))
                assert head[:6] == ['Person', 'Service', 'Start date', 'Start', 'End date', 'End'] and 'Duty type' not in head and rows
            expect(dialog).to_have_count(0)
            dialog = open_dialog(page)
        # A PDF is called what the tab is called while it is made, and the tab has its own name again afterwards.
        tab = page.title()
        page.evaluate('() => { window.print = () => { window.__pdf = document.title; }; }')
        choose(dialog, 'Format', 'Print / PDF')
        dialog.get_by_role('button', name='Print…', exact=True).click()
        page.wait_for_function('() => window.__pdf')
        assert page.evaluate('() => window.__pdf') == 'Schedule (draft, not published)'
        page.evaluate("() => window.dispatchEvent(new Event('afterprint'))")
        assert page.title() == tab != 'Schedule (draft, not published)'
    finally:
        context.close()


def test_a_year_in_the_web_page_has_no_words_that_only_a_tip_said(browser, live_server, h, tmp_path):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/year/2026-10-04')
        assert page.locator('#schedule-view .sd-yday').first.get_attribute('aria-label')
        dialog = open_dialog(page)
        choose(dialog, 'Format', 'Web page (HTML)')
        expect(dialog.locator('.export-preview .xl-web .sd-year')).to_be_visible()  # not the pages of the preview before it
        web = save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8')
    finally:
        context.close()
    body = web[web.index('<body>'):]
    assert body.count('sd-yday') >= 365 and 'October' in body
    # The key's own name is all that is left: it is on, and says no more than what it is.
    assert re.findall(r' (?:title|aria-label|aria-description|alt)="[^"]*"', body) == [' aria-label="Published and draft days"']


@pytest.mark.parametrize('role', ['approver', 'programme_lead', 'auditor'])
def test_what_each_planning_role_is_offered_and_its_files(browser, live_server, h, tmp_path, role):
    """The dialog offers what that role's Schedule has: the same sheets, groups and formats as a coordinator's, and files of them."""
    checked_rota(h); _published_two_session_rota(h)
    if role == 'programme_lead':
        identity(h, role, [role])
    seen = h.get(role, '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    names = {seen['people'][p]['display_name'] for x in seen['shifts'] for p in [a['person_id'] for a in x['participants']] if p in seen['people']}
    context, page = sign_in(browser, live_server, role, {'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/week/2026-10-04')
        expect(page.locator('#schedule-view')).to_be_visible()
        dialog = open_dialog(page); preview = dialog.get_by_role('img', name='Preview of the pages', exact=True)
        radios = lambda group: dialog.get_by_role('radiogroup', name=group, exact=True).get_by_role('radio').all_inner_texts()
        assert [x.strip() for x in radios('Format')] == ['Print / PDF', 'Image (PNG)', 'Web page (HTML)', 'Data (CSV)', 'Excel (.xlsx)']
        assert [x.strip() for x in radios('Layout')] == ['As on screen', 'Services by day', 'Daily rota', 'Calendar', 'People by day', 'Coverage bars', 'Totals', 'List']
        choose(dialog, 'Format', 'Web page (HTML)'); choose(dialog, 'Layout', 'People by day')
        expect(preview.locator('.xl-table')).to_be_visible()
        dialog.get_by_text('Customise', exact=True).click()
        groups = dialog.get_by_label('Group by', exact=True).locator('option').evaluate_all('ns => ns.map(n => n.value)')
        assert {'none', 'rank', 'programme', 'tag', 'service', 'location'} <= set(groups)
        expect(dialog.get_by_role('checkbox', name='Places filled / needed', exact=True)).to_have_count(1)
        files = {'People by day': save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8')}
        for layout in ('Services by day', 'Coverage bars', 'List'):
            expect(dialog).to_have_count(0)
            dialog = open_dialog(page)
            choose(dialog, 'Format', 'Web page (HTML)'); choose(dialog, 'Layout', layout)
            expect(dialog.get_by_role('img', name='Preview of the pages', exact=True).locator('.export-title')).to_have_text('Session list' if layout == 'List' else layout)
            files[layout] = save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8')
    finally:
        context.close()
    # Everyone this role reads on its Schedule, no ids, and nothing the server kept from it, in each layout.
    for layout, web in files.items():
        assert names and all(n in web for n in names) and not [p for p in seen['people'] if p in web], layout


def test_a_bar_too_short_for_its_letters_has_them_beside_it(browser, live_server, h):
    """Mornings in a week: each bar's coverage is still said without its colour, beside it, over no other bar or letters. Between
    two duties with no room for them they are left out, and the bar's tip has them."""
    checked_rota(h)
    period = days('2026-12-07', 7)
    data = schedule([session(p * 10 + d, day, [f'p{p:03}'], ('07:00', '13:00', '20:00')[(p + d) % 3], 3 if (p + d) % 3 < 2 else 4, service=(p + d) % 6) for p in range(18, 30) for d, day in enumerate(period)]
                    + [session(900 + i, period[2], ['p030'], f'{8 + 2 * i:02}:00', 2, service=i) for i in range(3)], people(31), period)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        rows = page.evaluate(BARS_PAGES.replace('READ', """pages => pages.flatMap(p => [...p.querySelectorAll('.xl-row:not(.xl-cover-row)')].map(row => {
            const box = n => n.getBoundingClientRect(), bars = [...row.querySelectorAll('.xl-bar')], beside = [...row.querySelectorAll('.xl-beside')], cells = [...row.querySelectorAll('.xl-cell:not(.xl-total)')];
            const over = (a, b) => box(a).left < box(b).right - .5 && box(a).right > box(b).left + .5;
            return {bars: bars.length, said: bars.filter(b => b.querySelector('.xl-letter')).length + beside.length, letters: beside.map(n => n.textContent),
                over: beside.some(n => [...bars, ...beside].some(o => o !== n && over(n, o)) || box(n).left < box(cells[0]).left - 1 || box(n).right > box(cells.at(-1)).right + 1),
                far: beside.some(n => !bars.some(b => Math.min(Math.abs(box(n).left - box(b).right), Math.abs(box(b).left - box(n).right)) < 6))};
        }))"""), {'data': data, 'next': {}})
    finally:
        context.close()
    *each, packed = rows
    assert len(each) == 12 and all(r['bars'] == r['said'] == 7 and not r['over'] and not r['far'] for r in each), rows
    assert all(re.fullmatch(r'V\d', x) for r in each for x in r['letters']) and sum(len(r['letters']) for r in each) >= 40
    assert packed['bars'] == 3 and packed['said'] == 2 and not packed['over']  # one on each free side


def test_a_wall_sheet_is_two_clicks_and_one_page(browser, live_server, h, tmp_path):
    """The Calendar takes the whole month whatever is on screen; a sheet of several pages goes on one A3 page in one click;
    its web page fits a laptop's window."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        choose(dialog, 'Layout', 'Calendar')
        expect(preview.locator('.xl-calendar')).to_be_visible()
        expect(dialog.get_by_label('Range', exact=True)).to_have_value('month')
        expect(preview.locator('.export-title').first).to_have_text('Calendar')
        expect(preview.locator('.xl-mast-side').first).to_contain_text('2 sessions · 2 people')
        # The whole page is in sight, and stays so when the window changes.
        whole = '() => {const p=document.querySelector(".export-preview"),r=p.querySelector(".export-page").getBoundingClientRect();return r.width>200&&r.width<=p.clientWidth&&r.height<=p.clientHeight+1;}'
        page.wait_for_function(whole)
        page.set_viewport_size({'width': 1100, 'height': 760})
        page.wait_for_function(whole)
        page.set_viewport_size({'width': 1440, 'height': 900})

        one = dialog.get_by_role('button', name='Fit on one A3 page', exact=True)
        summary = dialog.get_by_role('status')
        expect(summary).to_contain_text(re.compile(r'^1 page · A4'))
        expect(one).to_be_hidden()  # it is one page already
        dialog.get_by_label('Paper', exact=True).select_option('a4')
        dialog.get_by_label('Page break', exact=True).select_option('week')
        expect(summary).to_contain_text(re.compile(r'^\d+ pages · A4'))
        expect(one).to_be_visible()
        dialog.get_by_label('Page break', exact=True).select_option('none')
        expect(one).to_be_hidden()

        choose(dialog, 'Format', 'Web page (HTML)')
        web = save(page, dialog, 'Save HTML', tmp_path)
        alone = browser.new_context(offline=True, java_script_enabled=False, viewport={'width': 1280, 'height': 800})
        try:
            sheet = alone.new_page(); sheet.goto(web.as_uri())
            fits = 'n => n.scrollWidth <= innerWidth'
            assert sheet.locator('html').evaluate(fits)
            sheet.set_viewport_size({'width': 390, 'height': 800})
            assert sheet.locator('html').evaluate(fits)
        finally:
            alone.close()
    finally:
        context.close()


def test_on_a_phone_the_page_stays_above_its_controls(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 390, 'height': 844})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        body = dialog.locator('.export-studio')
        assert body.evaluate('n => n.scrollTop') == 0
        fitted = '() => {const p=document.querySelector(".export-preview"),r=p.querySelector(".export-page").getBoundingClientRect(),b=p.getBoundingClientRect();return r.width>100&&r.right<=b.right&&b.top>=0&&b.bottom<innerHeight/2;}'
        page.wait_for_function(fitted)
        choose(dialog, 'Layout', 'Coverage bars')
        expect(preview.locator('.xl-bars').first).to_be_visible()
        body.evaluate('n => n.scrollTo(0, n.scrollHeight)')
        page.wait_for_function(fitted)
        expect(dialog.get_by_role('button', name='Print…', exact=True)).to_be_in_viewport()
        assert body.evaluate('n => n.scrollWidth <= n.clientWidth')
    finally:
        context.close()


def test_staff_layouts_hold_only_what_their_schedule_shows(browser, live_server, h, tmp_path):
    _published_two_session_rota(h)
    screen = h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    mine, peer = (screen['people'][p]['display_name'] for p in h.seed['people'][:2])
    # The person they share a duty with is for that duty's own panel: sent apart, and in no file.
    own = h.get('staff', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    assert peer in json.dumps(own['colleague_people']) and peer not in json.dumps(own['people'])
    context, page = sign_in(browser, live_server, 'staff', {'width': 1280, 'height': 900})
    try:
        navigate(page, 'schedule/week/2026-10-04')
        expect(page.locator('#schedule-view')).to_be_visible()
        dialog, preview = open_export(page)
        choose(dialog, 'Layout', 'People by day')
        expect(preview.locator('.xl-table')).to_contain_text(mine)
        dialog.get_by_text('Customise', exact=True).click()
        # Rank, programme, tag and places filled are the planners' Schedule's.
        offered = dialog.get_by_label('Rows', exact=True).locator('option').evaluate_all('ns => ns.map(n => n.value)')
        assert 'person' in offered and not {'rank', 'programme', 'tag'} & set(offered)
        expect(dialog.get_by_role('checkbox', name='Places filled / needed', exact=True)).to_have_count(0)
        expect(preview.locator('.xl-cover')).to_have_count(0)
        choose(dialog, 'Format', 'Data (CSV)')
        text = save(page, dialog, 'Save CSV', tmp_path).read_text(encoding='utf-8-sig')
        rows = list(csv.reader(io.StringIO(text)))
        # The day of a colleague's own session holds nothing, and does not say that there was one.
        tuesday = rows[0].index('2026-10-06')
        assert mine in text and peer not in text and all(r[tuesday] == '' for r in rows[1:])
        for layout, title in (('People by day', 'People by day'), ('Coverage bars', 'Coverage bars'), ('List', 'Session list')):
            dialog = open_dialog(page); preview = dialog.get_by_role('img', name='Preview of the pages', exact=True)
            choose(dialog, 'Format', 'Web page (HTML)'); choose(dialog, 'Layout', layout)
            expect(preview.locator('.export-title')).to_have_text(title)
            web = save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8')
            assert mine in web and peer not in web and h.seed['people'][1] not in web, layout
            expect(dialog).to_have_count(0)
        # With the department's duties on screen the file has them too, and still nothing a planner alone sees.
        navigate(page, 'schedule/week/2026-10-04?duties=all')
        expect(page.locator('#schedule-view')).to_contain_text(peer)
        dialog = open_dialog(page); preview = dialog.get_by_role('img', name='Preview of the pages', exact=True)
        choose(dialog, 'Format', 'Web page (HTML)'); choose(dialog, 'Layout', 'People by day')
        expect(preview.locator('.xl-table')).to_contain_text(peer)
        expect(preview.locator('.xl-cover')).to_have_count(0)
        web = save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8')
        assert mine in web and peer in web and not [p for p in h.seed['people'] if p in web]
    finally:
        context.close()


def test_a_rota_download_past_its_limit_is_said_before_save_with_a_way_on(browser, live_server, h, tmp_path):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        page.route(f'**{s.SCHEDULE_EXPORT_PATH}', lambda route: route.fulfill(
            status=422, content_type='application/json', body='{"error": {"code": "EXPORT_LIMIT", "message": "Choose a shorter date range"}}'))
        dialog, preview = open_export(page)
        choose(dialog, 'Format', 'Excel (.xlsx)')
        dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        alert = dialog.get_by_role('alert')
        expect(alert).to_contain_text(f'at most {s.SCHEDULE_EXPORT_MAX_SHIFTS:,} sessions')
        expect(alert).to_contain_text('Nothing was saved. Choose shorter dates')
        # The way on keeps the dialog and holds every session on screen.
        alert.get_by_role('button', name='Use the List layout', exact=True).click()
        expect(preview.locator('.export-csv')).to_contain_text('Staff 01(test)')
        rows = list(csv.DictReader(io.StringIO(save(page, dialog, 'Save CSV', tmp_path).read_text(encoding='utf-8-sig'))))
        assert len(rows) == 2 and sum(int(r['Open places'] or 0) for r in rows) >= 1
    finally:
        context.close()


def test_the_published_sheets_way_back_is_a_full_touch_target_on_a_phone(browser):
    """The server's own print page: its one link is at least 44 px each way (WCAG 2.2 SC 2.5.5), and never printed."""
    snapshot = {'workspace': {'name': 'Sample rota', 'starts_on': '2026-10-05', 'ends_on': '2026-10-12'}, 'shifts': [], 'timezone': 'UTC',
                'week_start': 0, 'people': {}, 'locations': {}, 'services': {}}
    css = (Path(__file__).resolve().parents[1] / 'apps/web/public/assets/print.css').read_text(encoding='utf-8')
    context = browser.new_context(viewport={'width': 390, 'height': 800})
    try:
        page = context.new_page()
        page.set_content(schedule_print(snapshot, 1, True, stylesheet_url='about:blank'))
        page.add_style_tag(content=css)
        back = page.get_by_role('link', name='Back to schedule', exact=True)
        box = back.bounding_box()
        assert box['height'] >= 44 and box['width'] >= 44
        page.emulate_media(media='print')
        expect(back).to_be_hidden()
    finally:
        context.close()


def test_a_sheet_says_when_it_was_printed_on_the_departments_clock(browser, live_server, h, tmp_path):
    """The reader is in New York on the evening of the 4th; the department, two hours ahead of UTC, is past midnight."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, timezone_id='America/New_York')
    try:
        navigate(page, 'planner'); settled(page)
        page.clock.set_fixed_time('2026-10-04T22:30:00Z')
        assert page.evaluate('new Date().getDate()') == 4
        dialog, preview = open_export(page)
        said, saved = re.compile('Printed 5 Oct 2026 00:30 by '), re.compile('Saved 5 Oct 2026 00:30 by ')
        expect(preview.locator('.export-foot').first).to_contain_text(said)  # as on screen, on paper
        choose(dialog, 'Layout', 'Services by day')
        choose(dialog, 'Format', 'Image (PNG)')
        expect(preview.locator('.export-page .xl-table').first).to_be_visible()
        expect(preview.locator('.export-foot').first).to_contain_text(said)
        choose(dialog, 'Format', 'Web page (HTML)')
        expect(preview.locator('.xl-web .xl-table')).to_be_visible()
        assert saved.search(save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8'))
    finally:
        context.close()


def test_bars_go_by_hour_or_by_day_and_their_data_has_times(browser, live_server, h, tmp_path):
    """A week offers the choice, a month is by day anyway; as data the bars' Time is on in the list of fields, and can be switched off."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 1000})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        choose(dialog, 'Layout', 'Coverage bars')
        expect(preview.locator('.xl-ticks').first).to_be_visible()
        dialog.get_by_text('Customise', exact=True).click()
        eye = lambda name: dialog.get_by_role('button', name=name, exact=True)
        expect(eye('Show Time')).to_be_visible()
        choose(dialog, 'Each bar', 'By day')
        expect(preview.locator('.xl-ticks')).to_have_count(0)
        expect(preview.locator('.xl-bar').first).to_be_visible()
        assert set(preview.locator('.xl-table .xl-bar').evaluate_all('ns => ns.map(n => n.style.getPropertyValue("--from"))')) == {'0'}
        choose(dialog, 'Format', 'Data (CSV)')
        expect(eye('Hide Time')).to_be_visible()
        eye('Hide Time').click()
        expect(preview.locator('.export-csv')).not_to_contain_text('Start date')
        eye('Show Time').click()
        expect(preview.locator('.export-csv')).to_contain_text('Start date')
        # What was chosen for the data is not carried to the page, nor the other way round.
        choose(dialog, 'Format', 'Image (PNG)')
        expect(eye('Show Time')).to_be_visible()
        dialog.get_by_label('Range', exact=True).select_option('month')
        expect(dialog.get_by_role('radiogroup', name='Each bar', exact=True)).to_be_hidden()
        dialog.get_by_label('Range', exact=True).select_option('view')
        expect(dialog.get_by_role('radiogroup', name='Each bar', exact=True)).to_be_visible()
    finally:
        context.close()


def test_the_next_account_in_the_same_tab_finds_no_title_and_no_layout_of_the_last_one(browser, live_server, h):
    """The choices last for the session, and the session is one person's: signing out ends them, for a colleague of the same
    department and for an account of another one. Nothing of the title typed is on their page."""
    from apps.api import models as m
    from apps.api.db import transaction
    from .governance_support import identity
    from .test_browser_bulk_changes import switch_account
    checked_rota(h)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Second department (test)')
        db.add(other); db.flush()
        elsewhere = other.id
    identity(h, 'second_coordinator', ['coordinator'])
    identity(h, 'other_coordinator', ['coordinator'], department=elsewhere)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        for following in ('second_coordinator', 'other_coordinator'):
            navigate(page, 'planner'); settled(page)
            dialog, preview = open_export(page)
            choose(dialog, 'Layout', 'Coverage bars')
            dialog.get_by_text('Customise', exact=True).click()
            title = dialog.get_by_role('textbox', name='Title', exact=True)
            title.fill('Words of the last person'); title.press('Tab')  # the page takes a title when its field is left
            expect(preview.locator('.export-title').first).to_have_text('Words of the last person')
            dialog.get_by_role('button', name='Cancel', exact=True).click()
            expect(dialog).to_have_count(0)
            # Kept for the same person: the check below is not true of a dialog that forgets at once.
            dialog, preview = open_export(page)
            expect(preview.locator('.export-title').first).to_have_text('Words of the last person')
            dialog.get_by_role('button', name='Cancel', exact=True).click()
            expect(dialog).to_have_count(0)
            switch_account(page, following)
            navigate(page, 'planner'); settled(page)
            dialog = open_dialog(page)
            expect(dialog.get_by_role('radio', name='As on screen', exact=True).first).to_have_attribute('aria-checked', 'true')
            expect(dialog.get_by_role('radio', name='Coverage bars', exact=True)).to_have_attribute('aria-checked', 'false')
            expect(dialog.get_by_text('Customise', exact=True)).to_have_count(0)
            assert 'Words of the last person' not in page.content()
            dialog.get_by_role('button', name='Cancel', exact=True).click()
            expect(dialog).to_have_count(0)
            switch_account(page, 'coordinator')
    finally:
        context.close()
