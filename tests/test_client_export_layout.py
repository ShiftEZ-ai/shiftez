"""Print or export › Layout, from the compiled client in Node: any rows by any columns, people with coverage bars and lists,
as the drawn table, the HTML file and the CSV. Every session in range is drawn or counted, every name survives whole in
every format, and nothing a person typed becomes markup or a formula."""
import csv
from html.parser import HTMLParser
import io
import json
from itertools import product
import re

import pytest
from pydantic import ValidationError

from packages.contracts import schemas as s

from .export_layout_support import (AWKWARD, LONG_NAME, LONG_SESSION, MARKUP, UNBROKEN, busy, days, department, people, run, schedule, session)

LAYOUTS = ['services', 'days', 'calendar', 'people', 'bars', 'totals', 'list']
AXES = [d['key'] for d in s.PRINT_DIMENSIONS] + [k for k, _ in s.PLANNER_TIME_AXES]

# Everything one layout gives: what it counts, the drawn text, the HTML file and the CSV.
DRAW = """
    const m = x.buildLayout(input.data, l), d = r.renderLayout(m);
    const page = r.webPage({title: m.title, department: 'Dept', period: 'P', status: 'Published', draft: false, filters: [], printed: 'Saved'}, [{period: 'P', root: d.root, legend: d.legend}], {grey: false, text: 'normal', sign: false});
    const cells = d.root.querySelectorAll('[data-shift]').flatMap(n => n.dataset.shift.split(' '));
    const out = {title: m.title, total: m.total, drawn: d.drawn.size, hidden: m.hidden.closed, note: x.hiddenWords(m), html: r.htmlFile(m.title, page, '.xl-table{color:red}'),
        rows: x.layoutRows(x.buildLayout(input.data, x.csvForm(l)), r.markWords), text: d.root.textContent, shifts: [...new Set(cells)].length, columns: m.columns.length, key: d.legend.textContent};
"""


class Page(HTMLParser):
    """The file as a browser reads it: its elements, their attributes and its text."""
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.tags, self.attrs, self.text, self._skip = [], [], '', 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += [(tag, k, v or '') for k, v in attrs]
        self._skip += tag == 'style'

    def handle_endtag(self, tag):
        self._skip -= tag == 'style'

    def handle_data(self, data):
        if not self._skip:
            self.text += data


def draw(client_modules, data, key, following='return out;', **next_):
    return run(client_modules, f'const l = layout({json.dumps(key)}, input.next);' + DRAW + following, {'data': data, 'next': next_})


def test_nothing_leaves_in_a_file_that_the_sheet_does_not_show(client_modules):
    """What the Schedule holds and an export never asks for (why a session was closed or a limit passed, contact and staff
    numbers, record ids, how a duty got there) is in no layout's web page or data; a field switched off is in neither."""
    who, period = people(20), days('2026-12-07', 10)
    for p in who.values():
        p.update({'pager': 'SECRET-pager', 'staff_number': 'SECRET-number', 'email': 'SECRET-mail', 'tags': [{'id': 'SECRET-tag-id', 'name': 'Tagged', 'colour': 'teal'}]})
    team = [{'person_id': 'p018', 'participation': 'supervisor', 'team_lead': True, 'overtime': True, 'override_reason': 'SECRET-override', 'source': 'SECRET-source', 'dims': {'rank': ['Rank 1'], 'programme': [], 'tag': []}},
            {'person_id': 'p019', 'participation': 'trainee', 'supervisor_person_id': 'p018', 'dims': {'rank': ['Rank 2'], 'programme': [], 'tag': []}}]
    data = schedule([session(1, period[0], team, notes='SECRET-note', closed_reason='SECRET-reason'), session(2, period[1], ['p018'], closed=True, closed_reason='SECRET-reason'),
                     session(3, period[2], ['p019'], context=True, publication_id='SECRET-publication')], who, period)
    off = [{'key': k, 'on': False} for k in ('time', 'code', 'duty', 'service', 'location', 'lead', 'overtime', 'supervisor', 'tags', 'open', 'places', 'hours')]
    for key in LAYOUTS:
        for chosen in ({}, {'properties': [{**p, 'on': True} for p in off]}, {'properties': off}):
            out = draw(client_modules, data, key, **chosen)
            for kind in ('html', 'rows'):
                said = json.dumps(out[kind], ensure_ascii=False)
                assert 'SECRET' not in said and 'p018' not in said and 'data-shift' not in said, (key, kind)
                if chosen.get('properties') is off:
                    assert 'Tagged' not in said and 'with Person 018' not in said and '1 open' not in said, (key, kind)
    # Year has no layout of its own and says more in its days' names than it shows: those names are not in the file.
    year = run(client_modules, """globalThis.innerWidth = 1280; const at = document.createElement("div"), day = (source, more) => ({source, sessions: 2, errors: 0, warnings: 0, unassigned: 0, ...more});
        const data = {sources: [{id: "SECRET-id", kind: "published", name: "SECRET-rota", checked: true}, {id: "d", kind: "draft", name: "SECRET-draft", checked: true, starts_on: "2026-03-02"}],
            days: {"2026-03-02": [day("SECRET-id")], "2026-03-03": [day("SECRET-id"), day("d")]}, date_set_markers: {"2026-03-02": [{name: "SECRET-date", date_set: "SECRET-set"}]}};
        const seen = n => JSON.stringify([n, ...n.querySelectorAll("*")].flatMap(e => e.attributes.map(a => a.value)));
        return calendarDays({me: {organisation: {timezone: "UTC", week_start: 0}, permissions: []}}, at, {view: "year", anchor: "2026-03-02", today: "2026-03-02", selected: "2026-03-02", drafts: ["d"], read: async () => data, pick() {}, open() {}})
            .then(() => { const drawn = at.querySelector(".sd-year"), screen = seen(drawn), copy = drawn.cloneNode(true); r.onlyShown(copy); return [screen, r.htmlFile("Year", copy, ""), drawn.textContent === copy.textContent]; });""",
        None, calendarDays='schedule')
    assert 'SECRET-rota' in year[0] and 'SECRET-date' in year[0]  # on screen they are there to find
    assert 'SECRET' not in year[1] and '<h2>March</h2>' in year[1] and year[2]
    assert not [a for a in Page(year[1]).attrs if a[1] in ('title', 'alt') or a[1].startswith('aria-') and a[1] != 'aria-hidden']


# What each field says, in words nothing else on the sheet has.
SAID = {'time': '03:17', 'code': 'CODEX', 'duty': 'Dutyname', 'service': 'Servicename', 'location': 'Placename', 'people': 'Person 019', 'lead': 'Team lead', 'overtime': 'Overtime',
        'supervisor': 'Supervisor', 'tags': 'Tagged', 'open': '2 open', 'places': '2/4 places', 'hours': '8.4 h'}


@pytest.mark.parametrize('key', LAYOUTS)
def test_a_field_switched_off_is_in_no_part_of_a_file(client_modules, key):
    """Each field off once with every other on, the key off too: it is in no text, tip or name for a screen reader of the web
    page, and in no cell of the data. With all of them on, each is there to find."""
    who, period = people(20), days('2026-12-07', 10)
    for p in who.values():
        p['tags'] = [{'id': 't', 'name': 'Tagged', 'colour': 'teal'}]
    dims = {'rank': ['Rank 1'], 'programme': [], 'tag': []}
    team = [{'person_id': 'p018', 'participation': 'supervisor', 'team_lead': True, 'overtime': True, 'dims': dims}, {'person_id': 'p019', 'participation': 'trainee', 'supervisor_person_id': 'p018', 'dims': dims}]
    data = schedule([session(i, period[i], team, start='03:17', hours=8.4, cover='short', type_name='Dutyname', type_code='CODEX', service_name='Servicename', location_name='Placename') for i in (0, 1, 4)], who, period)
    offered = run(client_modules, 'return x.fieldsOf(layout(input)).map(f => f.key);', key)
    words = {**SAID, **({'open': 'Open places'} if key == 'list' else {})}  # a column of numbers: its heading
    assert offered and set(offered) <= set(words)
    code = ('return [null, ...input.offered].map(off => { const l = layout(input.key, {coverage: false, totals: false, properties: input.offered.map(key => ({key, on: key !== off}))});'
            'const d = r.renderLayout(x.buildLayout(input.data, l), undefined, {key: true}), page = r.webPage({title: "T", department: "", period: "", status: "", draft: false, filters: [], printed: ""}, [{period: "", root: d.root, legend: null}], {grey: false, text: "normal", sign: false});'
            'return [r.htmlFile("T", page, ""), JSON.stringify(x.layoutRows(x.buildLayout(input.data, x.csvForm(l)), r.markWords))]; });')
    (html, rows), *without = run(client_modules, code, {'data': data, 'key': key, 'offered': offered})
    # A count has no fields but its hours, which are its last column.
    if key != 'totals':
        assert not [k for k in offered if words[k] not in html], [k for k in offered if words[k] not in html]
        assert not [k for k in offered if k not in ('open', 'tags', 'hours', 'time') and words[k] not in rows]
    for off, files in zip(offered, without):
        for kind, text in zip(('web page', 'data'), files):
            # Bars by service say the service: with it off it is in no bar, and is still their column of the data.
            assert words[off] not in text or (key, off, kind) == ('bars', 'service', 'data'), (off, kind)


def test_a_sheet_without_its_key_or_title_has_them_nowhere(client_modules):
    who, period = people(20), days('2026-12-07', 10)
    out = run(client_modules, 'const m = x.buildLayout(input, layout("bars", {title: "Own title"}));return [{}, {key: true, title: true}].map(off => r.markup(r.renderLayout(m, undefined, off).root));',
              schedule([session(i, d, ['p018']) for i, d in enumerate(period)], who, period))
    assert 'Service 0' in out[0] and 'Own title' in out[0] and 'Service 0' not in out[1] and 'Own title' not in out[1] and 'aria-label="V0 · Mon 7 Dec' in out[1]


def test_every_session_and_name_survives_in_every_layout_at_every_size(client_modules):
    """1, 47 and 150 people with every awkward name: each session is drawn, each full name is in the table, the file and the CSV."""
    sizes = {n: department(n) for n in (1, 47, 150)}
    got = run(client_modules, 'return Object.fromEntries(Object.entries(input.sizes).map(([n, data]) => [n, Object.fromEntries(input.keys.map(k => {'
              'const l = layout(k); return [k, ((input) => {' + DRAW + 'return {...out, html: "", text: "", names: Object.values(data.people).filter(p => !out.text.includes(p.display_name)).map(p => p.display_name)};})({data})]; }))]));',
              {'sizes': sizes, 'keys': LAYOUTS})
    for size, layouts in got.items():
        total = len(sizes[int(size)]['sessions'])
        working = {p['person_id'] for x in sizes[int(size)]['sessions'] if not x.get('closed') for p in x['participants']}
        assert len(working) == int(size)
        for key, out in layouts.items():
            assert (out['total'], out['drawn'], out['hidden'], out['note']) == (total, total, 0, ''), (size, key)
            assert out['names'] == [], (size, key)
            flat = '\n'.join(' '.join(row) for row in out['rows'])
            assert not [n for n in AWKWARD[:int(size)] if n not in flat], (size, key)


@pytest.mark.parametrize('count,sessions', [(150, 1100), (400, 3200)])
@pytest.mark.parametrize('key', ['bars', 'people', 'list'])
def test_a_large_department_is_complete_in_the_table_the_file_and_the_csv(client_modules, key, count, sessions):
    """A month at 150 people is a normal export and 400 a large one: nothing is capped, sampled or left out on the way."""
    data = busy(count, sessions)
    out = draw(client_modules, data, key, 'const file = out.html.replaceAll("<wbr>", ""), as = t => r.markup(document.createTextNode(t));'
               'return {...out, html: "", text: "", bytes: file.length, stamps: file.includes("data-shift"), rows: out.rows.length, missing: Object.values(input.data.people).filter(p => !file.includes(as(p.display_name))).length};')
    assert (out['total'], out['drawn'], out['shifts'], out['hidden']) == (sessions, sessions, sessions, 0)
    assert out['missing'] == 0 and not out['stamps'] and out['bytes'] < 12_000_000
    duties = sum(len(x['participants']) for x in data['sessions'])
    gaps = sum(1 for x in data['sessions'] if x['open_known'])
    if key == 'list':
        assert out['rows'] == sessions + 1
    if key == 'bars':  # the data keeps a full line for every duty and open place, however the bars are joined
        assert out['rows'] >= 1 + duties + gaps


@pytest.mark.parametrize('key', LAYOUTS)
def test_the_html_file_is_one_page_with_no_script_no_request_and_real_table_headers(client_modules, key):
    out = draw(client_modules, department(47, length=5), key)
    page = Page(out['html'])
    assert out['html'].startswith('<!doctype html>') and 'charset="utf-8"' in out['html'] and "default-src 'none'" in out['html']
    assert not {'script', 'img', 'link', 'iframe', 'object', 'form', 'input', 'button', 'a'} & set(page.tags)
    assert not [a for a in page.attrs if a[1].startswith('on') or a[1] in ('href', 'src', 'srcset', 'action', 'id', 'tabindex') or 'url(' in a[2].lower()]
    # Typed text is text: the markup-looking name reads back exactly, and only as text.
    assert MARKUP in page.text and '<script>alert' not in out['html'] and '<img' not in out['html']
    assert {'table', 'caption', 'thead', 'tbody', 'h1'} <= set(page.tags)
    scopes = {(t, v) for t, k, v in page.attrs if k == 'scope'}
    assert ('th', 'col') in scopes and ('th', 'row') in scopes
    assert '<bdi' in out['html']


def test_long_words_get_places_to_break_and_ordinary_names_stay_whole(client_modules):
    out = run(client_modules, 'const n = t => { const e = document.createElement("p"); e.append(...r.breakable(t)); return [e.textContent, e.querySelectorAll("wbr").length]; };'
              'return input.map(n);', [UNBROKEN, LONG_NAME, 'Alex Kim', '́'.join('abcdefghijklmnopqrstuvwxyz')])
    assert [t for t, _ in out[:3]] == [UNBROKEN, LONG_NAME, 'Alex Kim']
    # A hyphenated name breaks at its own hyphens: only the one long word is given places.
    assert out[0][1] >= 5 and out[1][1] == out[2][1] == 0
    assert out[3][0] == '́'.join('abcdefghijklmnopqrstuvwxyz')  # no accent is ever parted from its letter


def test_csv_holds_the_chosen_rows_columns_and_fields_and_no_formula(client_modules):
    who = people(18)
    period = days('2026-12-07', 7)
    data = schedule([session(i, period[i % 7], [p], kind=i % 2) for i, p in enumerate(who)], who, period)
    code = ('const l = layout("people", {group_by: "none", columns: "weekday", properties: [{key: "duty", on: true}, {key: "time", on: true}, {key: "code", on: false}, {key: "open", on: false}]});'
            'const m = x.buildLayout(input.data, l);return x.layoutRows(m, r.markWords);')
    rows = run(client_modules, code, {'data': data})
    assert rows[0] == ['Person', 'Monday 7 Dec', 'Tuesday 8 Dec', 'Wednesday 9 Dec', 'Thursday 10 Dec', 'Friday 11 Dec', 'Saturday 12 Dec', 'Sunday 13 Dec', 'Hours']
    first = next(r for r in rows if r[0] == 'A')
    assert first[1] == 'Duty 0 · 08:00–16:00' and first[2:8] == [''] * 6 and first[8] == '8'
    # Through the one CSV writer, what a spreadsheet would run stays text (schedule_export.ts csvCell).
    text = run(client_modules, 'return csvText(input);', rows, csvText='schedule_export')
    cells = [c for row in csv.reader(io.StringIO(text)) for c in row]
    assert not [c for c in cells if re.match(r'[=+\-@\t\r]', c)]
    assert "'=HYPERLINK(\"http://example.invalid\",\"x\")" in cells and "'+44 Test" in cells and "'-Dash Person" in cells and "'@handle person" in cells



@pytest.mark.parametrize('length', [7, 14])
def test_a_weekday_heading_says_its_date_only_when_it_has_one(client_modules, length):
    who, period = people(4), days('2026-12-07', length)
    ids = list(who)
    data = schedule([session(i, d, [ids[i % 4]]) for i, d in enumerate(period)], who, period)
    code = ('const m = x.buildLayout(input, layout("services", {rows: "location", columns: "weekday"}));'
            'return [m.columns[0].sub, m.groups.flatMap(g => g.lines.flatMap(n => [...n.cells.values()].flat())).map(i => i.facts.filter(f => f.key === "date").length)];')
    sub, dates = run(client_modules, code, data)
    # Two Mondays: each card says which. One: the heading does, once.
    assert (sub, dates) == (('7 Dec', [0] * 7) if length == 7 else ('', [1] * 14))



@pytest.mark.parametrize('zone,at,said', [
    ('Asia/Riyadh', '2026-12-31T21:30:00Z', '1 Jan 2027 00:30'),  # past midnight, and into the year, where the department is
    ('Asia/Riyadh', '2026-12-31T20:59:00Z', '31 Dec 2026 23:59'),
    ('America/New_York', '2026-07-01T03:30:00Z', '30 Jun 2026 23:30'),
    ('Europe/London', '2026-10-25T00:30:00Z', '25 Oct 2026 01:30')])  # still summer time there
@pytest.mark.parametrize('viewer', ['Pacific/Auckland', 'America/Los_Angeles', 'UTC'])
def test_a_sheet_is_stamped_on_the_departments_clock_wherever_it_is_printed(client_modules, viewer, zone, at, said):
    code = ('process.env.TZ = input.viewer; const Real = Date;'
            'globalThis.Date = class extends Real { constructor(...a) { a.length ? super(...a) : super(input.at); } static now() { return Real.parse(input.at); } };'
            'setWeekStart(0, input.zone); return [stamp(), new Real(input.at).getTimezoneOffset()];')
    printed, offset = run(client_modules, code, {'viewer': viewer, 'zone': zone, 'at': at}, stamp='schedule_export', setWeekStart='dom')
    assert printed == said and (offset != 0) == (viewer != 'UTC')


# ---- Coverage bars ----
BARS = ('const m = x.buildLayout(input.data, layout("bars", input.next));return {columns: x.barColumns(m, m.columns).map(c => [c.key, !!c.tail]),'
        'groups: m.groups.map(g => [g.name, g.cover && g.cover.map(c => x.coverWords(c)), g.lines.map(n => [n.name, n.lanes, n.bars.map(b => [b.item.id, b.day, +b.left.toFixed(4), +b.width.toFixed(4), b.lane])])])};')


def test_an_overnight_duty_is_one_bar_across_midnight_with_a_day_to_end_in(client_modules):
    who = people(20)
    period = days('2026-12-07', 2)
    data = schedule([session(1, period[0], ['p018'], '20:00', 12), session(2, period[1], ['p018'], '20:00', 12)], who, period)
    out = run(client_modules, BARS, {'data': data, 'next': {}})
    (_, _, lines), = out['groups']
    assert lines == [['Person 018 Sample', 1, [['s1', '2026-12-07', .8333, .5, 0], ['s2', '2026-12-08', .8333, .5, 0]]]]
    # The last night ends on a day of its own, marked as only the end of a duty: never cut at the edge.
    assert out['columns'] == [['2026-12-07', False], ['2026-12-08', False], ['2026-12-09', True]]


@pytest.mark.parametrize('zone,day,start,hours,left,width', [
    ('Europe/London', '2026-03-28', '20:00', 11, .8333, .5),   # the clocks go forward: 20:00 to 08:00 is 11 hours
    ('Europe/London', '2026-10-24', '20:00', 13, .8333, .5),   # and back: 13 hours, under 20:00 to 08:00 all the same
    ('Africa/Cairo', '2026-04-23', '20:00', 11, .8333, .5),    # midnight itself is skipped
    ('Asia/Kathmandu', '2026-12-07', '06:00', 6, .25, .25),
])
def test_bars_start_and_end_where_the_clock_says_when_it_changes(client_modules, zone, day, start, hours, left, width):
    data = schedule([session(1, day, ['p000'], start, hours, zone)], people(1), days(day, 2), zone)
    (_, _, lines), = run(client_modules, BARS, {'data': data, 'next': {}})['groups']
    assert lines[0][2][0][2:4] == [left, width]
    # The hours are the hours worked, whatever the clocks did.
    assert [r[-1] for r in draw(client_modules, data, 'people', group_by='none', coverage=False)['rows']] == ['Hours', str(hours)]


def test_overlapping_duties_stack_and_duties_end_to_end_share_a_line(client_modules):
    who = people(20)
    period = days('2026-12-07', 1)
    data = schedule([session(1, period[0], ['p018'], '08:00', 4), session(2, period[0], ['p018'], '12:00', 4), session(3, period[0], ['p018'], '10:00', 4)], who, period)
    (_, _, lines), = run(client_modules, BARS, {'data': data, 'next': {}})['groups']
    assert lines[0][1] == 2 and {b[0]: b[4] for b in lines[0][2]} == {'s1': 0, 's2': 0, 's3': 1}


def test_bars_group_by_their_coverage_with_proven_cover_only(client_modules):
    who = people(20)
    period = days('2026-12-07', 2)
    data = schedule([session(1, period[0], ['p018', 'p019'], service=0), session(2, period[0], ['p018'], '18:00', 4, service=1, cover='short'),
                     session(3, period[1], ['p019'], service=1, cover='unknown')], who, period)
    groups = run(client_modules, BARS, {'data': data, 'next': {'group_by': 'service'}})['groups']
    # Filled of needed as the check says; a session it did not judge is "?", never a guess from who is on it.
    assert [(g[0], g[1]) for g in groups] == [('Service 0', ['2/2', '']), ('Service 1', ['1/3', '?'])]
    # A person covering two services is under each with that service's duties alone, so no duty is drawn twice.
    assert [[(n[0], [b[0] for b in n[2]]) for n in g[2]] for g in groups] == [
        [('Person 018 Sample', ['s1']), ('Person 019 Sample', ['s1'])],
        [('Open places', ['s2']), ('Person 018 Sample', ['s2']), ('Person 019 Sample', ['s3'])]]
    for off in ({'coverage': False}, None):
        shown = run(client_modules, BARS, {'data': {**data, **({'tallies': False} if off is None else {})}, 'next': {'group_by': 'service', **(off or {})}})['groups']
        assert all(g[1] is None for g in shown)  # switched off, or a role whose Schedule shows no staffing numbers
    assert all(g[1] is None for g in run(client_modules, BARS, {'data': {**data, 'checked': False}, 'next': {'group_by': 'service'}})['groups'])


# What the sheet itself shows: [[name, hours], [[letters and words, days it spans, its lane, the lanes, night?, open?, sessions], ...]] a row.
SHEET = ("""const l = layout("bars", input.next), m = x.buildLayout(input.data, l), d = r.renderLayout(m), span = n => +n.style.getPropertyValue("--span");
    const kind = n => ["xl-night", "xl-gap", "xl-off"].filter(c => n.classList.contains(c)).join(" ");
    const bars = n => n.querySelectorAll(".xl-bar").map(b => [b.textContent, span(b), +b.style.getPropertyValue("--lane"), +b.style.getPropertyValue("--share"), kind(b), b.dataset.shift.split(" ")]);
    const rows = d.root.querySelectorAll(".xl-row").filter(n => !n.classList.contains("xl-cover-row"));
    return {rows: rows.map(n => [n.querySelector(".xl-head").textContent, bars(n)]), groups: d.root.querySelectorAll(".xl-group-name").map(n => n.textContent), key: d.legend.textContent,
        tips: d.root.querySelectorAll(".xl-bar").map(n => [n.getAttribute("title"), n.getAttribute("aria-label")]), days: m.dayBars, drawn: d.drawn.size, total: m.total,
        colours: [...new Set(d.root.querySelectorAll(".xl-bar").filter(n => /duty-/.test(n.className)).map(n => n.className.match(/duty-(\\w+)/)[1] + " " + n.querySelector(".xl-letter")?.textContent))],
        band: (d.root.querySelector(".xl-cover-row")?.querySelectorAll(".xl-band") || []).map(n => n.textContent || n.children[0]?.getAttribute("aria-label") || "")};""").replace('\\\\', '\\')


def sheet(client_modules, sessions, who, period, **next_):
    return run(client_modules, SHEET, {'data': schedule(sessions, who, period), 'next': next_})


def test_a_month_has_each_person_once_and_joins_days_of_one_coverage_into_a_bar(client_modules):
    """Neighbouring days of one coverage are one bar, "×3"; another coverage, a night or a day off starts a new one."""
    who, period = people(20), days('2026-12-07', 14)
    at = lambda i, d, service=0, **more: session(i, period[d], ['p018'], service=service, **more)
    night = {'start': '20:00', 'hours': 12}
    out = sheet(client_modules, [at(0, 0), at(1, 1), at(2, 2), at(3, 3, 1), at(4, 5), at(5, 7, **night), at(6, 8, **night), at(7, 10, **night), at(8, 11)], who, period)
    assert out['days'] and out['groups'] == [] and [n for n, _ in out['rows']] == ['Person 018 Sample']
    bars = out['rows'][0][1]
    assert [(b[0][:4], b[4], b[5]) for b in bars] == [
        ('V0×3', '', ['s0', 's1', 's2']), ('V1', '', ['s3']), ('V0', '', ['s4']), ('V0×2', 'xl-night', ['s5', 's6']), ('V0', 'xl-night', ['s7']), ('V0', '', ['s8'])]
    # A bar fills its days. A night runs on into the next one, unless that day has a duty of its own.
    assert [b[1] for b in bars[:3]] == [3, 1, 1] and 2 < bars[3][1] < 3 and bars[4][1] == 1
    assert out['drawn'] == out['total'] == 9
    for words in ('Bars show days, not hours', 'Overnight', 'Days in a row'):
        assert words in out['key']
    # The tip, and a screen reader, have what the bar has no room for, of the fields that are on.
    assert out['tips'][0] == ['Service 0 · Mon 7 Dec – Wed 9 Dec'] * 2
    out = sheet(client_modules, [at(0, 0), at(1, 1)], who, period, properties=[{'key': 'duty', 'on': True}, {'key': 'time', 'on': True}])
    assert out['tips'][0] == ['Service 0 · Duty 0 · 08:00–16:00 · Mon 7 Dec – Tue 8 Dec'] * 2


@pytest.mark.parametrize('other', [{'location': 1}, {'kind': 1}, {'start': '09:00'}, {'hours': 9.0}, {'service': 1}, {'who': {'overtime': True}}, {'who': {'team_lead': True}}, {}], ids=lambda o: ' '.join(o) or 'nothing')
def test_days_join_only_where_a_sheet_could_say_the_same_of_each(client_modules, other):
    """A joined bar, or a cell across days, hides no other place, duty, service, time or mark, whether or not that field is on."""
    who, period = people(20), days('2026-12-07', 14)
    more = {k: v for k, v in other.items() if k != 'who'}
    data = [session(0, period[0], ['p018']), session(1, period[1], [{'person_id': 'p018', 'dims': {'rank': ['Rank 0'], 'programme': [], 'tag': []}, **other.get('who', {})}], **more), session(2, period[2], ['p018'])]
    ((_, bars),) = sheet(client_modules, data, who, period)['rows']
    assert [b[5] for b in bars] == ([['s0'], ['s1'], ['s2']] if other else [['s0', 's1', 's2']])
    spans = run(client_modules, 'return r.renderLayout(x.buildLayout(input, layout("people", {group_by: "none"}))).root.querySelectorAll(".xl-cell").filter(n => n.querySelector(".xl-item")).length;', schedule(data, who, period))
    assert spans == (3 if other else 1)


def test_open_places_join_over_days_only_where_they_are_the_same_ones(client_modules):
    who, period = people(20), days('2026-12-07', 14)
    data = [session(i, period[i], [], cover='short', location=int(i == 2)) for i in range(4)]
    ((name, bars), *_) = sheet(client_modules, data, who, period)['rows']
    assert name == 'Open places' and [b[5] for b in bars] == [['s0', 's1'], ['s2'], ['s3']]


def test_a_bar_over_the_edge_of_a_page_is_in_two_parts_with_every_session(client_modules):
    period = days('2026-12-07', 14)
    data = schedule([session(i, d, ['p018']) for i, d in enumerate(period)], people(20), period)
    out = run(client_modules, """const m = x.buildLayout(input, layout("bars")), keys = m.columns.map(c => c.key);
        return [keys.slice(0, 7), keys.slice(7)].map(k => r.renderLayout(m, k)).map(d => d.root.querySelectorAll(".xl-bar").map(n => [n.style.getPropertyValue("--span"), n.dataset.shift.split(" ").length]));""", data)
    assert out == [[['7', 7]], [['7', 7]]]


@pytest.mark.parametrize('length,by_day', [(1, False), (7, False), (8, False), (9, True), (31, True)])
def test_a_bar_shows_hours_in_a_week_and_days_beyond_it(client_modules, length, by_day):
    period = days('2026-12-01', length)
    out = sheet(client_modules, [session(i, d, ['p018']) for i, d in enumerate(period)], people(20), period)
    assert out['days'] is by_day and ('Bars show days, not hours' in out['key']) is by_day
    assert [b[1] for b in out['rows'][0][1]] == ([length] if by_day else [.3333] * length)
    assert out['drawn'] == length


@pytest.mark.parametrize('hours,spans', [(12, 1.5), (24, 1.5), (48, 2.5), (62, 2.5)])
def test_a_duty_of_more_than_a_day_covers_its_days(client_modules, hours, spans):
    """From 20:00 (or 08:00): on into the next morning, or over the whole days between and into the last, where they are free. How far
    into it is half a day whenever it ends: a bar by day says nothing of the clock."""
    who, period = people(20), days('2026-12-07', 10)
    start = '20:00' if hours == 12 else '08:00'
    out = sheet(client_modules, [session(0, period[0], ['p018'], start, hours), session(1, period[3], ['p018'])], who, period)
    assert [round(b[1], 4) for b in out['rows'][0][1]] == [spans, 1]


def test_two_duties_of_one_day_share_its_height(client_modules):
    who, period = people(20), days('2026-12-07', 10)
    out = sheet(client_modules, [session(0, period[0], ['p018']), session(1, period[1], ['p018']), session(2, period[1], ['p018'], '17:00', 4, service=1)], who, period)
    bars = {tuple(b[5]): b[1:4] for b in out['rows'][0][1]}
    assert bars == {('s0',): [1, 0, 1], ('s1',): [1, 0, 2], ('s2',): [1, 1, 2]}


def test_open_places_come_first_and_the_band_has_a_number_only_where_one_is_open(client_modules):
    who, period = people(20), days('2026-12-07', 10)
    out = sheet(client_modules, [session(0, period[0], ['p018']), session(1, period[1], ['p019'], cover='short'), session(2, period[2], ['p018'], cover='unknown')], who, period)
    assert [n for n, _ in out['rows']] == ['Open places', 'Person 018 Sample', 'Person 019 Sample']
    (_, (gap,)), *_ = out['rows']
    assert gap[4] == 'xl-gap' and gap[5] == ['s1'] and '2' in gap[0]
    assert out['band'][:4] == ['1 of 1 places filled', '2', '?', '']
    for words in ('Open places', 'Places open that day', 'All places filled', 'Cover not known'):
        assert words in out['key']
    # A role whose Schedule shows no staffing numbers gets no band.
    hidden = run(client_modules, SHEET, {'data': schedule([session(0, period[0], ['p018'])], who, period, tallies=False), 'next': {}})
    assert hidden['band'] == [] and 'places' not in hidden['key'].lower()


@pytest.mark.parametrize('coverage', ['type', 'service', 'location'])
def test_no_two_coverages_share_a_colour_or_letters(client_modules, coverage):
    """Ten of one hue on the Schedule: on this sheet each has its own, and its own two letters whatever they are called."""
    who, period = people(20), days('2026-12-01', 20)
    names = ['Imaging', 'Imaging list', 'Immunology', 'Medicine', 'Medical day unit', 'Emergency', 'EM', '山田', '7', 'General Medicine']
    data = [session(i, d, ['p018'], kind=i % 10, service=i % 10, location=i % 10) for i, d in enumerate(period)]
    for i, x in enumerate(data):
        x['hues'] = dict.fromkeys(x['hues'], 'teal'); x['codes'] = dict.fromkeys(x['codes'], '' if i % 2 else 'LONG'); x['type_code'] = ''
        x.update({'type_name': names[i % 10], 'service_name': names[i % 10], 'location_name': names[i % 10]})
    out = sheet(client_modules, data, who, period, colour_by=coverage)
    hues, letters = zip(*(c.split(' ') for c in out['colours']))
    assert len(out['colours']) == len(set(hues)) == len(set(letters)) == 10 and all(1 <= len(x) <= 2 for x in letters)
    assert 'slate' not in hues and all(n in out['key'] for n in names)


def test_more_coverages_than_colours_share_them_evenly(client_modules):
    who, period = people(20), days('2026-12-01', 26)
    data = [session(i, d, ['p018'], service=i % 13) for i, d in enumerate(period)]
    for x in data:
        x['hues'] = dict.fromkeys(x['hues'], 'indigo')
    out = sheet(client_modules, data, who, period)
    hues = [c.split(' ')[0] for c in out['colours']]
    assert len(hues) == 13 and len(set(hues)) == 10 and max(hues.count(h) for h in hues) == 2
    assert len({c.split(' ')[1] for c in out['colours']}) == 13  # the letters always tell them apart


@pytest.mark.parametrize('team,groups', [('rank', ['Rank 0', 'Rank 1']), ('programme', ['Clinic', 'Clinic + Theatre']), ('tag', ['Clinic', 'Clinic + Theatre'])])
def test_people_group_by_their_team_each_still_once(client_modules, team, groups):
    who, period = people(20), days('2026-12-07', 10)
    on = lambda p, *names: {'person_id': p, 'dims': {'rank': [f'Rank {len(names) - 1}'], 'programme': list(names), 'tag': list(names)}}
    out = sheet(client_modules, [session(0, period[0], [on('p018', 'Clinic')]), session(1, period[3], [on('p018', 'Clinic'), on('p019', 'Clinic', 'Theatre')])], who, period, group_by=team)
    assert out['groups'] == groups and [n for n, _ in out['rows']] == ['Person 018 Sample', 'Person 019 Sample']


def test_the_names_column_of_bars_holds_its_longest_word(client_modules):
    data = schedule([session(0, '2026-12-07', ['p018'], service_name='Neurogastroenterology and long-term follow-up')], people(20), days('2026-12-07', 10))
    wide = run(client_modules, 'const root = r.renderLayout(x.buildLayout(input, layout("bars", {group_by: "service"}))).root, n = root.matches("table") ? root : root.querySelector("table");'
                               'return ["--head", "--head-phone"].map(k => parseFloat(n.style.getPropertyValue(k)));', data)
    assert wide[0] >= 21 * 8 and wide[1] >= 21 * 8  # about eight pixels a letter


@pytest.mark.parametrize('count,sessions', [(44, 222), (150, 1100)])
def test_a_month_of_bars_has_one_row_a_person_and_every_session(client_modules, count, sessions):
    data = busy(count, sessions)
    out = run(client_modules, SHEET, {'data': data, 'next': {}})
    names = [n for n, _ in out['rows']]
    assert len(names) == len(set(names)) == count + 1 and names[0] == 'Open places'
    assert out['drawn'] == out['total'] == sessions
    for _, bars in out['rows']:
        assert all(b[2] < b[3] for b in bars)


@pytest.mark.parametrize('coverage', s.PRINT_COVERAGE_KEYS)
@pytest.mark.parametrize('group', ['same', 'rank', 'none'])
def test_every_bar_is_named_without_its_colour(client_modules, coverage, group):
    """A bar's colour is always also said: by its group, or by the letters inside it that the key names."""
    out = draw(client_modules, department(12, length=3), 'bars', colour_by=coverage, group_by=coverage if group == 'same' else group,
               properties=[{'key': 'code', 'on': False}, {'key': 'open', 'on': False}])
    code = {'type': 'D', 'service': 'V', 'location': 'R'}[coverage]
    name = {'type': 'Duty 0', 'service': 'Service 0', 'location': 'Room 0'}[coverage]
    # Its group's own heading names a colour once; without one, the key does.
    assert name in (out['text'] if group == 'same' else out['key'])
    assert (f'{code}0' in out['text']) is (group != 'same')


def test_published_and_closed_bars_say_the_same_letters_as_the_rest(client_modules):
    """Grey alone says a bar is read-only; the letters mean one thing on every bar, and follow the coverage chosen."""
    who, period = people(20), days('2026-12-01', 10)
    data = [session(0, period[0], ['p018'], context=True), session(1, period[2], ['p018'], service=1, kind=1), session(2, period[4], ['p018'], closed=True, service=1, kind=1)]
    for coverage, letters in (('service', 'V'), ('type', 'D'), ('location', 'R')):
        out = sheet(client_modules, data, who, period, colour_by=coverage)
        assert [b[0] for _, bars in out['rows'] for b in bars] == [letters + n for n in (('0', '0', '0') if coverage == 'location' else ('0', '1', '1'))]
        assert 'Published, read-only' in out['key'] and 'Closed session' in out['key'] and letters + '0' in out['key']


def test_two_duty_types_with_one_code_are_numbered_and_both_named_in_the_key(client_modules):
    data = schedule([session(1, '2026-12-07', ['p018'], kind=1, type_name='Theatre list A'), session(2, '2026-12-07', ['p019'], kind=2, type_name='Theatre list B')], people(20), ['2026-12-07'])
    for x in data['sessions']:
        x['type_code'] = 'JTL'
    # Off until chosen: with the coverage's own letters in each bar, a sheet has one kind of code.
    plain = draw(client_modules, data, 'bars')
    assert 'JTL' not in plain['key'] + plain['text'] and 'V0Service 0' in plain['key']
    out = draw(client_modules, data, 'bars', properties=[{'key': 'code', 'on': True}])
    assert 'JTL-1Theatre list A' in out['key'] and 'JTL-2Theatre list B' in out['key'] and 'JTL-1' in out['text'] and 'JTL-2' in out['text']


def test_a_page_leaves_room_for_its_own_key_not_for_every_key(client_modules):
    """Pages of 10 rows at most, a key of one line per kind on the page: the footer grows only to the fullest page's key."""
    out = run(client_modules, """
        const kinds = input, planned = foot => { const per = Math.max(1, Math.floor((100 - foot) / 10)), pages = []; for (let i = 0; i < kinds.length; i += per) pages.push(kinds.slice(i, i + per)); return pages; };
        const needs = page => 10 * new Set(page).size;
        const few = fitFooter(10, 90, planned, needs), all = fitFooter(10, 90, planned, page => 90), none = fitFooter(10, 90, () => [[]], needs);
        return [few.foot, few.pages.length, few.pages.every(p => needs(p) <= few.foot), all.foot, none.foot];""", [n // 6 for n in range(60)], fitFooter='schedule_export')
    assert out == [20, 8, True, 90, 10]


# ---- Closed, cancelled, open and unstaffed sessions ----
def test_the_masthead_counts_what_is_drawn_and_places_only_where_the_check_speaks_for_all(client_modules):
    who, period = people(20), days('2026-12-07', 2)
    known = [session(1, period[0], ['p018', 'p019']), session(2, period[1], ['p018'], cover='short')]
    facts = 'return x.sheetFacts(x.buildLayout(input.data, layout("services", input.next)));'
    say = lambda sessions, **extra: run(client_modules, facts, {'data': schedule(sessions, who, period, **extra), 'next': {}})
    assert say(known) == '2 sessions · 2 people · 3 of 5 places filled · 2 open'
    # Someone too many on one day does not fill the place that is open on another.
    full = {**known[0], 'cover': {'required': 1, 'available': 4, 'open': 0}}
    assert say([full, known[1]]) == '2 sessions · 2 people · 2 of 4 places filled · 2 open · 3 more than needed'
    # One session the check has not judged, no check at all, or a role with no staffing numbers: no total is claimed.
    for unproven in (say([*known, session(3, period[1], ['p019'], cover='unknown')]), say(known, checked=False), say(known, tallies=False)):
        assert 'places' not in unproven and unproven.endswith('2 people')
    assert say([]) == ''


@pytest.mark.parametrize('key,title', [('services', 'Services by day'), ('days', 'Daily rota'), ('calendar', 'Calendar'), ('people', 'People by day')])
def test_a_sheet_is_titled_as_the_one_picked(client_modules, key, title):
    assert draw(client_modules, department(12, length=7), key)['title'] == title


@pytest.mark.parametrize('key', ['days', 'calendar'])
def test_compact_cells_run_each_session_on_by_its_code_and_the_key_names_every_code(client_modules, key):
    out = draw(client_modules, department(47, length=14), key, 'return {...out, html: "", codes: [...new Set(d.root.querySelectorAll(".xl-code").map(n => n.textContent))], items: d.root.querySelectorAll(".xl-item").length};')
    assert set(out['codes']) == {'D0', 'D1', 'D2'} and out['items'] == out['drawn'] == out['total']
    assert all(c in out['key'] for c in out['codes']) and LONG_SESSION in out['key'] and LONG_SESSION not in out['text']
    assert out['columns'] == (3 if key == 'days' else 7)
    # The words come back with one switch.
    full = draw(client_modules, department(47, length=14), key, compact=False)
    assert full['drawn'] == full['total']


@pytest.mark.parametrize('key', ['calendar', 'people'])
def test_a_compact_cell_says_its_time_when_the_key_cannot(client_modules, key):
    """One time for a code: the key says it. Two: each cell says its own, and the data always does."""
    who, period = people(20), days('2026-12-07', 2)
    code = 'const l = layout("' + key + '", {compact: true}), d = r.renderLayout(x.buildLayout(input, l));return [d.root.textContent, d.legend.textContent, layoutCsv([{schedule: input, layout: l}], ["status"])];'
    same = [session(1, period[0], ['p018']), session(2, period[1], ['p019'])]
    cells, legend, data = run(client_modules, code, schedule(same, who, period), layoutCsv='schedule_export')
    assert '08:00' not in cells and '08:00–16:00' in legend and '08:00–16:00' in data
    cells, legend, data = run(client_modules, code, schedule([*same, session(3, period[1], ['p018'], '12:00', 4)], who, period), layoutCsv='schedule_export')
    assert '08:00–16:00' in cells and '12:00–16:00' in cells and '08:00' not in legend and '12:00–16:00' in data


def test_days_in_a_row_that_say_the_same_are_said_once_and_counted(client_modules):
    """The same person, duty and time on neighbouring days is one cell across them, "×4", and still every session. A change of
    person, time or mark, a gap, or the weekend starts anew, and the CSV has one full value a day."""
    who, period = people(20), days('2026-12-07', 7)  # Monday to Sunday
    same = [session(i, d, ['p018']) for i, d in enumerate(period)]
    code = ('const l = layout("' '%s' '", input.next), m = x.buildLayout(input.data, l), d = r.renderLayout(m);'
            'return {cells: d.root.querySelectorAll(".xl-cell").filter(n => n.querySelector(".xl-item")).map(n => [Number(n.colSpan || n.getAttribute("colspan") || 1), n.dataset.h, n.textContent]), drawn: d.drawn.size, key: d.legend.textContent, rows: x.layoutRows(m, r.markWords)};')
    out = run(client_modules, code % 'services', {'data': schedule(same, who, period), 'next': {}})
    assert [(n, h) for n, h, _ in out['cells']] == [(5, 'Mon 7 Dec – Fri 11 Dec'), (2, 'Sat 12 Dec – Sun 13 Dec')]
    assert '×5' in out['cells'][0][2] and out['drawn'] == 7 and 'The same each day it spans' in out['key']
    row = next(r for r in out['rows'] if 'Duty 0' in r)
    assert row[-7:] == ['Person 018 Sample'] * 7
    # Another person on Tuesday, a later start on Wednesday, no one on Thursday.
    mixed = [same[0], session(1, period[1], ['p019']), session(2, period[2], ['p018'], '09:00', 7), same[4]]
    out = run(client_modules, code % 'people', {'data': schedule(mixed, who, period), 'next': {}})
    assert all(n == 1 for n, _, _ in out['cells']) and out['drawn'] == 4 and '×' not in out['key']


def test_a_full_day_is_a_tick_and_a_short_one_keeps_its_numbers(client_modules):
    who, period = people(20), days('2026-12-07', 3)
    data = schedule([session(1, period[0], ['p018', 'p019']), session(2, period[1], ['p018'], cover='short'), session(3, period[2], ['p018'], cover='unknown')], who, period)
    cells = run(client_modules, 'const d = r.renderLayout(x.buildLayout(input, layout("services", {})));return [d.root.querySelectorAll(".xl-cover").map(n => n.textContent), d.legend.textContent];', data)
    assert cells[0][0] == '✓2 of 2 places filled' and cells[0][1].startswith('1/3') and cells[0][2] == '?'
    assert 'All places filled' in cells[1] and 'Places filled / needed' in cells[1] and 'Cover not known' in cells[1]


def test_closed_sessions_are_drawn_or_counted_and_unstaffed_ones_always_show(client_modules):
    who = people(20)
    period = days('2026-12-07', 2)
    data = schedule([session(1, period[0], ['p018']), session(2, period[0], ['p019'], closed=True), session(3, period[1], [], cover='short'), session(4, period[1], [], cover='unknown')], who, period)
    for key in LAYOUTS:
        shown = draw(client_modules, data, key)
        assert (shown['drawn'], shown['hidden'], shown['note']) == (4, 0, ''), key
        less = draw(client_modules, data, key, closed=False)
        assert (less['drawn'], less['hidden'], less['note']) == (3, 1, ''), key
        assert 'losed' not in Page(less['html']).text and 'losed' not in json.dumps(less['rows'])  # said in the dialog alone
    assert 'No one assigned' in draw(client_modules, data, 'people')['text'] and 'Open places' in draw(client_modules, data, 'people')['text']
    partial = draw(client_modules, {**data, 'people_partial': True}, 'services')
    assert 'No one assigned' not in partial['text'] and 'People not shown' in partial['text']


def test_a_long_key_follows_the_table_in_the_file(client_modules):
    who = people(20)
    few, many = ([session(n, '2026-12-07', ['p018'], kind=n) for n in range(size)] for size in (3, 30))
    for sessions, leads in ((few, True), (many, False)):
        html = draw(client_modules, schedule(sessions, who, ['2026-12-07']), 'people')['html']
        assert (html.index('class="view-legend"') < html.index('<table')) is leads


@pytest.mark.parametrize('key', LAYOUTS)
def test_an_empty_range_says_so(client_modules, key):
    out = draw(client_modules, schedule([], {}, days('2026-12-07', 7)), key)
    assert 'No sessions on these days.' in out['text'] and out['total'] == out['drawn'] == 0


def test_sessions_that_run_in_from_the_day_before_are_counted(client_modules):
    who = people(1)
    out = draw(client_modules, schedule([session(1, '2026-12-07', ['p000'])], who, ['2026-12-07'], earlier=2), 'bars')
    assert out['note'] == '2 sessions of the day before run on into the first day and are not drawn.'


# ---- Names ----
def test_two_people_with_one_name_are_told_apart_and_codes_are_named_in_the_key(client_modules):
    who = people(18)
    data = schedule([session(1, '2026-12-07', ['p016']), session(2, '2026-12-07', ['p017'])], who, ['2026-12-07'])
    out = draw(client_modules, data, 'people', group_by='none', coverage=False)
    assert [r[0] for r in out['rows'][1:]] == ['Alex Kim (S16)', 'Alex Kim (S17)']
    short = draw(client_modules, data, 'people', group_by='none', coverage=False, label={'parts': ['code']})
    assert [r[0] for r in short['rows'][1:]] == ['S16', 'S17'] and short['key'].count('Alex Kim') == 2


@pytest.mark.parametrize('key', LAYOUTS)
def test_someone_whose_record_is_gone_is_named_as_on_the_screen_never_by_an_id(client_modules, key):
    """A draft keeps a person who was ended or deactivated since. The page, the web page and the data say what the screen
    says, two of them told apart, under every kind of label, as someone assigned, supervised by or proposed."""
    who = people(19)
    on = ['p018', {'person_id': 'gone-1', 'participation': 'supervisor', 'team_lead': True}, {'person_id': 'gone-2', 'participation': 'trainee', 'supervisor_person_id': 'gone-1'}]
    data = schedule([session(1, '2026-12-07', on), session(2, '2026-12-08', ['p018'], proposed_additions=[{'person_id': 'gone-2'}])], who, days('2026-12-07', 7))
    for parts in (None, ['full'], ['short'], ['code'], ['full', 'level']):
        out = draw(client_modules, data, key, **({'label': {'parts': parts, 'honorific': 'none'}} if parts else {}))
        assert 'gone-' not in json.dumps(out), parts
        for name in ('Unavailable record (1)', 'Unavailable record (2)'):
            assert name in out['text'] and name in out['html'] and name in json.dumps(out['rows']), (parts, name)
    one = draw(client_modules, schedule([session(1, '2026-12-07', ['gone-1'])], who, ['2026-12-07']), key)
    assert 'Unavailable record' in one['text'] and 'Unavailable record (' not in one['html'] and 'gone-' not in json.dumps(one)


@pytest.mark.parametrize('key', LAYOUTS)
@pytest.mark.parametrize('a, b, names', [('gone-1', 'gone-2', ('Unavailable record (1)', 'Unavailable record (2)')), ('p016', 'p017', ('Alex Kim (S16)', 'Alex Kim (S17)'))])
def test_an_export_in_parts_tells_people_apart_once_over_all_of_them(client_modules, key, a, b, names):
    """A page for each week: the first week has one of two leavers, or of two people of one name, the second the other, the
    third both. The same words are never two people, and a record that came with one week only serves the others."""
    who, starts = people(19), ('2026-12-07', '2026-12-14', '2026-12-21')
    parts = [schedule([session(n * 10 + i, start, [p]) for i, p in enumerate(on)], {k: who[k] for k in held}, days(start, 7))
             for n, (start, on, held) in enumerate(zip(starts, ([a, 'p018'], [b, 'p018'], [a, b]), (['p018', 'p016'], ['p017'], ['p002'])))]
    shown = run(client_modules, f"""const l = layout({json.dumps(key)}, {{}});
        return nameOnce(input.map(schedule => ({{schedule}}))).map(({{schedule: data}}) => [r.renderLayout(x.buildLayout(data, l)).root.textContent, JSON.stringify(x.layoutRows(x.buildLayout(data, x.csvForm(l)), r.markWords))]);""",
                parts, nameOnce='schedule_print')
    for out in zip(*shown):
        assert [[n in part for n in names] for part in out] == [[True, False], [False, True], [True, True]]
        assert 'gone-' not in ''.join(out) and ('Unavailable' in ''.join(out)) == (a == 'gone-1') and 'Person 018' in out[1]


@pytest.mark.parametrize('key', ['services', 'people', 'bars', 'list'])
def test_a_reader_without_coverage_has_no_empty_column_for_places_filled(client_modules, key):
    """A shared layout may have the field on: for staff it is left out of the page, the web page and the data."""
    shown = [{'key': k, 'on': True} for k in ('time', 'places')]
    data = department(24, length=7)
    seen, without = (draw(client_modules, {**data, 'tallies': tallies}, key, properties=shown) for tallies in (True, False))
    assert re.search(r'places|Places filled', json.dumps(seen))
    assert not re.search(r'Places filled|\\d/\\d places', json.dumps(without))
    if key == 'list':
        assert 'Places filled' in seen['rows'][0] and len(without['rows'][0]) == len(seen['rows'][0]) - 1


def test_supervision_away_and_published_duties_keep_their_words(client_modules):
    who = people(20)
    on = [{'person_id': 'p018', 'participation': 'supervisor', 'team_lead': True}, {'person_id': 'p019', 'participation': 'trainee', 'supervisor_person_id': 'p018', 'absent': True}]
    data = schedule([session(1, '2026-12-07', on), session(2, '2026-12-07', ['p018'], '18:00', 2, context=True)], who, ['2026-12-07'])
    cells = [r[-1] for r in draw(client_modules, data, 'services', properties=[{'key': 'people', 'on': True}, {'key': 'time', 'on': False}])['rows'] if 'Person 018 Sample' in r[-1]]
    assert cells == ['Person 018 Sample (Team lead, Supervisor), Person 019 Sample (Trainee, absent)', 'Person 018 Sample · published']
    assert 'with Person 018 Sample' in draw(client_modules, data, 'people')['text']


def test_someone_reported_absent_is_never_said_to_be_there_nor_the_session_covered(client_modules):
    """A published rota keeps the check it was approved with. Someone who reported absent since is absent on every sheet, fills
    no place, and nobody works "with" them; the places are the screen's own count (coverOf). A reader the server tells
    nothing of the absence reads nothing of it."""
    def duty(i, day, who, **extra):
        at = {'start': f'2026-10-{day}T08:00:00Z', 'end': f'2026-10-{day}T16:00:00Z'}
        return {'id': i, **at, 'assignment_type_id': 't', 'service_ids': ['v'], 'location_id': 'l', 'type_snapshot': {'name': 'Clinic', 'definition': {}},
                'participants': [{'id': i + p['person_id'], **at, **p} for p in who], **extra}
    team = [{'person_id': 'a', 'participation': 'supervisor'}, {'person_id': 'b', 'participation': 'trainee', 'supervisor_person_id': 'a'}]
    def reported(i, p): return [{'person_id': p, 'assignment_id': i + p, 'request_id': 'r', 'status': 'submitted'}]
    rota = [duty('s1', '05', team, absence_reports=reported('s1', 'a')), duty('s2', '06', team), duty('s3', '07', [{'person_id': 'c'}], absence_reports=reported('s3', 'c'))]
    check = {'findings': [], 'coverage': [{'shift_id': i, 'status': 'covered', 'required': n, 'scheduled': n, 'available_eligible': n, 'places_needed': n, 'places_filled': n, 'places_open': 0}
                                          for i, n in (('s1', 2), ('s2', 2), ('s3', 1))]}
    got = run(client_modules, """
        const ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: [['a', 'Alpha'], ['b', 'Beta'], ['c', 'Gamma']].map(([id, n]) => ({id, display_name: n + ' Sample'})),
            services: [{id: 'v', name: 'Ward'}], locations: [{id: 'l', name: 'Room'}], assignment_types: [{id: 't', name: 'Clinic'}], categories: [], memberships: [], tags: [], tag_members: []}};
        const of = shifts => {
            const held = {workspace: {id: 'w', status: 'published', validation: input.check}, shifts}, screen = coverOf(held);
            const data = buildPrintData(ctx, {...held}, {mode: 'week', days: ['2026-10-05', '2026-10-06', '2026-10-07'], weekStart: 0, label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true});
            return {screen: shifts.map(s => screen.get(s.id)).map(c => [c.available, c.required, c.open]), paper: data.sessions.map(s => [s.cover.available, s.cover.required, s.open_known]),
                sheets: input.keys.map(k => { const l = layout(k, k === 'bars' ? {properties: [{key: 'supervisor', on: true}]} : {}), m = x.buildLayout(data, l), d = r.renderLayout(m), all = d.root.querySelectorAll('[aria-label]').map(n => n.getAttribute('aria-label'));
                    return {k, filled: m.filled, text: [d.root.textContent, ...all, ...x.layoutRows(x.buildLayout(data, x.csvForm(l)), r.markWords).map(z => z.join(' | '))],
                        bands: m.cover && m.cover.map(c => [c.have, c.need, c.open])}; })};
        };
        return [of(input.rota), of(input.rota.map(({absence_reports, ...s}) => s))];""", {'rota': rota, 'check': check, 'keys': LAYOUTS}, coverOf='planner_week', buildPrintData='schedule_print')
    told, untold = got
    assert told['screen'] == told['paper'] == [[1, 2, 1], [2, 2, 0], [0, 1, 1]]
    assert untold['screen'] == untold['paper'] == [[2, 2, 0], [2, 2, 0], [1, 1, 0]]
    for sheet in told['sheets']:
        assert sheet['bands'] in (None, [[1, 2, 1], [2, 2, 0], [0, 1, 1]]), sheet['k']
        assert (sheet['filled']['have'], sheet['filled']['need'], sheet['filled']['open']) == (3, 5, 2), sheet['k']
        said = '\n'.join(sheet['text'])
        if sheet['k'] == 'totals':  # duties as the Schedule's own Counts adds them: it says nobody is there
            continue
        assert 'absent' in said and 'away' not in said, sheet['k']
        # Gamma's one duty is reported: every mention of the name on it says absent (in People and bars, the row's name stands alone).
        if sheet['k'] not in ('people', 'bars'):
            assert not re.search(r'Gamma Sample(?!\s*\(?\s*absent)', said), sheet['k']
        else:
            pairs = re.findall(r'with Alpha Sample( \(absent\))?', said)
            assert pairs and '' in pairs and ' (absent)' in pairs, sheet['k']
    assert not any('absent' in t for sheet in untold['sheets'] for t in sheet['text'])


def test_a_trainee_without_a_supervisor_says_so_on_every_sheet(client_modules):
    """Three trainees: one supervised, one without a supervisor, one whose supervisor is absent. The check counts the missing
    supervisor as an open place and the screen's marker says it, so paper and data say it in words: on Week and Month, on
    every layout with the field on, once each. With Supervision off the open place is counted as any other."""
    def duty(i, day, who, **extra):
        at = {'start': f'2026-10-{day}T08:00:00Z', 'end': f'2026-10-{day}T16:00:00Z'}
        return {'id': i, **at, 'assignment_type_id': 't', 'service_ids': ['v'], 'location_id': 'l', 'type_snapshot': {'name': 'Clinic', 'definition': {}},
                'participants': [{'id': i + p['person_id'], **at, **p} for p in who], **extra}
    def pair(sup, trainee): return [{'person_id': sup, 'participation': 'supervisor'}, {'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': sup}]
    rota = [duty('s1', '05', pair('a', 'b')), duty('s2', '06', [{'person_id': 'c', 'participation': 'trainee'}]),
            duty('s3', '07', pair('d', 'e'), absence_reports=[{'person_id': 'd', 'assignment_id': 's3d', 'request_id': 'r', 'status': 'submitted'}])]
    def row(i, required, eligible, filled, places): return {'shift_id': i, 'status': 'gap' if filled < places else 'covered', 'required': required, 'scheduled': required,
                                                            'available_eligible': eligible, 'places_needed': places, 'places_filled': filled, 'places_open': places - filled}
    check = {'coverage': [row('s1', 2, 2, 2, 2), row('s2', 1, 1, 1, 2), row('s3', 2, 2, 2, 2)],
             'findings': [{'code': 'SUPERVISION_PAIRING', 'severity': 'error', 'shift_id': 's2', 'person_id': 'c', 'message': 'x'}]}
    got = run(client_modules, """
        const names = [['a', 'Alpha'], ['b', 'Beta'], ['c', 'Gamma'], ['d', 'Delta'], ['e', 'Epsilon']];
        const ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: names.map(([id, n]) => ({id, display_name: n + ' Sample'})),
            services: [{id: 'v', name: 'Ward'}], locations: [{id: 'l', name: 'Room'}], assignment_types: [{id: 't', name: 'Clinic'}], categories: [], memberships: [], tags: [], tag_members: []}};
        const said = n => [n.textContent, ...n.querySelectorAll('[aria-label]').map(x => x.getAttribute('aria-label'))].join('\\n');
        const paper = (mode, on) => { weekView.props = propertiesOf(null).map(p => ({...p, on: p.key === 'supervisor' ? on : ['label', 'open', 'time'].includes(p.key)}));
            return buildPrintData(ctx, {workspace: {id: 'w', status: 'draft', validation: input.check}, shifts: input.rota}, {mode, days: ['2026-10-05', '2026-10-06', '2026-10-07'], weekStart: 0,
                label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true}); };
        const drawn = (mode, on) => { const {root} = renderSchedulePrint(paper(mode, on)); return [...root.querySelectorAll('.pchip.gap')].map(n => n.textContent).concat(root.textContent); };
        const sheet = (k, on) => { const data = paper('week', true), l = layout(k, {properties: ['people', 'supervisor', 'open', 'code'].map(key => ({key, on: key !== 'supervisor' || on}))}), m = x.buildLayout(data, l);
            return [k, said(r.renderLayout(m).root), x.layoutRows(x.buildLayout(data, x.csvForm(l)), r.markWords).map(z => z.join(' | ')).join('\\n')]; };
        return {week: drawn('week', true), month: drawn('month', true), plain: drawn('week', false), sheets: input.keys.map(k => sheet(k, true)), off: input.keys.map(k => sheet(k, false))};""",
              {'rota': rota, 'check': check, 'keys': [k for k in LAYOUTS if k != 'totals']}, buildPrintData='schedule_print', renderSchedulePrint='schedule_print', weekView='planner_week', propertiesOf='schedule_item')
    for way in ('week', 'month'):
        *places, text = got[way]
        # The missing supervisor in an open place's box, over the trainee; the absent supervisor's place as an open one.
        assert places == ['Needs supervisor', '+ 1 open place'], (way, places)
        assert text.count('Needs supervisor') == 1 and re.search('Needs supervisor.{0,3}Gamma Sample', text), (way, text)
    assert got['plain'][:-1] == ['+ 1 open place', '+ 1 open place'] and 'Needs supervisor' not in got['plain'][-1]
    for (key, sheet, rows), (_, bare, bare_rows) in zip(got['sheets'], got['off']):
        # Said of the one trainee it is true of, and once; the place it stands for is not counted beside it again.
        assert 'Needs supervisor' in sheet and rows.count('Needs supervisor') == 1, (key, sheet, rows)
        assert not re.search(r'(Alpha|Beta|Delta|Epsilon) Sample[^|\n;,]{0,40}Needs supervisor', rows), (key, rows)
        if key in ('services', 'days', 'calendar'):
            assert rows.count('1 open place') == 1 and bare_rows.count('1 open place') == 2, (key, rows)
        assert 'absent' in rows and not re.search(r'Alpha Sample[^|\n]{0,24}absent', rows), (key, rows)
        assert 'Needs supervisor' not in bare + bare_rows, key


def test_a_team_lead_or_a_skill_nobody_has_is_said_wherever_an_open_place_is(client_modules):
    """Every place is filled on Monday and Tuesday, but Monday lacks a team lead and Tuesday a skill. Each sheet says so as it
    says an open place: at the session, as a row over people and bars, in the day's figure and in the data, whatever the view
    on screen shows, and never a tick. With Open places off none says it, and still none calls the day full. On published
    paper the one who does not count as a lead has no lead's mark beside those words."""
    def duty(day, who):
        at = {'start': f'2026-10-0{day}T08:00:00Z', 'end': f'2026-10-0{day}T16:00:00Z'}
        return {'id': f's{day}', **at, 'assignment_type_id': 't', 'service_ids': ['v'], 'location_id': 'l', 'type_snapshot': {'name': 'Clinic', 'definition': {}},
                'participants': [{'id': f's{day}{p}', 'person_id': p, 'team_lead': p == 'a', **at} for p in who]}
    rota = [duty(5, 'ab'), duty(6, 'ab'), duty(7, 'ab'), duty(8, 'a')]
    def cover(day, status, filled=2): return {'shift_id': f's{day}', 'status': status, 'required': 2, 'scheduled': filled, 'available_eligible': filled, 'places_needed': 2, 'places_filled': filled, 'places_open': 2 - filled}
    def finding(code, day, person=None): return {'code': code, 'severity': 'error', 'shift_id': f's{day}', 'person_id': person, 'message': 'x'}
    check = {'coverage': [cover(5, 'gap'), cover(6, 'gap'), cover(7, 'covered'), cover(8, 'gap', 1)], 'findings': [finding('LEAD_GAP', 5), finding('LEAD_NOT_QUALIFIED', 5, 'a'), finding('CAPABILITY_GAP', 6)]}
    got = run(client_modules, """
        const ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: [['a', 'Alpha'], ['b', 'Beta']].map(([id, n]) => ({id, display_name: n + ' Sample'})),
            services: [{id: 'v', name: 'Ward'}], locations: [{id: 'l', name: 'Room'}], assignment_types: [{id: 't', name: 'Clinic'}], categories: [], memberships: [], tags: [], tag_members: []}};
        weekView.props = propertiesOf(null).map(p => ({...p, on: p.key !== 'open'}));
        const all = d => [d.root.textContent, ...d.root.querySelectorAll('[aria-label]').map(n => n.getAttribute('aria-label')), d.legend.textContent].join('\\n');
        const sheet = (data, l, off) => { const d = r.renderLayout(x.buildLayout(data, l), undefined, off);
            return {text: all(d), full: d.root.querySelectorAll('.xl-full,.xl-filled').length, figures: d.root.querySelectorAll('.xl-cover').map(n => n.textContent), heads: d.root.querySelectorAll('.xl-head').map(n => n.textContent),
                leads: d.root.querySelectorAll('[data-shift]').filter(n => /Alpha.*L/.test(n.textContent)).map(n => n.dataset.shift), rows: x.layoutRows(x.buildLayout(data, x.csvForm(l)), r.markWords).map(z => z.join(' | ')), facts: x.sheetFacts(x.buildLayout(data, l))}; };
        return Object.fromEntries(['draft', 'published'].map(status => { const data = buildPrintData(ctx, {workspace: {id: 'w', status, validation: input.check}, shifts: input.rota},
                {mode: 'week', days: ['2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08'], weekStart: 0, label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true});
            return [status, {...Object.fromEntries(input.keys.map(k => [k, sheet(data, layout(k))])), counts: sheet(data, layout('services', {cells: 'counts'})), nokey: sheet(data, layout('services', {cells: 'counts'}), {key: true}),
                plainbars: sheet(data, layout('bars', {group_by: 'none'})), shutbars: sheet(data, layout('bars', {group_by: 'none', properties: [{key: 'open', on: false}]})), quiet: sheet(data, layout('services', {properties: [{key: 'people', on: true}, {key: 'open', on: false}]}))}]; }));""",
              {'rota': rota, 'check': check, 'keys': LAYOUTS}, buildPrintData='schedule_print', weekView='planner_week', propertiesOf='schedule_item')
    lead, skill = 'Needs a team lead', 'Needs a skill or supervisor'
    for status, sheets in got.items():
        for key, seen in sheets.items():
            if key in ('quiet', 'shutbars'):
                assert lead not in seen['text'] + '\n'.join(seen['rows']) and skill not in seen['text'] and 'pen place' not in seen['text'] and seen['full'] == 1, (status, seen)
                continue
            data = '\n'.join(seen['rows'])
            assert lead in seen['text'] and skill in seen['text'], (status, key, seen['text'])
            assert re.search('(?i)needs? a team lead', data) and re.search('(?i)needs? a skill or supervisor', data), (status, key, data)
            # Wednesday alone is full, where a sheet has a figure for each day.
            assert seen['full'] == (1 if key in ('services', 'people', 'bars', 'plainbars') else 0), (status, key, seen)
            assert '1 needs a team lead · 1 needs a skill or supervisor' in seen['facts'], seen['facts']
    draft = got['draft']
    assert draft['services']['figures'] == ['2/2 !TL', '2/2 !', '✓2 of 2 places filled', '1/2 1 open'] and draft['bars']['figures'] == ['!TL', '!', '', '1']
    assert draft['counts']['figures'] == [] and draft['nokey']['text'].count(lead) >= 1
    for key in ('people', 'bars', 'totals'):
        assert {'Open places', lead, skill} <= set(draft[key]['heads']), (key, draft[key]['heads'])
    # The band counts what is open, and is called that.
    assert draft['plainbars']['heads'][0] == 'Open places by day' and draft['people']['heads'][0] == 'Places filled / needed'
    assert 's5' in draft['services']['leads'] and 's5' not in got['published']['services']['leads'] and 's6' in got['published']['services']['leads']


def test_bars_as_they_come_say_what_is_wrong_with_who_supervises(client_modules):
    """With no field touched, as with another one switched, a bar says the supervisor a trainee lacks, the one who names nobody,
    the one over their limit and the one who is not here; only Supervision switched off itself takes that away."""
    names = {'a': 'Needs supervisor', 'b': 'Unpaired', 'c': '3 · limit 2', 'd': 'Not on this session'}
    data = schedule([session(i, day, [p]) for i, (p, day) in enumerate(zip(names, days('2026-10-05', 4)))], {p: {'id': p, 'display_name': f'Person {p}', 'short_code': p, 'tags': []} for p in names}, days('2026-10-05', 4))
    for s_ in data['sessions']:
        for p in s_['participants']:
            p['team_problem'] = {'words': names[p['person_id']], 'open': p['person_id'] == 'a'}
    got = run(client_modules, """
        const say = l => { const m = x.buildLayout(input.data, l), d = r.renderLayout(m); return [d.root.querySelectorAll('.xl-bar').map(n => n.getAttribute('aria-label')).join('\\n') + d.legend.textContent, x.layoutRows(x.buildLayout(input.data, x.csvForm(l)), r.markWords).map(z => z.join(' | ')).join('\\n')]; };
        const l = layout('bars'), flip = (l, k) => ({...l, properties: x.chosenFields(l, x.fieldsOf(l).map(f => f.key === k ? {...f, on: !f.on} : f), k, false)});
        return {asis: say(l), other: say(flip(l, 'code')), off: say(flip(l, 'supervisor'))};""", {'data': data})
    for words in names.values():
        assert all(words in text for text in got['asis'] + got['other']), (words, got)
        assert all(words not in text for text in got['off']), (words, got)


def test_only_switches_and_fields_that_change_something_are_offered(client_modules):
    """Closed sessions says nothing while Status is off; as data, a person's marks have no tags, their cells no compact form,
    bars no totals, and people's counts no places filled. On a sheet its head adds places up in every layout."""
    got = run(client_modules, """return Object.fromEntries(input.keys.map(k => [k, [[false, true], [false, false], [true, true]].map(([data, status]) => x.flagsOf(layout(k), data, status)).concat([[false, true].map(d => x.usefulFields(layout(k), d).some(f => f.key === 'tags'))])]));""", {'keys': LAYOUTS})
    assert got == {
        'services': [['coverage', 'closed', 'compact'], ['coverage', 'compact'], ['coverage', 'closed', 'compact'], [True, True]],
        'days': [['coverage', 'closed', 'compact'], ['coverage', 'compact'], ['closed', 'compact'], [True, True]],
        'calendar': [['coverage', 'closed', 'compact'], ['coverage', 'compact'], ['closed', 'compact'], [True, True]],
        'people': [['coverage', 'totals', 'closed', 'compact'], ['coverage', 'totals', 'compact'], ['coverage', 'totals', 'closed'], [True, False]],
        'bars': [['coverage', 'totals', 'closed', 'overnight'], ['coverage', 'totals', 'overnight'], ['coverage', 'closed', 'overnight'], [True, False]],
        'totals': [['coverage', 'totals', 'closed'], ['coverage', 'totals'], ['totals', 'closed'], [False, False]],
        'list': [['coverage', 'closed'], ['coverage'], ['closed'], [True, True]]}


def test_the_next_person_starts_without_the_last_ones_title_and_sheet(client_modules):
    """Signing out, or into another department, forgets the print settings of this session."""
    assert run(client_modules, """
        globalThis.window ??= globalThis; globalThis.dispatchEvent ??= () => true;
        session.last = {id: 'builtin:standard', print: normalise({layout: {...x.LAYOUTS[0].layout, title: 'Private words'}})};
        const kept = openingPrint(null, session.last).print.layout.title; clearSessionState();
        return [kept, session.last, openingPrint(null, session.last)];""", session='print_presets', normalise='print_presets', openingPrint='print_presets', clearSessionState='api') == ['Private words', None, None]


def test_published_cover_that_is_not_of_today_is_said_at_the_head_of_every_page(client_modules):
    """Its live cover could not be read: the sheet says whose check it shows, whatever is switched off, and never that it is a draft."""
    got = run(client_modules, """
        const of = {check: r.PUBLICATION_CHECK}, head = {title: 'T', department: 'D', period: 'P', draft: false, filters: [], printed: ''}, text = n => n && n.textContent;
        const part = {period: 'P1', root: document.createElement('p'), legend: null};
        return [text(r.masthead({...head, status: 'Published', of}, true)), text(r.masthead({...head, title: '', department: '', period: '', status: '', of}, true)), text(r.runningHead([], false, false, of)), text(r.runningHead([], false, false, null)),
            text(r.webPage({...head, status: 'Published', of}, [part, {...part, period: 'P2'}], {grey: false, text: 'normal', sign: false}))];""")
    said = 'Showing the check from publication'
    assert got[0].endswith('Published' + said) and got[1] == got[2] == said and got[3] is None and got[4].count(said) == 3 and 'raft' not in ''.join(map(str, got[:3] + got[4:]))


def test_a_name_the_count_leaves_out_says_so_and_never_why(client_modules):
    """The check lets some people on a session fill no place, and the screen marks them. A draft that counts places says so at
    the name, for that duty alone: "NC" on paper, in full in the data; "absent" instead where they are absent. Published
    paper, which may hang on a wall, says how many beside the count and marks nobody. Nothing is said to a reader without the
    finding or without marks on the screen, and from a check that is out of date nothing is counted or marked at all."""
    def duty(i, start, who, **extra):
        at = {'start': f'2026-10-05T{start:02}:00:00Z', 'end': f'2026-10-05T{start + 4:02}:00:00Z'}
        return {'id': i, **at, 'assignment_type_id': 't', 'service_ids': ['v'], 'location_id': 'l', 'type_snapshot': {'name': 'Clinic', 'definition': {}},
                'participants': [{'id': i + p['person_id'], **at, **p} for p in who], **extra}
    rota = [duty('s1', 8, [{'person_id': 'a'}, {'person_id': 'b'}]), duty('s2', 13, [{'person_id': 'a'}, {'person_id': 'c', 'participation': 'trainee'}]),
            duty('s3', 18, [{'person_id': 'd'}], absence_reports=[{'person_id': 'd', 'assignment_id': 's3d', 'request_id': 'r', 'status': 'submitted'}])]
    def finding(code, shift, person): return {'code': code, 'severity': 'error', 'shift_id': shift, 'person_id': person, 'message': 'SECRET-reason'}
    check = {'findings': [finding('NOT_ELIGIBLE', 's1', 'a'), finding('RESTRICTION', 's2', 'c'), finding('SUPERVISION_PAIRING', 's2', 'c'), finding('NOT_ELIGIBLE', 's3', 'd'),
                          {**finding('NOT_ELIGIBLE', 's1', 'b'), 'severity': 'warning'}],
             'coverage': [{'shift_id': i, 'status': 'gap', 'required': 2, 'scheduled': n, 'available_eligible': f, 'places_needed': 2, 'places_filled': f, 'places_open': 2 - f} for i, n, f in (('s1', 2, 1), ('s2', 2, 1), ('s3', 1, 0))]}
    told = {'validation': check, 'validation_current': True}
    moved = {**told, 'validation': {**check, 'stale_shift_ids': ['s1']}, 'validation_current': False}
    cases = {'told': [told, {}], 'moved on': [moved, {}], 'old check': [{**told, 'validation_current': False}, {'fresh': False}],
             'no check': [{'validation': None}, {}], 'no finding': [{**told, 'validation': {**check, 'findings': []}}, {}], 'no marks on screen': [told, {'marks': False}], 'no checks to read': [told, {'checks': False, 'tallies': False}],
             'published': [{**told, 'status': 'published'}, {}], 'published, no finding': [{**told, 'status': 'published', 'validation': {**check, 'findings': []}}, {}], 'published, old check': [{**moved, 'status': 'published'}, {}]}
    got = run(client_modules, """
        const ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: [['a', 'Alpha'], ['b', 'Beta'], ['c', 'Gamma'], ['d', 'Delta']].map(([id, n]) => ({id, display_name: n + ' Sample'})),
            services: [{id: 'v', name: 'Ward'}], locations: [{id: 'l', name: 'Room'}], assignment_types: [{id: 't', name: 'Clinic'}], categories: [], memberships: [], tags: [], tag_members: []}};
        const all = d => [d.root.textContent, ...d.root.querySelectorAll('[aria-label]').map(n => n.getAttribute('aria-label')), d.legend.textContent].join('\\n');
        return Object.fromEntries(Object.entries(input.cases).map(([name, [workspace, more]]) => {
            const data = buildPrintData(ctx, {workspace: {id: 'w', status: 'draft', ...workspace}, shifts: input.rota}, {mode: 'week', days: ['2026-10-05'], weekStart: 0, label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true, ...more});
            const week = renderSchedulePrint({...data, staffing: true, properties: data.properties.map(p => ({...p, on: p.on || p.key === 'open'}))});
            return [name, {week: all(week), hollow: r.renderLayout(x.buildLayout(data, layout('bars'))).root.querySelectorAll('.xl-hollow').map(n => n.dataset.shift).sort(), sheets: input.keys.map(k => { const l = layout(k, {properties: ['people', 'supervisor', 'open', 'time'].map(key => ({key, on: true}))});
                return [k, all(r.renderLayout(x.buildLayout(data, l))), x.layoutRows(x.buildLayout(data, x.csvForm(l)), r.markWords).map(z => z.join(' | ')).join('\\n')]; }),
                quiet: all(r.renderLayout(x.buildLayout(data, layout('services', {coverage: false, properties: ['people', 'open', 'places'].map(key => ({key, on: key === 'people'}))}))))}]; }));""",
              {'rota': rota, 'cases': cases, 'keys': ['services', 'people', 'bars', 'list']}, buildPrintData='schedule_print', renderSchedulePrint='schedule_print')
    assert 'SECRET' not in json.dumps(got)
    label, number, counting = 'Not counted: does not fill a place', 'On duty without filling a place', {'told', 'no finding', 'no marks on screen', 'published', 'published, no finding'}
    for case, seen in got.items():
        for key, sheet, rows in seen['sheets']:
            assert rows.count('not counted') == {'told': 2, 'published': 2 if key in ('services', 'list') else 1}.get(case, 0), (case, key, rows)
            assert (label in sheet) == (case == 'told') and (number in sheet) == (case == 'published'), (case, key, sheet)
            assert ('Places filled' in rows) == (case in counting) or key == 'list', (case, key, rows)
            if case.startswith('published'):
                assert not re.search(r'NC|Sample[^|\n;]{0,30}not counted', re.sub(r'(; | · )1 not counted', '', rows)) and 'NC' not in sheet, (case, key, sheet, rows)
        week = seen['week']
        assert (label in week) == (case == 'told') and (number in week) == (week.count('1 not counted') == 2) == (case == 'published'), (case, week)
        assert ('Places filled / needed' in week) == (case in counting), (case, week)
        assert label not in seen['quiet'] and number not in seen['quiet'] and 'not counted' not in seen['quiet'], case  # no count, nothing to explain
    # A bar is hollow, whatever it has room for: one of Alpha's two, and Gamma's; Beta's are full. On published paper all are full.
    assert got['told']['hollow'] == ['s1', 's2'] and not any(seen['hollow'] for case, seen in got.items() if case != 'told')
    rows = {key: rows for key, _, rows in got['told']['sheets']}
    listed = rows['list'].split('\n')
    # In one duty Alpha counts, in the other not; Beta's is advice only; Gamma lacks a supervisor too; Delta is absent, and that alone is said.
    assert 'Alpha Sample (not counted)' in listed[1] and 'Beta Sample' in listed[1] and 'Beta Sample (' not in listed[1]
    assert re.search(r'Alpha Sample(?! \()', listed[2]) and 'Gamma Sample (Trainee, not counted, Needs supervisor)' in listed[2]
    assert 'Delta Sample (absent)' in listed[3]
    issued = {key: rows for key, _, rows in got['published']['sheets']}['list'].split('\n')
    assert issued[1].count('; 1 not counted') == issued[2].count('; 1 not counted') == 1 and 'not counted' not in issued[3]
    assert 'NC' in got['told']['week'] and re.search('Alpha Sample\u00a0NC', got['told']['sheets'][0][1])


def test_the_number_on_published_paper_never_points_at_anybody(client_modules):
    """ "1 not counted" under one name is a mark at that name. The number stands at a session only where more people are named on
    it than it counts, somebody absent is not one of them, and no sum gives away what a session leaves out."""
    def duty(i, n, none, absent=0):
        at = {'start': f'2026-10-05T{8 + i:02}:00:00Z', 'end': f'2026-10-05T{9 + i:02}:00:00Z'}
        who = [f'{i}{k}' for k in range(n)]
        return ({'id': f's{i}', **at, 'assignment_type_id': 't', 'service_ids': ['v'], 'location_id': 'l', 'type_snapshot': {'name': f'Clinic {i}', 'definition': {}},
                 'participants': [{'id': 'a' + p, 'person_id': p, **at} for p in who],
                 'absence_reports': [{'person_id': p, 'assignment_id': 'a' + p, 'request_id': 'r', 'status': 'submitted'} for p in who[none:none + absent]]},
                [{'code': 'NOT_ELIGIBLE', 'severity': 'error', 'shift_id': f's{i}', 'person_id': p, 'message': 'x'} for p in who[:none]],
                {'shift_id': f's{i}', 'status': 'gap', 'required': n, 'scheduled': n, 'available_eligible': n - none, 'places_needed': n, 'places_filled': n - none, 'places_open': none})
    # (people, not counted, absent) and the number that may stand there.
    cases = {(1, 1, 0): 0, (2, 2, 0): 0, (2, 1, 0): 1, (5, 3, 0): 3, (2, 1, 1): 0, (3, 1, 1): 1}
    body = """
        const ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: input.people.map(id => ({id, display_name: 'Person ' + id})),
            services: [{id: 'v', name: 'Ward'}], locations: [{id: 'l', name: 'Room'}], assignment_types: [{id: 't', name: 'Clinic'}], categories: [], memberships: [], tags: [], tag_members: []}};
        return input.rotas.map(rota => { const data = buildPrintData(ctx, {workspace: {id: 'w', status: 'published', validation: {findings: rota.flatMap(x => x[1]), coverage: rota.map(x => x[2])}, validation_current: true}, shifts: rota.map(x => x[0])},
                {mode: 'week', days: ['2026-10-05'], weekStart: 0, label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true});
            const week = renderSchedulePrint({...data, staffing: true}).root.textContent;
            // Every sheet as it is offered, then with its cards, its places or its people left out, and in two parts.
            const ways = input.keys.flatMap(k => [[k, {}], [k, {coverage: false}], [k, {properties: [{key: 'people', on: false}]}], [k, {group_by: 'service'}], [k, {group_by: 'rank'}]]);
            const shown = d => [...d.root.querySelectorAll('.xl-state')].filter(n => /^\\(?\\d/.test(n.textContent)).map(n => Number(n.textContent.match(/\\d+/)[0])).reduce((a, b) => a + b, 0);
            return {people: data.sessions.map(s => s.uncounted_people), week, sums: ways.map(([k, next]) => { const m = x.buildLayout(data, layout(k, next)); return [k, JSON.stringify(next), x.sheetFacts(m), shown(r.renderLayout(m))]; }),
                sheets: input.keys.map(k => { const m = x.buildLayout(data, layout(k)), d = r.renderLayout(m);
                return [k, x.sheetFacts(m), d.root.textContent + d.legend.textContent, x.layoutRows(x.buildLayout(data, x.csvForm(layout(k))), r.markWords).map(z => z.join(' | ')).join('\\n')]; })}; });"""
    duties = [duty(i, *case) for i, case in enumerate(cases)]
    alone, together = [[d] for d in duties], duties
    got = run(client_modules, body, {'rotas': [*alone, together], 'keys': LAYOUTS, 'people': [p['person_id'] for d in duties for p in d[0]['participants']]}, buildPrintData='schedule_print', renderSchedulePrint='schedule_print')
    for (case, number), seen in zip(cases.items(), got):
        assert seen['people'] == [number], case
        for key, facts, sheet, rows in seen['sheets']:
            said = facts + sheet + rows
            there = number and key != 'totals'  # it counts people's duties, no places of a day or session
            assert (f'{number} not counted' in said) if there else 'not counted' not in said and 'without filling' not in said, (case, key, said)
            assert 'NC' not in sheet, (case, key)
        assert (f'{number} not counted' in seen['week']) if number else 'not counted' not in seen['week'], (case, seen['week'])
    # Together: the head says the sum of the figures its own sheet shows, or nothing. That four more are not counted is nowhere to
    # be worked out.
    assert got[-1]['people'] == [*cases.values()] == [0, 0, 1, 3, 0, 1] and sum(none for _, none, _ in cases) == 9
    sums = {(key, way): (int(re.search(r'(\d+) not counted', facts)[1]) if 'not counted' in facts else 0, shown) for key, way, facts, shown in got[-1]['sums']}
    for (key, way), (head, shown) in sums.items():
        assert head in (0, shown) and shown in (0, 5), (key, way, head, shown)
    assert all(sums[key, '{}'] == (5, 5) for key in ('services', 'days', 'calendar', 'people', 'bars')), sums


def test_a_part_of_the_dates_lists_who_works_in_it_and_counts_the_rest(client_modules):
    """Nobody is lost: each person is in the part they work in, the others are counted under it, and hours stay the whole range's."""
    period = days('2026-12-07', 14)
    data = schedule([session(0, period[0], ['p018', 'p019'], cover='short'), session(1, period[1], ['p018']), session(2, period[9], ['p020'])], people(21), period)
    got = run(client_modules, """return ['people', 'bars'].map(k => { const m = x.buildLayout(input, layout(k, {group_by: 'none'})), keys = m.columns.map(c => c.key);
        return [undefined, keys.slice(0, 7), keys.slice(7)].map(only => { const {root, drawn} = r.renderLayout(m, only); return {text: root.textContent, rows: root.querySelectorAll('.xl-head').map(n => n.textContent), heads: root.querySelectorAll('.xl-total').map(n => n.textContent)[0], hours: root.querySelectorAll('.xl-total').map(n => n.textContent).filter(Boolean), notes: root.querySelectorAll('.xl-note').map(n => n.textContent), drawn: [...drawn]}; }); });""", data)
    for whole, first, second in got:
        assert whole['heads'] == 'Hours' and whole['notes'] == [] and all(f'Person 0{n} Sample' in whole['text'] for n in (18, 19, 20))
        assert first['heads'] == second['heads'] == 'Hours whole range'
        assert 'Person 018' in first['text'] and 'Person 019' in first['text'] and 'Person 020' not in first['text']
        assert 'Person 020' in second['text'] and 'Person 018' not in second['text']
        assert 'Open places' in first['rows'] and 'Open places' not in second['rows']  # no row for what this part does not have
        assert first['notes'] == ['1 person without a duty on these days is not listed.'] and second['notes'] == ['2 people without a duty on these days are not listed.']
        assert first['hours'][1:] == ['16', '8'] and second['hours'][1:2] == ['8']  # Person 018 works on two days, 019 and 020 on one
        assert {*first['drawn'], *second['drawn']} == {*whole['drawn']} == {'s0', 's1', 's2'}


def test_hours_are_the_segments_worked_not_the_span_around_a_gap(client_modules):
    on = [{'person_id': 'p018', 'segments': [{'start': '2026-12-07T08:00:00Z', 'end': '2026-12-07T10:00:00Z'}, {'start': '2026-12-07T13:00:00Z', 'end': '2026-12-07T16:00:00Z'}]}]
    data = schedule([session(1, '2026-12-07', on)], people(20), ['2026-12-07'])
    assert [r[-1] for r in draw(client_modules, data, 'people', group_by='none', coverage=False)['rows']] == ['Hours', '5']


# ---- Rows, columns and what may be stored ----
def test_the_client_offers_exactly_the_rows_and_columns_the_contract_accepts(client_modules):
    pairs = [[a, b] for a, b in product(['none', *AXES], AXES)]
    offered = run(client_modules, 'return input.map(([a, b]) => x.axesFit(a, b));', pairs)
    for (rows, columns), fits in zip(pairs, offered):
        try:
            s.PrintLayout(rows=rows, columns=columns)
            assert fits, (rows, columns)
        except ValidationError:
            assert not fits, (rows, columns)


def test_every_choice_of_axes_draws_every_session_and_stays_storable(client_modules):
    """Any rows, then any columns, group and cells, chosen one after another: always a layout the server stores, complete."""
    got = run(client_modules, """
        const out = [], base = layout('services');
        for (const rows of ['none', ...input.axes]) for (const columns of input.axes) for (const cells of ['cards', 'counts']) {
            let l = x.changeLayout(x.changeLayout(x.changeLayout(base, {rows}), {columns}), {cells});
            l = x.changeLayout(l, {group_by: input.axes.find(a => a !== l.rows && a !== l.columns)});
            const m = x.buildLayout(input.data, l), d = r.renderLayout(m);
            out.push({l, total: m.total, drawn: d.drawn.size, columns: l.columns, wide: new Set(x.layoutRows(m, r.markWords).map(z => z.length)).size});
        }
        return out;""", {'data': department(5, length=9), 'axes': AXES})
    assert len(got) == (len(AXES) + 1) * len(AXES) * 2
    for one in got:
        assert one['drawn'] == one['total'] and one['wide'] == 1, one['l']
        s.PrintSettings(layout={k: v for k, v in one['l'].items() if v is not None})


@pytest.mark.parametrize('key', LAYOUTS)
def test_the_layouts_offered_first_are_storable_and_come_back_the_same(client_modules, key):
    kept = run(client_modules, 'return p.normalise({layout: layout(input)}).layout;', key)
    stored = s.PrintSettings(format='html', layout={k: v for k, v in kept.items() if v is not None}).model_dump(mode='json')
    assert run(client_modules, 'return x.sameLayout(input[0], input[1]) && p.samePrint({format: "html", layout: input[1]}, input[2]);', [stored['layout'], kept, stored])


def test_presets_saved_before_layouts_read_as_the_view_on_screen_and_paper_presets_keep_a_layout(client_modules):
    old = {'schema_version': 1, 'paper': 'a3', 'format': 'png', 'include': ['title']}
    assert 'layout' not in s.PrintSettings.model_validate(old).model_dump(mode='json')
    out = run(client_modules, """
        const bars = layout('bars'), now = p.normalise({format: 'html', layout: bars}), wall = p.BUILT_INS.find(b => b.id === 'builtin:wall');
        return {old: p.normalise(input).layout, wall: p.applyPreset(now, {...wall.print, layout: now.layout}).layout.kind, saved: p.applyPreset(now, input).layout,
            opens: p.openingPrint({...wall.print, layout: bars}, null).id, format: p.normalise({format: 'html'}).format,
            broken: [{kind: 'pie'}, {rows: 'day', columns: 'week'}, 'x', {kind: 'grid', cells: 'pies'}].map(x.normaliseLayout), bent: x.normaliseLayout({kind: 'bars', rows: 'day', group_by: 'location', colour_by: 'time_of_day', properties: [{key: 'time'}, {key: 'time'}, {key: 'nope'}]})};""", old)
    assert out['old'] is None and out['saved'] is None and out['wall'] == 'bars' and out['opens'] == 'builtin:wall' and out['format'] == 'html'
    assert out['broken'] == [None] * 4
    assert (out['bent']['rows'], out['bent']['group_by'], out['bent']['colour_by'], [p['key'] for p in out['bent']['properties']]) == ('person', 'service', 'service', ['time'])


@pytest.mark.parametrize('group', ['none', 'type', 'rank', 'programme', 'tag'])
def test_bars_group_by_nothing_their_coverage_or_a_team(client_modules, group):
    asked = {'kind': 'bars', 'rows': 'person', 'colour_by': 'type', 'group_by': group}
    assert s.PrintSettings(layout=asked).layout.group_by == run(client_modules, 'return x.normaliseLayout(input).group_by;', asked) == group


@pytest.mark.parametrize('bad', [
    {'rows': 'person', 'columns': 'person'}, {'rows': 'day', 'columns': 'week'}, {'rows': 'none', 'columns': 'type'}, {'rows': 'person', 'group_by': 'person'},
    {'kind': 'bars'}, {'kind': 'bars', 'rows': 'person', 'group_by': 'location'}, {'kind': 'bars', 'rows': 'person', 'colour_by': 'time_of_day'}, {'kind': 'list', 'rows': 'service'},
    {'title': 'x' * 161}, {'sort': 'random'}, {'coverage': 'yes'}, {'properties': [{'key': 'time'}, {'key': 'time'}]}, {'unknown': 1},
])
def test_a_layout_that_says_nothing_is_refused(bad):
    with pytest.raises(ValidationError):
        s.PrintSettings(layout=bad)


# ---- The file's styles ----
def test_the_file_carries_only_the_rules_its_page_uses(client_modules):
    out = run(client_modules, 'const c = new Set(["xl-table", "duty-teal", "export-sheet"]), t = new Set(["table", "th"]);return input.map(q => r.selectorFits(q, c, t));',
              ['.xl-table th', '.xl-table .duty-teal::before', '*', '.export-sheet:not(.gone)', '.xl-table :is(th,td)', '.wk-grid', 'button', ':root', '#main .xl-table', '[data-theme=dark] .xl-table', 'th:first-child', '.xl-table .gone'])
    assert out == [True, True, True, True, True, False, False, False, False, False, True, False]


def test_no_rule_can_end_the_files_style_element(client_modules):
    html = run(client_modules, "return r.htmlFile('T', document.createElement('main'), input);", 'a{content:"</style><script>alert(1)</script><<style/style"}')
    page = Page(html)
    assert page.tags.count('style') == 1 and 'script' not in page.tags and '3C /style>' in html


def test_what_a_view_shows_on_screen_has_a_table_of_its_own_for_the_file(client_modules):
    views = [{'mode': 'week', 'range': 'week', 'group_by': 'service'}, {'mode': 'week', 'range': 'month', 'group_by': 'service'}, {'mode': 'person', 'group_by': 'rank'},
             {'mode': 'timeline', 'rows': 'location', 'columns': 'weekday', 'cells': 'counts'}, {'mode': 'coverage'}, {'mode': 'list'}, {'mode': 'timeline', 'rows': 'tag', 'columns': 'tag'}]
    got = run(client_modules, 'return input.map(v => { const l = x.layoutOfView(v); return [l.kind, l.rows, l.columns, l.group_by, l.cells]; });', views)
    assert got == [['grid', 'none', 'day', 'service', 'cards'], ['grid', 'week', 'weekday', 'none', 'cards'], ['grid', 'person', 'day', 'rank', 'cards'],
                   ['grid', 'location', 'weekday', 'none', 'counts'], ['grid', 'type', 'day', 'none', 'counts'], ['list', 'none', 'day', 'none', 'cards'], ['grid', 'none', 'day', 'none', 'cards']]


def test_a_page_of_some_columns_holds_their_sessions_and_the_pages_together_hold_all(client_modules):
    data = department(30, length=14)
    out = run(client_modules, """return input.keys.map(k => { const m = x.buildLayout(input.data, layout(k)), keys = m.columns.map(c => c.key), half = Math.ceil(keys.length / 2);
        const a = r.renderLayout(m, keys.slice(0, half)), b = r.renderLayout(m, keys.slice(half));
        const bars = n => n.root.querySelectorAll('.xl-bar').length;
        return [k, new Set([...a.drawn, ...b.drawn]).size, m.total, bars(a) + bars(b), bars(r.renderLayout(m))]; });""", {'data': data, 'keys': ['services', 'people', 'bars', 'totals']})
    for key, both, total, apart, whole in out:
        # A bar joined over the page's edge is in two parts, one on each page.
        assert both == total and (apart >= whole if key == 'bars' else apart == whole), key
    assert LONG_SESSION in {x['type_name'] for x in data['sessions']}


def test_a_draft_is_marked_in_every_part_of_the_web_page_and_in_every_name(client_modules):
    """Whatever Include leaves out: a part, or a file, may be all that is passed on."""
    who, period = people(20), days('2026-12-07', 7)
    html = run(client_modules, """const part = draft => ({period: "", root: r.renderLayout(x.buildLayout(input, layout("people"))).root, legend: null, draft});
        const page = drafts => r.markup(r.webPage({title: "", department: "", period: "", status: drafts[0] ? r.DRAFT : "", draft: drafts[0], filters: [], printed: ""}, drafts.map(part), {grey: false, text: "normal", sign: false}));
        return [page([true]), page([true, true, true]), page([false, false])];""", schedule([session(0, period[0], ['p018'])], who, period))
    assert [h.count('Draft, not published') for h in html] == [1, 4, 0] and '<h2' not in html[1]
    assert [h.count('export-run') for h in html] == [0, 3, 0]  # one part is under the title block; a part with nothing to say has no head
    source = {'title': 'Own title', 'period': 'December 2026', 'draft': True}
    file = {'view': 'Own title', 'group': 'Own group', 'asked': ['2026-12-07', '2026-12-08'], 'shown': ['2026-12-07'], 'page': 1, 'pages': 3, 'draft': True, 'ext': 'png'}
    code = 'return input.of.map(include => [fileTitle(input.source, {include}), bundleFiles([input.file, {...input.file, draft: false}], include), bundleName("Department", [input.file], include)]);'
    every, none = run(client_modules, code, {'of': [['title', 'period', 'status'], []], 'source': source, 'file': file}, fileTitle='schedule_export', bundleFiles='schedule_export', bundleName='schedule_export')
    assert every[0] == 'Own title December 2026 (draft, not published)' and 'Own title' in every[1]['names'][0] and 'Department' in every[2] and '2026-12-08' in every[1]['contents']
    assert none[0] == 'Schedule (draft, not published)' and none[2] == 'Schedule (includes draft).zip'
    assert none[1]['names'] == ['01 Schedule · page 1 of 3 (draft, not published).png', '02 Schedule · page 1 of 3.png']
    rows = list(csv.reader(io.StringIO(none[1]['contents'].lstrip('\ufeff'))))
    assert [row[1:7] for row in rows[1:]] == [[''] * 6] * 2 and 'Status' not in rows[0] and 'raft' not in json.dumps([row[1:] for row in rows])
    assert list(csv.reader(io.StringIO(every[1]['contents'].lstrip('\ufeff'))))[1][-1] == 'Draft, not published'


def test_each_part_of_the_web_page_has_what_and_when_and_draft_at_its_head(client_modules):
    who, period = people(3), days('2026-12-07', 7)
    html = run(client_modules, """const part = period => ({period, root: r.renderLayout(x.buildLayout(input, layout("people"))).root, legend: null, draft: true});
        return r.markup(r.webPage({title: "People <by> day", department: "", period: "December 2026", status: r.DRAFT, draft: true, filters: [], printed: ""}, ["Week 1", "Week 2"].map(part), {grey: false, text: "normal", sign: false}));""",
               schedule([session(0, period[0], ['p001'])], who, period))
    heads = [re.sub(r'<[^>]+>', '|', h) for h in re.findall(r'<header class="export-run">(.*?)</header>', html)]
    # The first is right under the page's own title; a later one says it again.
    assert [[w for w in h.split('|') if w] for h in heads] == [['Week 1', 'Draft, not published'], ['People &lt;by&gt; day', ' · ', 'Week 2', 'Draft, not published']]


def test_a_draft_says_which_it_is_and_what_its_check_is_worth(client_modules):
    """On the first page and every later one: the draft's name, that it is not published, and a missing or old check in words.
    Neither prints places filled as if they held; what is known to be open still shows."""
    who, period = people(20), days('2026-12-07', 7)
    got = run(client_modules, """
        const said = n => n && n.textContent, of = check => ({name: 'Plan <B>', check}), head = check => ({title: 'Own', department: '', period: '', status: r.DRAFT, draft: true, of: of(check), filters: []});
        const ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: [{id: 'a', display_name: 'Alpha Sample'}], services: [], locations: [], assignment_types: [], categories: [], memberships: [], tags: [], tag_members: []}};
        const at = {start: '2026-12-07T08:00:00Z', end: '2026-12-07T16:00:00Z'}, shift = {id: 's', ...at, assignment_type_id: 't', service_ids: [], location_id: '', type_snapshot: {name: 'Clinic', definition: {}}, participants: [{id: 'x', person_id: 'a', ...at}]};
        const sheet = (validation, fresh) => { const data = buildPrintData(ctx, {workspace: {id: 'w', status: 'draft', validation}, shifts: [shift]}, {mode: 'week', days: ['2026-12-07'], weekStart: 0, label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true, fresh});
            const m = x.buildLayout(data, layout('services')); return [!!m.filled, !!(m.cover || m.groups.some(g => g.cover)), x.layoutRows(m, r.markWords).flat().join(' ').includes('1 open place'), renderSchedulePrint({...data, staffing: true}).root.textContent.includes('1/2')]; };
        return {words: [[false, false], [false, true], [true, false], [true, true]].map(([a, b]) => r.checkWorth(a, b)),
            heads: ['Not checked', ''].flatMap(c => [said(r.masthead(head(c), true)), said(r.runningHead(['Own'], true, false, of(c)))]), plain: said(r.runningHead(['Own'], true)), published: said(r.runningHead(['Own'], false)),
            web: r.markup(r.webPage(head('Check out of date'), [{period: 'One', root: r.renderLayout(x.buildLayout(input.data, layout('people'))).root, legend: null, draft: true}, {period: 'Two', root: r.renderLayout(x.buildLayout(input.data, layout('people'))).root, legend: null, draft: true}], {grey: false, text: 'normal', sign: false})),
            sheets: [sheet(input.check, true), sheet(input.check, false), sheet(null, false)]};""",
        {'data': schedule([session(0, period[0], ['p018'])], who, period), 'check': {'findings': [], 'coverage': [{'shift_id': 's', 'status': 'gap', 'required': 2, 'scheduled': 1, 'available_eligible': 1, 'places_needed': 2, 'places_filled': 1, 'places_open': 1}]}},
        buildPrintData='schedule_print', renderSchedulePrint='schedule_print')
    assert got['words'] == ['Not checked', 'Not checked', 'Check out of date', '']
    assert got['heads'] == ['OwnPlan <B>Draft, not publishedNot checked'] * 2 + ['OwnPlan <B>Draft, not published'] * 2
    assert got['plain'] == 'OwnDraft, not published' and got['published'] == 'Own'
    assert got['web'].count('Check out of date') == got['web'].count('Plan &lt;B&gt;') == 3  # the page and both its parts
    assert got['sheets'] == [[True, True, True, True], [False, False, True, False], [False, False, False, False]]


def test_the_bars_as_data_have_their_times_until_switched_off(client_modules):
    """Time is on for the bars' CSV alone, as its field list says; another field's choice carries it to no other format."""
    who, period = people(2), days('2026-12-07', 7)
    out = run(client_modules, """const l = layout("bars"), on = (l, data) => x.fieldsOf(l, data).filter(f => f.on).map(f => f.key), order = l => x.fieldsOf(l).map(f => f.key);
        const flip = (l, k, data) => ({...l, properties: x.chosenFields(l, x.fieldsOf(l, data).map(f => f.key === k ? {...f, on: !f.on} : f), k, data)});
        const both = l => [on(l, false), on(l, true)], head = l => x.layoutRows(x.buildLayout(input, x.csvForm(l)), r.markWords)[0];
        const off = flip(l, "time", true), page = flip(l, "time", false), other = flip(l, "location", false), data = flip(l, "duty", true);
        const list = x.fieldsOf(l, true), moved = {...l, properties: x.chosenFields(l, [list.find(f => f.key === "time"), ...list.filter(f => f.key !== "time")], "time", true)};
        return {plain: both(l), off: both(off), again: both(flip(off, "time", true)), page: both(page), other: both(other), kept: both(flip(off, "location", false)), data: both(data), moved: order(moved)[0],
            places: [order(l), order(other)], heads: [head(l), head(off)], people: [on(layout("people"), false), on(layout("people"), true)]};""", schedule([session(0, period[0], ['p001'])], who, period))
    assert out['plain'] == [['supervisor', 'open'], ['supervisor', 'open', 'time']] == out['again']
    assert out['off'] == [['supervisor', 'open'], ['supervisor', 'open']] and out['page'] == [['supervisor', 'open', 'time'], ['supervisor', 'open', 'time']]
    assert out['other'] == [['supervisor', 'open', 'location'], ['supervisor', 'open', 'time', 'location']] and out['kept'] == [['supervisor', 'open', 'location']] * 2
    assert out['data'] == [['supervisor', 'open', 'duty'], ['supervisor', 'open', 'time', 'duty']] and out['moved'] == 'time' and out['places'][0] == out['places'][1]
    assert out['people'][0] == out['people'][1]
    assert out['heads'][0][:6] == ['Person', 'Service', 'Start date', 'Start', 'End date', 'End'] and 'Duty type' not in out['heads'][0]
    assert 'Start' not in out['heads'][1] and 'Date' in out['heads'][1]


def test_bars_by_day_have_nothing_of_the_clock_and_a_night_is_a_mark_of_its_own(client_modules):
    """By day a week's bars are whole days: no hour above them, and no start, end or length by the clock in a style, a tip or the
    key. A night is a shade and half a day into the morning, the same whenever it ends, and neither once Overnight is off."""
    who, period = people(1), days('2026-12-07', 7)
    at = lambda i, d, start, hours: session(i, period[d], ['p000'], start, hours)
    data = schedule([at(0, 0, '07:10', 6.5), at(1, 2, '21:20', 11), at(2, 4, '19:40', 14), at(3, 6, '09:00', 8)], who, period, earlier=1)
    out = run(client_modules, """return [{}, {bars: "day"}, {bars: "day", overnight: false}, {overnight: false}].map(next => { const m = x.buildLayout(input, layout("bars", next)), d = r.renderLayout(m), bars = d.root.querySelectorAll(".xl-bar");
        return {of: bars.map(n => ["--from", "--span"].map(k => n.style.getPropertyValue(k)).join(" ")), ticks: d.root.querySelectorAll(".xl-ticks").length, night: bars.filter(n => n.classList.contains("xl-night")).length, said: r.markup(d.root) + d.legend.textContent, columns: x.barColumns(m, m.columns).length}; });""", data)
    hours, by_day, plain, dark = out
    assert hours['of'][0] == '0.2986 0.2708' and hours['ticks'] == 7 and hours['night'] == 2
    assert by_day['of'] == ['0 1', '0 1.5', '0 1.5', '0 1'] and by_day['night'] == 2 and 'Overnight' in by_day['said'] and 'Bars show days, not hours' in by_day['said']
    assert plain['of'] == ['0 1'] * 4 and plain['night'] == dark['night'] == by_day['ticks'] == plain['ticks'] == 0 and dark['of'] == hours['of']
    for sheet_ in (by_day, plain):
        assert sheet_['columns'] == 7 and not re.search(r'\d\d:\d\d|>(06|18)<|0\.\d', sheet_['said'])
    for sheet_ in (plain, dark):
        assert 'xl-night' not in sheet_['said'] and 'Overnight' not in sheet_['said'] and 'day before' not in sheet_['said']


def test_a_duty_of_more_days_fills_them_however_long_it_is_by_the_clock(client_modules):
    who, period = people(1), days('2026-12-07', 14)
    data = schedule([session(0, period[0], ['p000'], '08:00', 48), session(1, period[6], ['p000'], '08:00', 24)], who, period)
    spans = run(client_modules, 'return [true, false].map(overnight => r.renderLayout(x.buildLayout(input, layout("bars", {overnight}))).root.querySelectorAll(".xl-bar").map(n => n.style.getPropertyValue("--span")));', data)
    assert spans == [['2.5', '1.5'], ['2', '1']]


def test_with_open_places_off_the_places_filled_count_none_that_is_open(client_modules):
    """Places filled is a switch of its own and keeps its figure; a day the figure cannot call full has no tick."""
    who, period = people(2), days('2026-12-07', 3)
    data = schedule([session(0, period[0], ['p000']), session(1, period[1], ['p001'], cover='short'),
                     {**session(2, period[2], ['p000']), 'cover': {'required': 1, 'available': 1, 'open': 1}}], who, period)
    out = run(client_modules, """return ["bars", "people", "services"].map(k => [true, false].map(on => { const l = layout(k), m = x.buildLayout(input, {...l, properties: x.fieldsOf(l).map(f => f.key === "open" ? {...f, on} : f)}), d = r.renderLayout(m);
        return {band: d.root.querySelectorAll(".xl-cover").slice(-3).map(n => n.textContent), said: r.markup(d.root) + d.legend.textContent, facts: x.sheetFacts(m)}; }));""", data)
    for on, off in out:
        # On the third day somebody is there and the place still open (a lead is missing, say): not filled, and nobody too many.
        assert '2 open' in on['said'] and on['facts'].endswith('2 of 5 places filled · 3 open') and '3 of 5 places filled' in off['facts']
        assert not re.search(r'\bopen\b|Open place|Places open', off['said'] + off['facts']), off['said']
        assert off['band'][1:] == ['1/3', '1/1'] and 'Places filled / needed' in off['said'] and 'All places filled' in off['said']


@pytest.mark.parametrize('key', LAYOUTS)
def test_with_status_off_nothing_says_published_or_closed_and_who_is_away_is_still_said(client_modules, key):
    """A closed session would then read as one that is on, so it is left out; who is absent stays with their other marks."""
    who, period = people(20), days('2026-12-07', 4)
    data = schedule([session(0, period[0], [{'person_id': 'p018', 'absent': True}], cover='short'), session(1, period[1], ['p018'], closed=True), session(2, period[2], ['p019'], context=True), session(3, period[3], [])], who, period)
    on, off = run(client_modules, """return [true, false].map(status => { const l = layout(input.key), m = x.buildLayout(input.data, l, status), d = r.renderLayout(m), rows = x.layoutRows(x.buildLayout(input.data, x.csvForm(l), status), r.markWords);
        return {drawn: m.drawn, left: x.leftOut([m]), page: r.markup(d.root) + d.legend.textContent, rows, widths: [...new Set(rows.map(x => x.length))]}; });""", {'data': data, 'key': key})
    assert (on['drawn'], on['left'], off['drawn'], off['left']) == (4, '', 3, '1 closed session not shown')
    for said in (off['page'], json.dumps(off['rows'])):
        assert not re.search('losed|ublished|Status', said), said
    if key != 'totals':
        assert 'losed' in on['page'] and 'ublished' in on['page'] and 'absent' in off['page'] and 'absent' in json.dumps(off['rows'])
    if key in ('bars', 'list'):
        assert on['rows'][0][-1] == 'Status' and len(off['widths']) == 1
    if key == 'bars':
        assert off['rows'][0][-1] == 'Places filled / needed' and off['rows'][-1][-1]


def test_bars_write_the_apps_own_code_and_two_letters_where_a_day_is_narrow(client_modules):
    """The code comes finished with the data. A week writes it as it is, a month two letters: a stored code of two, else of the
    name. The key says the form drawn and the name, and the same code twice is told apart."""
    who, of = people(4), [('Paediatrics', 'Paed'), ('Imaging', 'Imaging'), ('Emergency', 'EM'), ('General Medicine', 'GM'), ('Genetic Medicine', 'GM')]
    def data(count):
        period = days('2026-12-07', count)
        made = [session(i, period[i], ['p000'], service=i, service_name=name) for i, (name, _) in enumerate(of)]
        return schedule([{**x, 'codes': {**x['codes'], 'service': code}} for x, (_, code) in zip(made, of)], who, period)
    out = run(client_modules, """return [[input.week, {}], [input.week, {codes: true}], [input.month, {}]].map(([data, off]) => { const m = x.buildLayout(data, layout("bars")), d = r.renderLayout(m, undefined, off);
        return {letters: d.root.querySelectorAll(".xl-letter").map(n => n.textContent), key: d.legend.querySelectorAll("li").map(n => n.textContent), long: r.longCodes(m)}; });""", {'week': data(7), 'month': data(14)})
    week, tight, month = out
    assert week['letters'] == ['Paed', 'Imaging', 'EM', 'GM-1', 'GM-2'] and week['long']
    assert tight['letters'] == month['letters'] and month['letters'][:3] == ['PA', 'IM', 'EM'] and len(set(month['letters'])) == 5 and not month['long']
    for sheet_ in out:
        for letters, (name, _) in zip(sheet_['letters'], of):
            assert [k for k in sheet_['key'] if name in k] == [letters + name], sheet_['key']


def test_a_day_with_too_many_people_does_not_read_as_all_places_filled(client_modules):
    who, period = people(3), days('2026-12-07', 2)
    data = schedule([{**session(i, d, ['p000', 'p001']), 'cover': {'required': need, 'available': 2, 'open': 0}} for i, (d, need) in enumerate(zip(period, (1, 2)))], who, period)
    bars, grid = run(client_modules, """return ["bars", "services"].map(k => { const d = r.renderLayout(x.buildLayout(input, layout(k))); return {band: d.root.querySelectorAll(".xl-cover").slice(-2).map(n => n.textContent), said: r.markup(d.root), key: d.legend.textContent}; });""", data)
    assert bars['band'] == ['+1', ''] and '2 of 1 places filled, 1 over' in bars['said'] and 'More people than needed' in bars['key'] and bars['said'].count('xl-filled') == 1
    assert grid['band'][0] == '2/1 over' and grid['band'][1].startswith('✓')
