"""Schedule › Print or export: the dialog's own save state. A save locks the settings until it ends (Cancel and Escape
stay), so the file and the next page offered are of what the dialog shows; a save that fails or is cancelled gives
every control back, and a bundle whose ZIP cannot be made marks no set failed. A synthetic export host draws the
pages, and the PNG step is held or failed in the page, so every case is timed by the test rather than the machine."""
import re
import zipfile

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_qa_planner import checked_rota, settled

pytestmark = pytest.mark.browser

ZIP_TOO_LARGE = 'The files are too large for one ZIP. Save fewer pages.'


def mount(page, parts=1, keep_throws=0):
    """The export dialog over a synthetic host: each draw is `parts` chunks, each a page. `window.__save.hold` holds
    every PNG encode in `window.__save.held` (`go` finishes it, `fail` refuses it); `failZip` makes the next ZIP fail
    as one too large to make; `keepThrows` makes that many saves fail as they start."""
    page.evaluate('''async ({parts, keepThrows}) => {
        const {exportDialog} = await window.importBundle('schedule_export.js');
        const {session} = await window.importBundle('print_presets.js');
        const {el} = await window.importBundle('dom.js');
        session.last = null;
        const probe = window.__save = {hold: false, held: [], failZip: false, keepThrows};
        if (!window.__saveHooks) {
            window.__saveHooks = true;
            const toBlob = HTMLCanvasElement.prototype.toBlob;
            HTMLCanvasElement.prototype.toBlob = function(done, ...rest) {
                if (!window.__save.hold) return toBlob.call(this, done, ...rest);
                window.__save.held.push({go: () => toBlob.call(this, done, ...rest), fail: () => done(null)});
            };
            const NativeBlob = window.Blob;
            window.Blob = class extends NativeBlob {
                constructor(parts, options) {
                    if (options?.type === 'application/zip' && window.__save.failZip) {
                        window.__save.failZip = false;
                        throw new Error('The files are too large for one ZIP. Save fewer pages.');
                    }
                    super(parts, options);
                }
            };
        }
        const list = label => el('div', {class: 'people-grid'},
            el('div', {class: 'pg-row pg-head', role: 'row'},
                el('div', {class: 'pg-name', role: 'columnheader'}, 'People'),
                el('div', {class: 'pg-day', role: 'columnheader'}, 'Mon 5')),
            el('div', {class: 'pg-row', role: 'row'},
                el('div', {class: 'pg-name', role: 'rowheader'}, `${label} · person 1`),
                el('div', {class: 'pg-cell', role: 'gridcell'})));
        exportDialog({
            views: [], days: ['2026-10-05', '2026-10-11'], rota: false, canShare: false, restore: () => {},
            keep: () => { if (probe.keepThrows > 0) { probe.keepThrows--; throw new Error('The Schedule could not keep these settings.'); } },
            draw: o => {
                const period = o.from && o.to ? `${o.from} to ${o.to}` : 'This week', day = o.from || '2026-10-05';
                // Each part is a chunk of the draw (as a week of a range broken by week), so it starts its own page.
                return Promise.resolve(Array.from({length: parts}, (_, k) => ({title: 'People', period, department: 'Department',
                    status: 'Published', draft: false, by: 'Coordinator', filters: [], view: el('div', {}, list(`${period} · part ${k + 1}`)),
                    days: {asked: [day], shown: [day]}})));
            },
        });
    }''', {'parts': parts, 'keepThrows': keep_throws})
    dialog = page.get_by_role('dialog', name='Print or export', exact=True)
    expect(dialog.locator('.export-page').first).to_be_visible()
    dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
    return dialog


def held(page, count=1):
    page.wait_for_function('n => window.__save.held.length === n', arg=count)


def settings(dialog):
    """Every setting a save locks: Preset, Format, Range and, with several pages, Page to save."""
    return [dialog.get_by_role('button', name=re.compile('^Preset: ')),
            *dialog.get_by_role('radiogroup', name='Format').get_by_role('radio').all(),
            dialog.get_by_label('Range', exact=True)]


def expect_locked(dialog, locked):
    for control in settings(dialog):
        (expect(control).to_be_disabled if locked else expect(control).to_be_enabled)()
    expect(dialog.get_by_role('button', name='Cancel', exact=True)).to_be_enabled()


def two_sets(dialog):
    dialog.get_by_label('Range', exact=True).select_option('dates')
    for label, first, last in (('Dates', '2026-10-05', '2026-10-11'), ('Dates 2', '2026-10-12', '2026-10-18')):
        if label != 'Dates':
            dialog.get_by_role('button', name='Add dates', exact=True).click()
        group = dialog.get_by_role('group', name=label, exact=True)
        for field, day in (('First day', first), ('Last day', last)):
            group.get_by_label(field, exact=True).fill(day)
            group.get_by_label(field, exact=True).press('Tab')
    sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
    expect(sets).to_have_count(2)
    return sets


@pytest.fixture
def export_page(browser, live_server, h):  # noqa: F811
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', route='schedule/week/2026-10-05?edit=none')
    errors, downloads = [], []
    page.on('pageerror', lambda err: errors.append(str(err)))
    page.on('download', lambda d: downloads.append(d))
    try:
        settled(page)
        yield page, errors, downloads
    finally:
        context.close()


def test_a_page_save_locks_the_settings_and_then_offers_the_next_saved_page(export_page):
    page, errors, downloads = export_page
    dialog = mount(page, parts=2)
    pick = dialog.get_by_label('Page to save', exact=True)
    expect(pick.locator('option').first).to_have_text('All pages (.zip)')
    expect(pick).to_have_value('all')
    expect(dialog.get_by_role('button', name='Save images (.zip)', exact=True)).to_be_enabled()
    pick.select_option('1')
    total = len(pick.locator('option').all()) - 1  # All pages (.zip), then every page
    assert total == 2
    page.evaluate('() => { window.__save.hold = true; }')
    dialog.get_by_role('button', name='Save PNG', exact=True).click()
    held(page)
    # While the page is made, no setting can change what is saved or the next page offered.
    expect_locked(dialog, True)
    expect(pick).to_be_disabled()
    expect(dialog.get_by_role('button', name='Saving…', exact=True)).to_be_disabled()
    with page.expect_download() as download:
        page.evaluate('() => window.__save.held.shift().go()')
    assert download.value.suggested_filename.endswith(' page 1.png')
    expect(page.get_by_text(f'Page 1 of {total} saved.', exact=True)).to_be_visible()
    # The dialog stays for the next page of the same document, with every setting back.
    expect(dialog).to_be_visible()
    expect_locked(dialog, False)
    pick = dialog.get_by_label('Page to save', exact=True)
    expect(pick).to_be_enabled()
    expect(pick).to_have_value('2')
    expect(dialog.get_by_role('button', name='Save PNG', exact=True)).to_be_enabled()
    assert len(downloads) == 1 and errors == []


@pytest.mark.parametrize('exit_path', ['cancel', 'escape'])
def test_closing_mid_save_downloads_nothing_and_a_new_dialog_saves(export_page, exit_path):
    page, errors, downloads = export_page
    dialog = mount(page)
    page.evaluate('() => { window.__save.hold = true; }')
    dialog.get_by_role('button', name='Save PNG', exact=True).click()
    held(page)
    if exit_path == 'cancel':
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    else:
        page.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    page.evaluate('() => window.__save.held.shift().go()')
    expect(page.locator('.export-offscreen')).to_have_count(0)
    assert downloads == [] and errors == []
    dialog = mount(page)
    with page.expect_download() as download:
        dialog.get_by_role('button', name='Save PNG', exact=True).click()
    assert download.value.suggested_filename.endswith('.png')
    expect(dialog).to_have_count(0)
    assert errors == []


def test_a_page_that_cannot_be_made_says_why_and_gives_the_settings_back(export_page):
    page, errors, downloads = export_page
    dialog = mount(page)
    page.evaluate('() => { window.__save.hold = true; }')
    dialog.get_by_role('button', name='Save PNG', exact=True).click()
    held(page)
    expect_locked(dialog, True)
    page.evaluate('() => window.__save.held.shift().fail()')
    expect(page.get_by_text(re.compile('^The image is too large for this browser'))).to_be_visible()
    expect(dialog).to_be_visible()
    expect_locked(dialog, False)
    save = dialog.get_by_role('button', name='Save PNG', exact=True)
    expect(save).to_be_enabled()
    page.evaluate('() => { window.__save.hold = false; }')
    with page.expect_download():
        save.click()
    expect(dialog).to_have_count(0)
    assert len(downloads) == 1 and errors == []


@pytest.mark.parametrize('sets', [1, 2])
def test_a_save_that_fails_as_it_starts_gives_the_settings_back(export_page, sets):
    page, errors, downloads = export_page
    dialog = mount(page, keep_throws=1)
    if sets == 2:
        two_sets(dialog)
    save = dialog.get_by_role('button', name='Save PNG' if sets == 1 else 'Save images (.zip)', exact=True)
    expect(save).to_be_enabled()
    save.click()
    if sets == 1:
        expect(page.get_by_text('The Schedule could not keep these settings.', exact=True)).to_be_visible()
    else:
        expect(dialog.get_by_role('status')).to_have_text('Nothing saved · set 1 of 2 could not be drawn')
    expect(dialog).to_be_visible()
    expect_locked(dialog, False)
    expect(save).to_be_enabled()
    with page.expect_download():
        save.click()
    expect(dialog).to_have_count(0)
    assert len(downloads) == 1 and errors == []


def test_a_zip_that_cannot_be_made_marks_no_set_failed_and_saves_again(export_page):
    page, errors, downloads = export_page
    dialog = mount(page)
    sets = two_sets(dialog)
    page.evaluate('() => { window.__save.failZip = true; }')
    save = dialog.get_by_role('button', name='Save images (.zip)', exact=True)
    save.click()
    # Every set was drawn: each says Ready, and the summary names the ZIP, never a set past the last.
    status = dialog.get_by_role('status')
    expect(status).to_have_text(f'Nothing saved · {ZIP_TOO_LARGE}')
    for k in range(2):
        expect(sets.nth(k)).to_contain_text('Ready')
        expect(sets.nth(k)).not_to_contain_text('Not drawn')
    expect(status).not_to_contain_text('set 3')
    expect_locked(dialog, False)
    expect(save).to_be_enabled()
    with page.expect_download() as download:
        save.click()
    with zipfile.ZipFile(download.value.path()) as bundle:
        assert bundle.namelist()[0] == '00 Contents.csv' and len(bundle.namelist()) == 3
    expect(dialog).to_have_count(0)
    assert len(downloads) == 1 and errors == []
