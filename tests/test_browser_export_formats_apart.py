"""Print, PNG and Excel are the same files whether or not the interactive page is offered, and whatever was chosen for it.
The compiled dialog over a made-up host, without the server: what goes to the print window, the picture's bytes, and what
the server is asked for its Excel file."""
import hashlib
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_browser import browser  # noqa: F401
from .test_client_page_data import partly_there

pytestmark = pytest.mark.browser

ASSETS = Path(__file__).resolve().parents[1] / 'apps/web/public/assets'
OPEN = """async ({data, layout, chosen}) => {
    const [{exportDialog}, {el}, {STANDARD, session}, {LAYOUTS}] = await Promise.all(['schedule_export', 'dom', 'print_presets', 'export_layout'].map(n => import(`/${n}.js`)));
    window.print = () => {window.printed = document.querySelector('#export-print').innerHTML;};
    session.last = {id: 'builtin:standard', print: {...STANDARD, layout: layout ? LAYOUTS.find(l => l.key === layout).layout : null, ...(chosen ? {page: chosen} : {})}};
    const row = (tag, words) => el('tr', {}, ...words.map(w => el(tag, {}, w))), ref = s => ({id: s.id, day: s.day, endDay: s.day}), shown = data.sessions.map(ref);
    exportDialog({views: [], days: [data.days[0], data.days.at(-1)], rota: true, canShare: false, restore() {}, keep() {}, layouts: {people: true, coverage: true},
        ...(chosen ? {page: {scope: 'one two', offers: chosen, read: async () => ({})}} : {}),
        serverExport: {rota: {source: {kind: 'draft', id: 'w1', revision: 3}, name: 'Own draft', starts_on: data.days[0], ends_on: '2026-10-27', draft: true}, teamRead: true, myPersonId: null,
            shownShifts: shown, allShifts: shown, screenDays: [data.days[0], data.days.at(-1)], download: async (path, o) => {window.asked = JSON.stringify([path, o.method, o.body]); return {blob: new Blob(['x']), filename: 'own.xlsx'};}},
        draw: async () => [{title: 'Own view', period: '20 to 25 October 2026', department: 'Own department', status: 'Own draft', draft: true, draft_name: 'Own draft', check: '', by: 'Own author', filters: [],
            view: el('div', {}, el('table', {}, el('thead', {}, row('th', ['Day', 'Duty', 'People'])), el('tbody', {}, ...data.sessions.map(s => row('td', [s.day, s.type_name, s.participants.map(p => data.people[p.person_id].display_name).join(', ')]))))),
            schedule: data, days: {asked: data.days, shown: data.days}}]});
}"""


def files(page, data, layout, chosen):
    """The three files with these settings: the printed pages, the picture's digest, the request for Excel."""
    page.goto('http://export.test/')
    page.evaluate(OPEN, {'data': data, 'layout': layout, 'chosen': chosen})
    dialog = page.get_by_role('dialog', name='Print or export', exact=True)
    formats = dialog.get_by_role('radiogroup', name='Format')
    expect(dialog.get_by_role('button', name='Print…', exact=True)).to_be_enabled()
    formats.get_by_role('radio', name='Image (PNG)', exact=True).click()
    save = dialog.get_by_role('button', name=re.compile('^Save (PNG|image)'))
    expect(save).to_be_enabled()
    expect(dialog.locator('.export-preview .export-page').first).to_be_visible()  # its own pages, never the interactive page's card
    with page.expect_download() as got:
        save.click()
    image = Path(got.value.path()).read_bytes()
    assert image.startswith(b'\x89PNG\r\n\x1a\n'), got.value.suggested_filename
    png = hashlib.sha256(image).hexdigest()
    page.goto('http://export.test/')
    page.evaluate(OPEN, {'data': data, 'layout': layout, 'chosen': chosen})
    expect(dialog.locator('.export-preview .export-page').first).to_be_visible()
    dialog.get_by_role('button', name='Print…', exact=True).click()
    page.wait_for_function('() => window.printed')
    printed = page.evaluate('window.printed')
    page.goto('http://export.test/')
    page.evaluate(OPEN, {'data': data, 'layout': layout, 'chosen': chosen})
    formats.get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
    dialog.get_by_role('radiogroup', name='What', exact=True).get_by_role('radio', name='Shown here', exact=True).click()
    dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
    page.wait_for_function('() => window.asked')
    return printed, png, page.evaluate('window.asked')


@pytest.mark.parametrize('layout', [None, 'people'], ids=['as_on_screen', 'people'])
def test_the_interactive_page_and_its_choices_change_no_other_file(browser, client_modules, layout):  # noqa: F811
    context = browser.new_context(viewport={'width': 1440, 'height': 900}, accept_downloads=True)
    page, errors = context.new_page(), []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.clock.set_fixed_time('2026-10-03T07:00:00Z')  # the time printed at the foot is the same each time

    def file(route):
        name = route.request.url.rsplit('/', 1)[-1]
        path = client_modules / name if name.endswith('.js') else ASSETS / name
        if not name:
            route.fulfill(content_type='text/html', body='<!doctype html><html lang="en"><link rel="stylesheet" href="/app.css"><link rel="stylesheet" href="/export_print.css"><body><button>Export</button></body></html>')
        elif path.is_file():
            route.fulfill(path=path)
        else:
            route.fulfill(status=404)

    page.route('http://export.test/**', file)
    try:
        data = partly_there()
        without = files(page, data, layout, None)
        assert 'Person 018 Sample' in without[0] and '"shift_ids"' in without[2]
        for chosen in (['people', 'duty', 'time'], ['people', 'tags', 'away', 'targets', 'hours', 'duty', 'places']):
            printed, png, asked = files(page, data, layout, chosen)
            assert printed == without[0] and png == without[1] and asked == without[2], (chosen, png, without[1], asked, without[2])
        assert not errors, errors
    finally:
        context.close()
