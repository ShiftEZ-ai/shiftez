"""The one short line every file says what is left out in ("Filtered: Clinic A · 12 of 31 people"), from the compiled client in
Node. It counts from the people left out, stands whatever Include says, and names nobody and no tag or leave on a
published sheet."""
import csv
import io
import re

from .export_layout_support import days, people, run, schedule, session

WHO, PERIOD = people(4), days('2026-12-07', 2)
KEPT = schedule([session(0, PERIOD[0], ['p000', 'p001'])], WHO, PERIOD)
LEFT = {'names': ['Clinic A'], 'on': True, 'sessions': ['s0', 's1'], 'people': ['p000', 'p001', 'p002'], 'rows': None}
SOURCE = {'title': 'Week', 'department': 'Dept', 'period': '7–8 Dec 2026', 'status': 'Published', 'draft': False, 'by': 'Me', 'filters': ['Service: Clinic A']}


def words(client_modules, *sources, details=False):
    return run(client_modules, 'return filteredWords(input.sources, input.details);', {'sources': sources, 'details': details}, filteredWords='export_filtered')


def test_the_line_counts_the_people_left_out_then_the_sessions(client_modules):
    src = {'filters': ['Service: Clinic A'], 'schedule': KEPT, 'left': LEFT}
    assert words(client_modules, src) == 'Clinic A · 2 of 3 people'
    assert words(client_modules, src, details=True) == 'Service: Clinic A · 2 of 3 people'
    # Everybody still stands on it, with fewer duties; and a reader who is not shown everybody is told of nobody missing.
    assert words(client_modules, {**src, 'left': {**LEFT, 'people': ['p000', 'p001']}}) == 'Clinic A · 1 of 2 sessions'
    assert words(client_modules, {**src, 'left': {**LEFT, 'people': None}}) == 'Clinic A · 1 of 2 sessions'
    # Only a session with nobody on it is kept: "0 of 3 people" would say less.
    empty = schedule([session(0, PERIOD[0], [])], WHO, PERIOD)
    assert words(client_modules, {**src, 'schedule': empty}) == 'Clinic A · 1 of 2 sessions'
    # A filter that keeps everything leaves nothing out: written out where it is asked for, else not a word.
    whole = {**src, 'left': {**LEFT, 'people': ['p000', 'p001'], 'sessions': ['s0']}}
    assert (words(client_modules, whole), words(client_modules, whole, details=True)) == ('', 'Service: Clinic A')
    # Two names and how many more; a long one is cut.
    many = {**src, 'left': {**LEFT, 'names': ['A' * 60, 'B', 'C', 'D']}}
    assert words(client_modules, many) == 'A' * 39 + '… · B · +2 · 2 of 3 people'
    # The weeks of one page count together: a person or session on either is not missing.
    later = {'filters': ['Service: Clinic A'], 'schedule': schedule([session(1, PERIOD[1], ['p002'])], WHO, PERIOD), 'left': LEFT}
    assert words(client_modules, src, later) == ''


def test_rows_of_people_count_those_with_no_duty_too(client_modules):
    """A hidden rank with nobody on duty has no session to be missed by: its people are missing all the same."""
    rows = {'drawn': ['p000', 'p001'], 'all': ['p000', 'p001', 'p003']}
    src = {'filters': ['Rank: without Registrar'], 'schedule': KEPT, 'left': {'names': ['1 group hidden'], 'on': True, 'sessions': ['s0'], 'people': ['p000', 'p001'], 'rows': rows}}
    assert words(client_modules, src) == '1 group hidden · 2 of 3 people'
    # A layout chosen for the export draws the sessions, so only who is on them counts.
    assert words(client_modules, {**src, 'layout': {}}) == ''


def test_sessions_on_no_part_of_the_sheet_are_counted_where_nothing_shows_it(client_modules):
    """Hours and weekdays a view hides: a night the hours leave out, and a day no heading of the sheet tells of."""
    night = {'of': '07:00–19:00', 'sessions': ['s1', 's2']}
    off = {'told': False, 'sessions': [{'id': 's3', 'day': '2026-12-13'}, {'id': 's4', 'day': '2026-12-12'}, {'id': 's5', 'day': '2026-12-19'}]}
    src = {'filters': [], 'schedule': KEPT, 'left': {**LEFT, 'names': [], 'on': False, 'hours': night}}
    assert words(client_modules, src) == '2 sessions outside 07:00–19:00'
    assert words(client_modules, {'filters': ['Service: Clinic A'], 'schedule': KEPT, 'left': {**LEFT, 'hours': night}}) == 'Clinic A · 2 of 3 people · 2 sessions outside 07:00–19:00'
    # Who works only in those hours is not said to be filtered out.
    rows = {'drawn': ['p000'], 'all': ['p000', 'p001']}
    alone = {**src, 'schedule': schedule([session(0, PERIOD[0], ['p000']), session(1, PERIOD[0], ['p001'], '20:00')], WHO, PERIOD),
             'left': {**LEFT, 'sessions': ['s0', 's1'], 'rows': rows, 'hours': {**night, 'sessions': ['s1']}}}
    assert words(client_modules, alone) == '1 session outside 07:00–19:00'
    days_off = {**src, 'left': {**src['left'], 'hours': None, 'days': off}}
    assert words(client_modules, days_off) == '3 sessions on Sat, Sun'
    assert words(client_modules, {**days_off, 'left': {**days_off['left'], 'days': {**off, 'told': True}}}) == ''
    # A chosen layout draws every hour; its days are told by its own headings, which bars have on a sheet and not as data.
    code = """return ['services', 'calendar', 'people', 'bars', 'list'].map(k => [false, true].map(data => filteredWords([{...input, layout: layout(k), left: {...input.left, hours: {of: '07:00–19:00', sessions: ['s1']}}}], false, data)));"""
    said = '3 sessions on Sat, Sun'
    assert run(client_modules, code, days_off, filteredWords='export_filtered') == [['', ''], ['', ''], ['', ''], ['', said], [said, said]]


def test_the_view_names_what_it_hides_and_a_published_sheet_nothing_about_a_person(client_modules):
    code = """const b = {view: {statusMatch: 'any', status: [], hiddenGroups: [], group: 'none', ...input.view}, dims: {name: (_, k) => k.toUpperCase(), sessionKeys: (_, s) => s.keys}};
        return [false, true].map(published => keptNames(b, input.sessions, input.said || [], published).map(n => [n.text, n.full]));"""

    def named(view, sessions=(), said=()):
        return run(client_modules, code, {'view': view, 'sessions': list(sessions), 'said': list(said)}, keptNames='wb_schedule')
    # A hidden rank with nobody on duty is named; a clinic without a session in these days is not.
    rank = [['1 group hidden', 'Rank: without REGISTRAR']]
    assert named({'group': 'rank', 'hiddenGroups': ['registrar']}) == [rank, rank]
    assert named({'group': 'service', 'hiddenGroups': ['a', 'b']}, [{'keys': ['a']}]) == [[['1 group hidden', 'Service: without A']]] * 2
    # On a published sheet neither a tag's name nor who is away: only that a group is hidden.
    assert named({'group': 'tag', 'hiddenGroups': ['on probation']}) == [[['1 group hidden', 'Tag: without ON PROBATION']], [['1 group hidden'] * 2]]
    assert named({'status': ['away']}) == [[['Someone is away', 'Quick filter: Someone is away']], []]
    assert named({'status': ['open', 'overtime']}) == [[['Open places or Overtime', 'Quick filter: Open places or Overtime']], []]
    assert named({'status': ['open']}) == [[['Open places', 'Quick filter: Open places']]] * 2
    assert named({'status': ['open']}, said=['open']) == [[], []]


def test_data_says_it_in_a_last_column_and_a_web_page_under_its_title(client_modules):
    code = """const l = layout(input.key), src = {...input.src, schedule: input.data, layout: l, left: input.left};
        const text = async include => (await htmlOf([src], {...p.STANDARD, include}, () => false)).split('</style>')[1];
        return (async () => ({csv: layoutCsv([src], []), plain: layoutCsv([{...src, left: null}], []), page: input.key === 'bars' ? '' : await text([]), titled: input.key === 'bars' ? '' : await text(['title', 'filters'])}))();"""
    for key in ('services', 'people', 'bars', 'list'):
        out = run(client_modules, code, {'key': key, 'src': SOURCE, 'data': KEPT, 'left': LEFT}, htmlOf='schedule_export', layoutCsv='schedule_export')
        rows, plain = (list(csv.reader(io.StringIO(out[k]))) for k in ('csv', 'plain'))
        assert [r[:-1] for r in rows] == plain, key
        assert (rows[0][-1], {r[-1] for r in rows[1:]}) == ('Filtered', {'Clinic A · 2 of 3 people'}), key
        if out['page']:
            page, titled = (re.sub('<[^>]*>', '', out[k]) for k in ('page', 'titled'))
            assert 'Filtered: Clinic A · 2 of 3 people' in page, key
            assert 'Filtered: Service: Clinic A · 2 of 3 people' in titled, key


def test_a_filter_with_a_formula_in_its_name_stays_text(client_modules):
    out = run(client_modules, "return layoutCsv([{...input.src, schedule: input.data, layout: layout('list'), left: {...input.left, names: ['=1+1']}}], []);",
              {'src': SOURCE, 'data': KEPT, 'left': LEFT}, layoutCsv='schedule_export')
    assert {r[-1] for r in list(csv.reader(io.StringIO(out)))[1:]} == {"'=1+1 · 2 of 3 people"}
