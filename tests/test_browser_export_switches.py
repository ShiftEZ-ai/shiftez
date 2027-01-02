"""Print or export: what is switched off is in no part of any file. One table of every switch in the dialog against every format,
read from the contract and from the dialog itself, so a switch added later fails here until it says what its off means."""
import re

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s

from .export_layout_support import days, people, schedule, session
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_export_layouts import choose, open_dialog
from .test_browser_qa_planner import checked_rota, settled

pytestmark = pytest.mark.browser

# What each switch says while it is on, as nothing else in the files does: none of it is in any of them once it is off.
FIELDS = {  # Customise, "Shown, in this order" (with the key off: a key still says what a code that is drawn stands for)
    'time': r'03:17|11:41', 'code': 'CODEX', 'duty': 'Dutyname', 'service': 'Servicename', 'location': 'Placename', 'people': 'Person 0', 'lead': 'Team lead', 'overtime': 'Overtime',
    'supervisor': 'Supervisor|with Person', 'tags': 'Tagged', 'open': r'Open place|\bopen\b', 'places': r'\d/\d places', 'hours': r'8\.4 h'}
FLAGS = {  # Customise, its checkboxes
    'coverage': 'laces filled', 'closed': 'losed', 'totals': r'>Hours<|\bHours\r?\n|>Total<|>Duties<', 'overnight': r'Overnight|xl-night|--span: ?\d*\.5|day before'}
INCLUDE = {  # Include
    'title': 'Own title|Own department', 'period': 'Own period|16 Dec 2026|2026-12-07 2026', 'status': 'Own rota|losed|ublished|Status', 'key': 'view-legend|Weekend', 'filters': 'Filtered|Own filter',
    'page_numbers': 'Page 1 of', 'printed_by': 'Printed|Saved|Own author', 'signature': 'Checked by'}
SHUT = '1 closed session left out'
# A field whose column has the same heading as a checkbox: off with it, so what is left is the checkbox's own.
TWINS = {'coverage': 'places', 'totals': 'hours'}
# Kept on purpose, with why.
KEPT = {('service', 'bars', 'csv'): 'the coverage these bars show, chosen as such, has a column of its own'}
# Settings that are a choice between things or how the page looks, not something shown or left out. "Each bar" is tested by itself.
CHOICES = {'kind', 'rows', 'columns', 'group_by', 'cells', 'sort', 'colour_by', 'label', 'title', 'properties', 'compact', 'bars'}
LOOKS = {'schema_version', 'paper', 'orientation', 'scale', 'scale_percent', 'margins', 'colour', 'text_size', 'repeat_headers', 'page_break', 'range', 'view_id', 'format', 'image_dpi', 'wrap', 'groups', 'layout', 'include', 'page'}  # the interactive page's own parts: tests/test_client_page_data.py
# The dialog's own controls, by name: each switch above, and those that show or hide nothing.
NAMES = {'coverage': 'Places filled / needed', 'closed': 'Closed sessions', 'totals': 'Totals', 'overnight': 'Overnight',
         'title': 'Title', 'period': 'Period', 'status': 'Status', 'key': 'Key', 'filters': 'Active filters', 'page_numbers': 'Page numbers', 'printed_by': 'Printed by and date', 'signature': 'Signature line'}
PLAIN = {'Compact cells', 'Repeat column headers on every page', 'Include validation findings'}  # the last: tests/test_exports_session_units_parity.py

FILES = """async ({data, flags, twins, include}) => {
    const e = await (await window.importBundle('page_code.js')).exportCode.load(), {STANDARD} = await window.importBundle('print_presets.js'), x = await window.importBundle('export_layout.js'), {markup} = await window.importBundle('export_render.js'), out = [];
    // The files of one sheet: each page as the PDF and the picture draw it, the web page, the data, and the names with the ZIP's contents.
    const files = async (layout, include) => {
        const src = {title: 'Own title', period: 'Own period', department: 'Own department', status: 'Own rota', draft: false, by: 'Own author', filters: ['Own filter'], view: document.createElement('div'),
            schedule: data, layout, days: {asked: data.days, shown: data.days}}, print = {...STANDARD, layout, include}, {doc} = e.pagesOf([src], print);
        const item = {view: src.title, asked: data.days, shown: data.days, page: 1, pages: 1, draft: false, ext: 'csv'}, zip = e.bundleFiles([item, item], include);
        const web = await e.htmlOf([src], print, () => false), body = web.indexOf('<body>');
        return {page: markup(doc), html: web.slice(0, web.indexOf('<style>')) + web.slice(body), csv: e.layoutCsv([src], include), names: [e.fileTitle(src, print), ...zip.names, zip.contents, e.bundleName(src.department, [item, item], include)].join('\\n')}; };
    for (const {key, layout} of x.LAYOUTS) {
        const offered = x.fieldsOf(layout).map(f => f.key), all = {...layout, properties: offered.map(key => ({key, on: true}))}, unkeyed = include.filter(k => k !== 'key');
        const put = async (kind, name, layout, include) => out.push({key, kind, name, offered, files: await files(layout, include)});
        await put('on', '', all, include); await put('on', 'no key', all, unkeyed);
        for (const k of offered) await put('fields', k, {...all, properties: all.properties.map(p => ({...p, on: p.key !== k}))}, unkeyed);
        for (const k of flags) await put('flags', k, {...all, [k]: false, properties: all.properties.map(p => ({...p, on: p.key !== twins[k]}))}, include);
        for (const k of include) await put('include', k, all, include.filter(i => i !== k));
    }
    return out; }"""


def test_the_table_has_every_switch_of_the_contract():
    assert set(s.PrintLayout.model_fields) == set(FLAGS) | CHOICES
    assert set(s.PrintSettings.model_fields) == LOOKS
    assert set(s.PrintSettings.model_json_schema()['properties']['include']['items']['enum']) == set(INCLUDE) <= set(NAMES)
    assert set(FLAGS) <= set(NAMES)
    from .test_client_page_data import SAID as PAGE
    assert set(s.PRINT_PAGE_PARTS) | {'title', 'period', 'status', 'printed_by', 'filters'} == set(PAGE)  # each off once there


def test_what_is_switched_off_is_in_no_part_of_any_file(browser, live_server, h):
    """Every sheet, every switch off once with all the others on: the page (PDF and picture), the web page, the data and the names."""
    checked_rota(h)
    who, period = people(20), days('2026-12-07', 10)
    for p in who.values():
        p['tags'] = [{'id': 't', 'name': 'Tagged', 'colour': 'teal'}]
    dims = {'rank': ['Rank 1'], 'programme': [], 'tag': []}
    team = [{'person_id': 'p018', 'participation': 'supervisor', 'team_lead': True, 'overtime': True, 'dims': dims}, {'person_id': 'p019', 'participation': 'trainee', 'supervisor_person_id': 'p018', 'dims': dims}]
    said = {'hours': 8.4, 'type_name': 'Dutyname', 'type_code': 'CODEX', 'service_name': 'Servicename', 'location_name': 'Placename'}
    data = schedule([session(0, period[0], team, start='03:17', cover='short', **said), session(1, period[2], team, start='22:10', cover='met', **said), session(2, period[4], team, start='03:17', closed=True, **said),
                     session(3, period[6], team, start='03:17', context=True, **said), session(4, period[8], [], start='03:17', cover='short', **said)], who, period, earlier=1)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    page.set_default_timeout(120_000)
    try:
        navigate(page, 'planner'); settled(page)
        got = page.evaluate(FILES, {'data': data, 'flags': list(FLAGS), 'twins': TWINS, 'include': list(INCLUDE)})
    finally:
        context.close()
    words = {'fields': FIELDS, 'flags': FLAGS, 'include': INCLUDE}
    assert {f for x in got for f in x['offered']} == set(FIELDS), 'a field the table does not have'
    left, seen = [], {}
    for x in got:
        if x['kind'] == 'on':
            for kind, table in words.items():
                for name, pattern in table.items():
                    for file, text in x['files'].items():
                        if re.search(pattern, text):
                            seen.setdefault((kind, name), set()).add(file)
            continue
        pattern = words[x['kind']][x['name']]
        for file, text in x['files'].items():
            if x['name'] in ('closed', 'status'):  # what these two leave out is counted on the page, and nothing else says closed
                assert (SHUT in text) == (file in ('page', 'html')), (x['key'], x['name'], file)
                text = text.replace(SHUT, '')
            found = re.search(pattern, text)
            if found and (x['name'], x['key'], file) not in KEPT:
                left.append((x['key'], x['name'], file, text[max(0, found.start() - 60):found.end() + 20]))
    assert not left, '\n'.join(map(str, left))
    # Each is there to find while it is on: on the page, and in the web page too unless that has no pages to number.
    for kind, table in words.items():
        for name in table:
            assert {'page', 'html'} - ({'html'} if name == 'page_numbers' else set()) <= seen.get((kind, name), set()), (name, seen.get((kind, name)))
    assert all('csv' in seen['fields', name] for name in FIELDS) and {'names', 'csv'} <= seen['include', 'status'] and 'names' in seen['include', 'title'] & seen['include', 'period']


def test_the_dialog_has_no_switch_the_table_does_not_know(browser, live_server, h):
    """Every sheet in every format, as offered: its checkboxes and its fields' eyes."""
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 1000})
    fields = {s.VIEW_PROPERTY_DEFINITIONS[k]['label'].split(' (')[0] for k in FIELDS}
    try:
        navigate(page, 'planner'); settled(page)
        dialog = open_dialog(page)
        read = """n => ({checks: [...n.querySelectorAll('input[type=checkbox]')].map(i => i.name), eyes: [...n.querySelectorAll('.vs-eye')].map(b => b.getAttribute('aria-label').replace(/^(Hide|Show) /, ''))})"""
        checks, eyes, parts = {}, set(), set()
        formats = dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio').all_inner_texts()
        layouts = dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio').evaluate_all('ns => ns.map(n => n.getAttribute("aria-label"))')
        assert len(formats) == 5 and len(layouts) == 8
        for name in layouts:
            for kind in [f.strip() for f in formats if 'Excel' not in f]:
                web = name == 'As on screen' and 'HTML' in kind  # the same place holds the interactive page
                choose(dialog, 'Format', kind); choose(dialog, 'Layout', 'Interactive' if web else name)
                expect(dialog.get_by_text('Customise', exact=True)).to_have_count(0 if name == 'As on screen' else 1)
                now = dialog.evaluate(read)
                parts |= set(now['checks']) - set(NAMES.values()) if web else set()
                checks.setdefault(kind, set()).update(set(now['checks']) - set(s.PRINT_PAGE_PARTS.values()) if web else now['checks']); eyes |= set(now['eyes'])
        choose(dialog, 'Format', 'Excel (.xlsx)')
        checks['Excel'] = set(dialog.evaluate(read)['checks'])
    finally:
        context.close()
    assert set().union(*checks.values()) == set(NAMES.values()) | PLAIN, checks
    assert eyes == fields and parts == set(s.PRINT_PAGE_PARTS.values())
    # Data has no page: of Include it offers what its name and rows can say.
    assert checks['Data (CSV)'] & {NAMES[k] for k in INCLUDE} == {'Title', 'Period', 'Status'} and checks['Excel'] == {'Include validation findings'}
