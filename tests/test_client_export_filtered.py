"""The one short line every file says what is left out in ("Filtered: Clinic A · 12 of 31 people"), from the compiled client in
Node. It counts from the people left out, stands whatever Include says, and names nobody and no tag or leave,
a draft's as little as a published sheet's."""
import csv
import io
import re

from .export_layout_support import days, people, run, schedule, session

WHO, PERIOD = people(4), days('2026-12-07', 2)
KEPT = schedule([session(0, PERIOD[0], ['p000', 'p001'])], WHO, PERIOD)
LEFT = {'names': ['Clinic A'], 'on': True, 'sessions': ['s0', 's1'], 'people': ['p000', 'p001', 'p002'], 'rows': None}
SOURCE = {'title': 'Week', 'department': 'Dept', 'period': '7–8 Dec 2026', 'status': 'Published', 'draft': False, 'by': 'Me', 'filters': ['Service: Clinic A']}


def words(client_modules, *sources, details=False, status=True):
    include = [k for k, on in (('filters', details), ('status', status)) if on]
    return run(client_modules, 'return filteredWords(input.sources, input.include);', {'sources': sources, 'include': include}, filteredWords='export_filtered')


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
    assert words(client_modules, {**src, 'layout': {'closed': True}}) == ''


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
    code = """return ['services', 'calendar', 'people', 'bars', 'list'].map(k => [false, true].map(data => filteredWords([{...input, layout: layout(k), left: {...input.left, hours: {of: '07:00–19:00', sessions: ['s1']}}}], ['status'], data)));"""
    said = '3 sessions on Sat, Sun'
    assert run(client_modules, code, days_off, filteredWords='export_filtered') == [['', ''], ['', ''], ['', ''], ['', said], [said, said]]


def test_closed_sessions_a_layout_leaves_out_are_counted_in_the_file(client_modules):
    """With *Status* off, or their own switch, they are not drawn: whoever opens the file would see fewer sessions without a word."""
    shut = schedule([session(0, PERIOD[0], ['p000', 'p001']), session(1, PERIOD[1], ['p000'], closed=True), session(2, PERIOD[1], [], closed=True),
                     session(3, '2026-12-20', [], closed=True)], WHO, PERIOD)
    src = {'filters': [], 'schedule': shut, 'left': None, 'layout': {'kind': 'grid', 'rows': 'service', 'columns': 'day', 'closed': True}}
    off = {**src, 'layout': {**src['layout'], 'closed': False}}
    assert words(client_modules, src) == ''
    assert words(client_modules, src, status=False) == words(client_modules, off) == words(client_modules, off, off, status=False) == '2 closed sessions left out'
    # As on screen they are drawn as closed whatever Include says, so nothing is missing.
    assert words(client_modules, {**src, 'layout': None}, status=False) == ''
    assert words(client_modules, {**off, 'filters': ['Service: Clinic A'], 'left': {**LEFT, 'sessions': ['s0', 's1', 's2', 's4']}}) == 'Clinic A · 2 of 3 people · 2 closed sessions left out'


def test_a_sheet_a_web_page_and_the_data_say_that_closed_sessions_are_left_out(client_modules):
    code = """const l = layout(input.key), src = {...input.src, filters: [], schedule: input.data, layout: l, left: null}, text = async include => (await htmlOf([src], {...p.STANDARD, include}, () => false)).split('</style>')[1].replace(/<[^>]*>/g, '');
        const items = [true, false].map(filtered => ({view: 'Week', asked: input.data.days, shown: input.data.days, page: 1, pages: 1, draft: true, filtered, ext: 'csv'}));
        return (async () => ({on: await text(['status']), off: await text([]), csv: [['status'], []].map(i => layoutCsv([src], i).split('\\n').length), names: bundleFiles(items).names}))();"""
    data = schedule([session(0, PERIOD[0], ['p000']), session(1, PERIOD[1], ['p001'], closed=True)], WHO, PERIOD)
    for key in ('services', 'list'):
        out = run(client_modules, code, {'key': key, 'src': SOURCE, 'data': data}, htmlOf='schedule_export', layoutCsv='schedule_export', bundleFiles='schedule_export')
        assert 'left out' not in out['on'] and 'Filtered: 1 closed session left out' in out['off'], key
        # Data keeps its columns and rows; a file in a ZIP says it in its name, as one saved alone does.
        assert out['names'] == ['01 Week · 7–8 Dec 2026 (draft, not published) filtered.csv', '02 Week · 7–8 Dec 2026 (draft, not published).csv']


def test_the_view_names_what_it_hides_and_only_the_kind_of_what_says_something_of_a_person(client_modules):
    code = """const b = {view: {statusMatch: 'any', status: [], hiddenGroups: [], group: 'none', ...input.view}, dims: {name: (_, k) => k.toUpperCase(), sessionKeys: (_, s) => s.keys}};
        return keptNames(b, input.sessions, input.said || []).map(n => [n.text, n.full]);"""

    def named(view, sessions=(), said=()):
        return run(client_modules, code, {'view': view, 'sessions': list(sessions), 'said': list(said)}, keptNames='wb_schedule')
    # A hidden rank with nobody on duty is named; a clinic without a session in these days is not.
    assert named({'group': 'rank', 'hiddenGroups': ['registrar']}) == [['1 group hidden', 'Rank: without REGISTRAR']]
    assert named({'group': 'service', 'hiddenGroups': ['a', 'b']}, [{'keys': ['a']}]) == [['1 group hidden', 'Service: without A']]
    # Neither a tag's name, nor a person's, nor that somebody is away: a draft's file is passed on too.
    assert named({'group': 'tag', 'hiddenGroups': ['on probation']}) == [['1 group hidden', 'Tag: 1 group hidden']]
    assert named({'group': 'person', 'hiddenGroups': ['p1', 'p2']}) == [['2 groups hidden', 'Person: 2 groups hidden']]
    assert named({'status': ['away']}) == [['by status'] * 2]
    assert named({'status': ['open', 'away']}) == [['by status'] * 2]
    assert named({'status': ['open', 'breaks']}) == [['Open places or Breaks a rule', 'Quick filter: Open places or Breaks a rule']]
    assert named({'status': ['open']}) == [['Open places', 'Quick filter: Open places']]
    assert named({'status': ['open']}, said=['open']) == []


def test_a_filter_on_a_person_or_a_tag_and_a_search_are_named_by_their_kind_alone(client_modules):
    code = """const keys = {Person: 'person_ids', Tag: 'tags', Service: 'service_ids'};
        return input.map(([active, asked, search]) => filterNames(active.map(([name, value]) => ({name, value})), n => keys[n], k => asked.includes(k), search).map(n => [n.text, n.full]));"""
    cases = [([['Service', 'Clinic A'], ['Only', 'Open places']], [], ''), ([['Person', 'Second Demo'], ['Tag', 'on probation']], [], 'Third Demo'),
             ([['Only', 'Breaks a rule']], [], ''), ([['', 'Clinic A or Second Demo or on probation']], ['person_ids', 'tags'], ''), ([['', 'Clinic A or Clinic B']], [], '')]
    assert run(client_modules, code, cases, filterNames='export_filtered') == [
        [['Clinic A', 'Service: Clinic A'], ['Open places', 'Only: Open places']], [['by person'] * 2, ['by tag'] * 2, ['by search'] * 2],
        [['Breaks a rule', 'Only: Breaks a rule']], [['by person'] * 2, ['by tag'] * 2], [['Clinic A or Clinic B'] * 2]]
    lines = run(client_modules, 'return input.map(filteredLine);', ['by person · 12 of 31 people', 'Clinic A · by tag · 2 of 3 people'], filteredLine='export_filtered')
    assert lines == ['Filtered by person · 12 of 31 people', 'Filtered: Clinic A · by tag · 2 of 3 people']


def test_a_web_page_says_it_under_its_title_and_the_columns_of_data_never_change(client_modules):
    code = """const l = layout(input.key), src = {...input.src, schedule: input.data, layout: l, left: input.left};
        const text = async include => (await htmlOf([src], {...p.STANDARD, include}, () => false)).split('</style>')[1];
        return (async () => ({csv: layoutCsv([src], []), plain: layoutCsv([{...src, left: null}], []), page: input.key === 'bars' ? '' : await text([]), titled: input.key === 'bars' ? '' : await text(['title', 'filters'])}))();"""
    for key in ('services', 'people', 'bars', 'list'):
        out = run(client_modules, code, {'key': key, 'src': SOURCE, 'data': KEPT, 'left': LEFT}, htmlOf='schedule_export', layoutCsv='schedule_export')
        rows, plain = (list(csv.reader(io.StringIO(out[k]))) for k in ('csv', 'plain'))
        assert rows == plain and 'Filtered' not in rows[0], key
        if out['page']:
            page, titled = (re.sub('<[^>]*>', '', out[k]) for k in ('page', 'titled'))
            assert 'Filtered: Clinic A · 2 of 3 people' in page, key
            assert 'Filtered: Service: Clinic A · 2 of 3 people' in titled, key
