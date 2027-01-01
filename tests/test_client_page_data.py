"""What the interactive schedule page holds: only the parts that are on and that this reader is offered, and none of a record's
ids, notes or reasons. Each part switched off is absent from the file's data, not hidden in it. Synthetic names only."""
import base64
import hashlib
import json
import re

import pytest

from .export_layout_support import days, people, run, schedule, session

# What each part says, in words no other part has.
SAID = {'title': 'Own title', 'period': 'Own period', 'status': 'Own status|closed|published', 'printed_by': 'Own author', 'filters': 'Own filter', 'time': '03:17|11:41', 'hours': r'8\.4', 'duty': 'Dutyname',
        'code': 'CODEX', 'service': 'Servicename', 'location': 'Placename', 'people': 'Person 0', 'rank': 'Rankname', 'programme': 'Programmename', 'tags': 'Tagname', 'lead': '"m":"[A-Z]*L', 'overtime': '"m":"[A-Z]*O',
        'supervisor': '"m":"[A-Z]*[ST]|"s":[0-9]+}', 'open': '"o":2', 'places': r'"q":\[', 'away': '"away"', 'rotations': 'Rotationname', 'targets': 'Goalperiod'}
TEAM = {'rank', 'programme', 'tags', 'away', 'rotations', 'targets', 'places', 'open'}
OF_PEOPLE = {'rank', 'programme', 'tags', 'lead', 'overtime', 'supervisor', 'away', 'rotations', 'targets'}
CODE = """const src = {...input.src, name: id => input.src.schedule.people[id].display_name, away: new Map(input.away.map(([id, d]) => [id, new Set(d)]))};
    return [PAGE_PARTS, input.cases.map(([on, team]) => { const page = pageData(src, on || PAGE_PARTS, team); return {text: embedded(page), page}; })];"""


def source(**more):
    who, period = people(20), days('2026-12-07', 5)
    for p in who.values():
        p.update({'pager': 'SECRET-pager', 'staff_number': 'SECRET-number', 'email': 'SECRET-mail', 'tags': [{'id': 'SECRET-tag-id', 'name': 'Tagname', 'colour': 'teal'}]})
    dims = {'rank': ['Rankname'], 'programme': ['Programmename'], 'tag': ['Tagname']}
    team = [{'person_id': 'p018', 'participation': 'supervisor', 'team_lead': True, 'overtime': True, 'override_reason': 'SECRET-override', 'dims': dims},
            {'person_id': 'p019', 'participation': 'trainee', 'supervisor_person_id': 'p018', 'dims': dims}]
    said = {'start': '03:17', 'hours': 8.4, 'type_name': 'Dutyname', 'type_code': 'CODEX', 'service_name': 'Servicename', 'location_name': 'Placename', 'notes': 'SECRET-note'}
    sessions = [session(0, period[0], team, cover='short', **said), session(1, period[1], team, closed=True, closed_reason='SECRET-reason', **said), session(2, period[2], team, context=True, publication_id='SECRET-publication', **said)]
    return {'src': {'schedule': schedule(sessions, who, period), 'title': 'Own title', 'department': 'Own department', 'period': 'Own period', 'draft': True, 'status': 'Own status', 'by': 'Own author', 'filters': ['Own filter'],
                    'made': '7 Dec 2026, 03:00', 'revision': 14, 'rotations': [{'person_id': p, 'first': period[3], 'last': '2027-02-01', 'name': 'Rotationname', 'hue': 'sky'} for p in ('p018', 'p001')],
                    'targets': [{'person_id': p, 'have': 40, 'amount': 38, 'period': 'Goalperiod'} for p in ('p018', 'p001')], **more},
            'away': [['p019', [period[2], period[3], '2027-01-01']], ['p001', [period[0]]]]}


def built(client_modules, cases, **more):
    return run(client_modules, CODE, {**source(**more), 'cases': cases}, pageData='page_data', embedded='page_data', PAGE_PARTS='page_data')


def test_each_part_switched_off_is_not_in_the_file(client_modules):
    """Once each with every other on. With all on, every one is there to find, so no case passes for want of its word."""
    parts = list(SAID)
    offered, (every, *without) = built(client_modules, [[None, True]] + [[[p for p in parts if p != off], True] for off in parts])
    assert set(offered) == set(parts), 'a part this table does not have'
    assert not [k for k in parts if not re.search(SAID[k], every['text'])], [k for k in parts if not re.search(SAID[k], every['text'])]
    for off, out in zip(parts, without):
        for gone in {off, *(OF_PEOPLE if off == 'people' else ())}:
            # What the status leaves out is counted, and nothing else says closed.
            assert not re.search(SAID[gone], out['text'].replace('1 closed session left out', '')), (off, gone)
        for word in ('SECRET', 'p018', 'p019', 's0', 'Person 001'):
            assert word not in out['text'], (off, word)
    # Nothing on: the days, whose day it is and that it is a draft are all that is left.
    _, (none,) = built(client_modules, [[[], True]])
    assert none['page'] == {'v': 1, 'draft': True, 'made': '7 Dec 2026, 03:00', 'rev': 14, 'zone': 'UTC', 'days': days('2026-12-07', 5), 'weekend': [5, 6], 'week': 0, 'left': 'Filtered: 1 closed session left out', 'kinds': [], 'services': [], 'places': [], 'people': [],
                            'sessions': [{'d': 0}, {'d': 2}]}


def test_a_reader_without_the_team_is_never_given_what_only_planners_see(client_modules):
    """Even when the parts are asked for and the data is at hand: what a role is not offered cannot be switched on."""
    _, (planner, staff) = built(client_modules, [[None, True], [None, False]])
    for part in SAID:
        assert bool(re.search(SAID[part], staff['text'])) is (part not in TEAM), part
    assert re.search(SAID['targets'], planner['text']) and 'Person 018' in staff['text']


def test_a_closed_session_is_left_out_and_the_file_counts_it_where_nothing_may_say_it_is_closed(client_modules):
    _, (on, off) = built(client_modules, [[None, True], [[p for p in SAID if p != 'status'], True]])
    assert ([s.get('x') for s in on['page']['sessions']], on['page']['left']) == ([None, 'closed', 'published'], 'Filtered: Own filter')
    assert ([s.get('x') for s in off['page']['sessions']], off['page']['left']) == ([None, None], 'Filtered: Own filter · 1 closed session left out')
    assert 'w' not in on['page']['sessions'][1]  # who was on a closed session is not said


def test_only_people_on_the_page_and_only_its_days(client_modules):
    """Away, rotations and targets of someone with no session here, and days outside the range, stay out."""
    _, (out,) = built(client_modules, [[None, True]])
    page = out['page']
    assert [p['n'] for p in page['people']] == ['Person 018 Sample', 'Person 019 Sample']
    assert page['away'] == [[1, 2, 3]] and page['rot'] == [[0, 3, 4, 'Rotationname', 'sky']] and page['goal'] == [[0, 40, 38, 'Goalperiod']]
    assert '2027' not in out['text']


@pytest.mark.parametrize('bad', ['</script><script>alert(1)</script>', '<!--<script>', ']]>', 'line\u2028and\u2029end', '&lt;b&gt;', '"\\\'`${x}', 'سلمى \u202eevil'])
def test_no_name_can_end_the_script_it_is_in(client_modules, bad):
    who = people(1); who['p000']['display_name'] = bad
    data = schedule([session(0, '2026-12-07', ['p000'], type_name=bad, service_name=bad, location_name=bad)], who, ['2026-12-07'])
    _, (out,) = built(client_modules, [[None, True]], schedule=data, title=bad, department=bad)
    assert not re.search('[<>&\u2028\u2029]', out['text'])
    read = json.loads(out['text'])
    assert read == out['page'] and read['people'][0]['n'] == read['title'] == read['places'][0] == bad


def test_every_session_stands_under_its_own_day(client_modules):
    """A month with nights, and a zone where the day in UTC is another: each row has the day the Schedule gave it, in order."""
    period = days('2026-12-01', 31)
    who = people(6)
    data = schedule([session(i, d, [f'p{i % 6:03}'], start=('20:00', '00:30', '08:00')[i % 3], hours=10, zone='Asia/Riyadh') for i, d in enumerate(period)], who, period, zone='Asia/Riyadh')
    _, (out,) = built(client_modules, [[None, True]], schedule=data)
    page = out['page']
    assert [page['days'][s['d']] for s in page['sessions']] == period and [s['a'] for s in page['sessions'][:3]] == ['20:00', '00:30', '08:00']
    assert [bool(page['kinds'][s['k']].get('night')) for s in page['sessions'][:3]] == [True, False, False]


FILE = """const page = pageData({...input.src, name: id => input.src.schedule.people[id].display_name}, PAGE_PARTS, true);
    const read = f => readFileSync(new URL(f, input.modules), 'utf8');
    return pageFile(page, input.title, {css: '.x{}', tokens: '', font: '', program: read('csv_text.js') + read('wb_icons.js') + read('ready_views.js') + read('load_bar.js') + read('schedule_page.js')}).then(file => ({file, holds: pageHolds(page)}));"""


def test_the_file_is_closed_and_runs_only_its_own_program(client_modules):
    """One script by its hash and no address at all; the program imports its CSV guard, the app's icons, its ready views and its bar alone and writes no markup from data."""
    hostile = '</title><script>alert(1)</script>'
    who = people(1); who['p000']['display_name'] = hostile
    data = schedule([session(0, '2026-12-07', ['p000'])], who, ['2026-12-07'])
    out = run(client_modules, FILE, {**source(schedule=data), 'title': hostile, 'modules': (client_modules / 'x').as_uri()}, pageData='page_data', pageHolds='page_data', PAGE_PARTS='page_data', pageFile='page_file')
    file = out['file']
    scripts = re.findall(r'<script type="([^"]+)"[^>]*>(.*?)</script>', file, re.S)
    assert [kind for kind, _ in scripts] == ['application/json', 'module'] and file.count('<script') == 2 and file.count('</script') == 2
    program = scripts[1][1]
    digest = base64.b64encode(hashlib.sha256(program.encode()).digest()).decode()
    policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', file)[1]
    assert policy == f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; font-src data:; base-uri 'none'; form-action 'none'"
    assert re.findall(r'(?m)^\s*import\b.*| import\(', program) == ["import { csvText } from './csv_text.js';", "import { wbIcon } from './wb_icons.js';",
                                                                         "import { markOf, plainWords, readyViews } from './ready_views.js';",
                                                                         "import { LOAD_FORMS, LOAD_NUMBERS, loadBar, loadCard, loadNumber, loadText, loadWords, undivided } from './load_bar.js';"]  # the build takes them in
    assert not re.search(r'innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\b|new Function|\bfetch\b|XMLHttpRequest|WebSocket|sendBeacon|\.src\s*=|importScripts', program)
    assert [u for u in re.findall(r'https?://[^\s"\'`<>)]+', file) if u != 'http://www.w3.org/2000/svg'] == []
    assert out['holds']['counts'] == ['1 person', '1 session', '1 day'] and 'names' in out['holds']['holds']


def test_saved_views_are_kept_apart_by_department_under_a_mark_that_names_no_one(client_modules):
    """Pages opened from disk may share one browser store: each department's page has its own mark, and no id is in the file."""
    code = """const page = pageData({...input.src, name: String}, ['people'], false), parts = {css: '', tokens: '', font: '', program: ''};
        return Promise.all(input.scopes.map(scope => pageFile(page, 'Week', parts, scope)));"""
    scopes = ['org-1 dep-1', 'org-1 dep-1', 'org-1 dep-2', 'org-2 dep-1', '']
    files = run(client_modules, code, {'src': source()['src'], 'scopes': scopes}, pageData='page_data', pageFile='page_file')
    marks = [json.loads(re.search(r'id="page-data">(.*?)</script>', file, re.S)[1]).get('store') for file in files]
    assert marks[0] == marks[1] and len({*marks}) == 4 and marks[4] is None and all(len(m) == 12 for m in marks[:4])
    assert not any(x in file for file in files for x in ('org-1', 'org-2', 'dep-1', 'dep-2'))


def test_the_window_says_what_the_file_holds_and_no_more(client_modules):
    code = """const src = {...input.src, name: id => input.src.schedule.people[id].display_name, away: new Map(input.away.map(([id, d]) => [id, new Set(d)]))};
        return input.cases.map(on => pageHolds(pageData(src, on, true)));"""
    every, few = run(client_modules, code, {**source(), 'cases': [list(SAID), ['people', 'duty']]}, pageData='page_data', pageHolds='page_data')
    assert every['counts'] == ['2 people', '3 sessions', '5 days'] and few['counts'] == every['counts'][:1] + ['2 sessions', '5 days']
    assert every['holds'] == ['names', 'times', 'hours', 'duties', 'short codes', 'services', 'locations', 'ranks', 'programmes', 'tags', 'team leads', 'overtime', 'supervision', 'open places', 'places filled',
                              'closed sessions', 'what is published', 'leave days', 'rotations', 'hours targets', 'title', 'department', 'dates', 'status', 'your name', 'when it was made', 'revision']
    assert few['holds'] == ['names', 'duties', 'when it was made', 'revision'] and few['says'] == ['Filtered: 1 closed session left out'] and every['says'] == ['Filtered: Own filter']
    # A place to fill and a location are two things, and never share a word.
    assert {'locations', 'open places', 'places filled'} <= set(every['holds']) and 'places' not in every['holds']


def test_two_people_of_one_name_are_told_apart_and_no_contact_is_in_a_name(client_modules):
    who = people(3)
    for p in who.values():
        p.update({'display_name': 'Same Name', 'pager': '5551', 'staff_number': '777'})
    who['p002']['display_name'] = 'Other Name'
    names = run(client_modules, 'const n = pageNames(input); return ["p000", "p001", "p002"].map(n);', schedule([session(0, '2026-12-07', list(who))], who, ['2026-12-07']), pageNames='page_data')
    assert names == ['Same Name (1)', 'Same Name (2)', 'Other Name']


def test_someone_whose_record_is_gone_is_named_as_on_the_screen_never_by_an_id(client_modules):
    """On a draft, a person who has left since: the screen's words for one without a record, two of them told apart."""
    data = schedule([session(0, '2026-12-07', ['p000', 'gone-1', 'gone-2'])], people(1), ['2026-12-07'])
    text = run(client_modules, 'return embedded(pageData({...input, name: pageNames(input.schedule)}, PAGE_PARTS, true));',
               {**source()['src'], 'schedule': data, 'rotations': [], 'targets': []}, pageData='page_data', pageNames='page_data', embedded='page_data', PAGE_PARTS='page_data')
    assert [p['n'] for p in json.loads(text)['people']] == ['A', 'Unavailable record (1)', 'Unavailable record (2)'] and 'gone-' not in text


@pytest.mark.parametrize('team', [True, False])
def test_the_window_says_what_goes_in_though_no_box_would_lead_one_to_expect_it(client_modules, team):
    """Someone away on a duty is marked with Leave days off, or the file would say they work; a filter names a location with
    Location off. Both are said, and neither where it is not in the file."""
    data = schedule([session(0, '2026-12-07', [{'person_id': 'p018', 'absent': True}, 'p019'], location_name='Placename')], people(20), ['2026-12-07'])
    src = {**source()['src'], 'schedule': data, 'filters': ['Location: Placename', 'by person'], 'left': {'names': ['Placename', 'by person'], 'on': True, 'sessions': ['s0'], 'people': ['p018', 'p019', 'p001']}, 'rotations': [], 'targets': []}
    code = "return input.cases.map(on => { const page = pageData({...input.src, name: String}, on, input.team); return [page, pageHolds(page)]; });"
    (both, said), (marked, one), (neither, none) = run(client_modules, code, {'src': src, 'team': team, 'cases': [['people', 'filters'], ['people', 'location'], ['time', 'location']]}, pageData='page_data', pageHolds='page_data')
    away = 'Marks who is absent on a duty, never why'
    assert said['says'] == [away, 'Filtered: Location: Placename · by person · 2 of 3 people'] and both['places'] == [] and 'away' not in both
    assert [w.get('m') for w in both['sessions'][0]['w']] == ['A', None]
    # Without *Active filters* the page still says that something is left out, by the short line.
    short = 'Filtered: Placename · by person · 2 of 3 people'
    assert one['says'] == [away, short] and marked['left'] == short and none['says'] == [short] and 'w' not in neither['sessions'][0]


def test_a_suggestion_no_one_accepted_is_not_in_the_file(client_modules):
    """An auto-schedule proposal on screen: the file has the draft as it is, with nobody it would add, everybody it would
    take off, and the places open that it would fill. Two people of one name are not told apart from someone only suggested."""
    who = people(20)
    data = schedule([session(0, '2026-12-07', [{'person_id': 'p018', 'proposed_remove': True}, 'p016'], cover='short', open_known=0, open_settled=2, proposed_additions=[{'person_id': 'p017'}, {'person_id': 'p019'}]),
                     session(1, '2026-12-07', [], cover='short', open_known=0, open_settled=1, proposed_additions=[{'person_id': 'p019'}])], who, ['2026-12-07'])
    page, holds, text = run(client_modules, 'const page = pageData({...input, name: pageNames(input.schedule)}, PAGE_PARTS, true); return [page, pageHolds(page), embedded(page)];',
                            {**source()['src'], 'schedule': data, 'rotations': [], 'targets': []}, pageData='page_data', pageNames='page_data', pageHolds='page_data', embedded='page_data', PAGE_PARTS='page_data')
    assert [p['n'] for p in page['people']] == ['Person 018 Sample', 'Alex Kim'] and 'Person 019' not in text
    assert [(s.get('w'), s.get('o'), s.get('x')) for s in page['sessions']] == [([{'p': 0}, {'p': 1}], 2, None), (None, 1, 'none')]
    assert holds['counts'][0] == '2 people'


def test_sessions_are_in_the_order_of_day_and_time_and_the_file_knows_whose_day_it_is(client_modules):
    zone = 'Asia/Riyadh'
    data = schedule([session(i, d, ['p018'], start=t, zone=zone) for i, (d, t) in enumerate([('2026-12-08', '08:00'), ('2026-12-07', '20:00'), ('2026-12-07', '00:30'), ('2026-12-07', '08:00')])],
                    people(20), days('2026-12-07', 2), zone=zone)
    _, (out,) = built(client_modules, [[None, True]], schedule=data)
    assert [(s['d'], s['a']) for s in out['page']['sessions']] == [(0, '00:30'), (0, '08:00'), (0, '20:00'), (1, '08:00')] and out['page']['zone'] == zone


def test_people_kept_back_from_this_reader_are_said_to_be_there(client_modules):
    """No one, people not shown and a count of others are three things, on the page and in the window before it is saved."""
    who = people(20)
    code = "return input.cases.map(schedule => { const page = pageData({...input.src, schedule, name: String}, ['people'], false); return [page.sessions, pageHolds(page).says]; });"
    cases = [schedule([session(0, '2026-12-07', []), session(1, '2026-12-07', ['p018'], hidden_count=2)], who, ['2026-12-07'], people_partial=partial) for partial in (False, True)]
    (whole, told), (part, warned) = run(client_modules, code, {'src': source()['src'], 'cases': cases}, pageData='page_data', pageHolds='page_data')
    others = 'Counts the others on a session, never who'
    assert whole == [{'d': 0, 'x': 'none'}, {'d': 0, 'w': [{'p': 0}], 'more': 2}] and told == [others]
    assert part == [{'d': 0, 'kept': 1}, {'d': 0, 'w': [{'p': 0}], 'more': 2}] and warned == [others, 'Says where people are not shown to you']


def test_a_trainee_without_a_supervisor_is_in_the_file_as_the_sheets_say_it(client_modules):
    """The words the sheets write, with Supervision on; off, nothing of it is in the file and the open place still is."""
    period = days('2026-12-07', 2)
    alone = {'person_id': 'p019', 'participation': 'trainee', 'team_problem': {'words': 'Needs supervisor', 'open': True}}
    pair = [{'person_id': 'p018', 'participation': 'supervisor'}, {'person_id': 'p020', 'participation': 'trainee', 'supervisor_person_id': 'p018'}]
    data = schedule([session(1, period[0], [alone], cover='short'), session(2, period[1], pair)], people(21), period)
    code = """const src = {schedule: input, name: id => input.people[id].display_name, title: '', department: '', period: '', draft: true, status: '', by: '', made: 'now'};
        return [['people', 'supervisor', 'open'], ['people', 'open']].map(on => pageData(src, on, true).sessions);"""
    on, off = run(client_modules, code, data, pageData='page_data')
    assert [[w.get('n') for w in s['w']] for s in on] == [['Needs supervisor'], [None, None]] and on[0]['o'] == 2
    assert 'supervisor' not in str(off).lower() and off[0]['o'] == 2


def test_who_fills_no_place_is_marked_on_a_draft_and_only_counted_on_published_paper(client_modules):
    """As on the sheets: a mark at the name where places are counted from a check that holds; from a published rota a number."""
    period = days('2026-12-07', 1)
    on = [{'person_id': 'p018', 'uncounted': True}, 'p019', {'person_id': 'p020', 'participation': 'trainee', 'uncounted': True, 'team_problem': {'words': 'Needs supervisor', 'open': True}}]
    code = """const src = ([extra, more]) => ({schedule: {...input.data, ...extra}, name: id => input.data.people[id].display_name, title: '', department: '', period: '', draft: true, status: '', by: '', made: 'now', ...more});
        return input.cases.map(([on, ...rest]) => { const page = pageData(src(rest), on, true), s = page.sessions[0]; return [s.w.map(w => [w.m || '', w.n || '']), s.u || 0, [page.check || '', page.plan || ''], pageHolds(page).says]; });"""
    draft = schedule([session(1, period[0], on, cover='short')], people(21), period)
    seen = run(client_modules, code, {'data': draft, 'cases': [[['people', 'open'], {}, {}], [['people', 'supervisor', 'places'], {}, {'check': 'Not checked', 'plan': 'Plan B'}], [['people'], {}, {}],
                                                              [['people', 'open', 'status'], {'checked': False}, {'check': 'Check out of date', 'plan': 'Plan B'}], [['people', 'open'], {'tallies': False}, {}]]}, pageData='page_data', pageHolds='page_data')
    marks, none = 'Marks who fills no place, never why', [['', ''], ['', ''], ['', '']]
    assert seen[0] == [[['N', ''], ['', ''], ['N', '']], 0, ['', ''], [marks]]
    assert seen[1] == [[['N', ''], ['', ''], ['TN', 'Needs supervisor']], 0, ['Not checked', ''], [marks]]  # its name goes with Status
    assert seen[2] == seen[4] == [none, 0, ['', ''], []] and seen[3] == [none, 0, ['Check out of date', 'Plan B'], []]
    issued = schedule([session(1, period[0], ['p018', 'p019'], uncounted_people=1)], people(21), period)
    assert run(client_modules, code, {'data': issued, 'cases': [[['people', 'open'], {}, {'draft': False}], [['people'], {}, {'draft': False}]]}, pageData='page_data', pageHolds='page_data') == [
        [[['', '']] * 2, 1, ['', ''], ['Counts who fills no place, never who']], [[['', '']] * 2, 0, ['', ''], []]]


def test_a_published_file_points_at_nobody_either(client_modules):
    """Its number is the sheets' own (test_the_number_on_published_paper_never_points_at_anybody): none under one name of one."""
    at = {'start': '2026-10-05T08:00:00Z', 'end': '2026-10-05T12:00:00Z'}
    def duty(i, who):
        return {'id': i, **at, 'assignment_type_id': 't', 'service_ids': [], 'location_id': '', 'type_snapshot': {'name': 'Clinic', 'definition': {}}, 'participants': [{'id': i + p, 'person_id': p, **at} for p in who]}
    shifts = [duty('s1', ['a']), duty('s2', ['b', 'c'])]
    check = {'findings': [{'code': 'NOT_ELIGIBLE', 'severity': 'error', 'shift_id': i, 'person_id': p, 'message': 'x'} for i, p in (('s1', 'a'), ('s2', 'b'))],
             'coverage': [{'shift_id': i, 'status': 'gap', 'required': n, 'scheduled': n, 'available_eligible': n - 1, 'places_needed': n, 'places_filled': n - 1, 'places_open': 1} for i, n in (('s1', 1), ('s2', 2))]}
    page = run(client_modules, """
        const ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: ['a', 'b', 'c'].map(id => ({id, display_name: 'Person ' + id})), services: [], locations: [], assignment_types: [], categories: [], memberships: [], tags: [], tag_members: []}};
        const schedule = buildPrintData(ctx, {workspace: {id: 'w', status: 'published', validation: input.check, validation_current: true}, shifts: input.shifts}, {mode: 'week', days: ['2026-10-05'], weekStart: 0, label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true});
        return pageData({schedule, name: id => id, title: '', department: '', period: '', draft: false, status: 'Published', by: '', made: 'now', revision: null}, ['people', 'open', 'places'], true).sessions;""",
        {'shifts': shifts, 'check': check}, pageData='page_data', buildPrintData='schedule_print')
    assert [s.get('u', 0) for s in page] == [0, 1] and not any('N' in w.get('m', '') for s in page for w in s['w'])


def test_a_missing_team_lead_or_skill_is_in_the_file_wherever_places_are_said(client_modules):
    """With Open places or Places filled on, whichever: a figure alone would read as a full session. Its people's own words
    are not repeated, unless they are switched off; a reader without the team, and a file without either part, gets none."""
    period = days('2026-12-07', 4)
    alone = {'person_id': 'p019', 'participation': 'trainee', 'team_problem': {'words': 'Needs supervisor'}}
    data = schedule([session(1, period[0], ['p018'], role_known='lead'), session(2, period[1], [alone], role_known='role', role_said=True),
                     session(3, period[2], ['p018'], cover='short', role_known='lead'), session(4, period[3], ['p018'], closed=True, role_known='lead')], people(20), period)
    code = """const src = {schedule: input.data, name: id => id, title: '', department: '', period: '', draft: true, status: '', by: '', made: 'now'};
        return input.cases.map(([on, team]) => { const page = pageData(src, on, team); return [page.sessions.map(s => [s.g || '', s.gs || 0]), pageHolds(page).holds.includes('missing team leads and skills')]; });"""
    lead, skill, none = ['Needs a team lead', 0], 'Needs a skill or supervisor', ['', 0]
    every = ['people', 'supervisor', 'open', 'places', 'status']
    seen = run(client_modules, code, {'data': data, 'cases': [[every, True], [['people', 'places', 'status'], True], [['open', 'supervisor', 'status'], True], [['people', 'supervisor', 'status'], True], [every, False]]},
               pageData='page_data', pageHolds='page_data')
    # An open place comes first, as on the sheets; nobody is asked of a closed session.
    assert seen[0] == [[lead, [skill, 1], none, none], True]
    assert seen[1] == seen[2] == [[lead, [skill, 0], none, none], True]
    assert seen[3] == seen[4] == [[none] * 4, False]


def test_a_published_file_says_that_its_cover_is_not_of_today(client_modules):
    """Whatever is off, and with no figure of places filled from it."""
    period = days('2026-12-07', 1)
    data = schedule([session(1, period[0], ['p018'], cover='short')], people(20), period)
    code = """const src = check => ({schedule: {...input, checked: !check}, name: id => id, title: '', department: '', period: '', draft: false, status: 'Published', by: '', made: 'now', check});
        return [PUBLICATION_CHECK, ''].map(c => { const page = pageData(src(c), ['open', 'places'], true); return [page.check || '', !!page.sessions[0].q, page.sessions[0].o]; });"""
    assert run(client_modules, code, data, pageData='page_data', PUBLICATION_CHECK='export_render') == [['Showing the check from publication', False, 2], ['', True, 2]]


def part_of(person, *spans):
    """Someone who is there for a part of a session: from the first moment to the last, and, with several, only in these."""
    return {'person_id': person, 'start': spans[0][0], 'end': spans[-1][1], **({'segments': [{'start': a, 'end': b} for a, b in spans]} if len(spans) > 1 else {})}


def partly_there():
    """One session each: a part and a day in two parts; 24 and 48 hours; a night that one leaves early and one begins after
    midnight; and the night the clocks go back in London, of which one works 23:00 to 04:00, six hours. The last is there for all of it."""
    zone, at = 'Europe/London', lambda day, clock: f'2026-10-{day}T{clock}:00Z'
    return schedule([
        session(0, '2026-10-20', [part_of('p018', (at(20, '07:00'), at(20, '11:00'))), part_of('p019', (at(20, '07:00'), at(20, '09:00')), (at(20, '13:00'), at(20, '15:00'))), 'p021'], hours=8, zone=zone),
        session(1, '2026-10-21', ['p018'], hours=24, zone=zone, kind=1), session(2, '2026-10-22', ['p019'], hours=48, zone=zone, kind=2),
        session(3, '2026-10-23', [part_of('p018', (at(23, '19:00'), at(23, '22:00'))), part_of('p020', (at(24, '01:00'), at(24, '07:00'))), 'p021'], start='20:00', hours=12, zone=zone, kind=3),
        session(4, '2026-10-24', [part_of('p020', (at(24, '22:00'), at(25, '04:00'))), 'p021'], start='20:00', hours=13, zone=zone, kind=4)], people(22), days('2026-10-20', 6), zone=zone)


def test_who_is_there_for_a_part_has_their_own_times_and_hours_as_on_the_apps_own_sheet(client_modules):
    """Hours and times of every person, against the layout the app prints; and the page keeps the dates a calendar needs."""
    code = """const page = pageData({...input.src, name: pageNames(input.src.schedule)}, input.parts || PAGE_PARTS, true), span = x => `${x.a}–${x.b}${x.z ? ` +${(x.e || 0) - (x.f || 0)}` : ''}`;
        const own = page.people.map((p, i) => { const mine = page.sessions.flatMap(s => (s.w || []).filter(w => w.p === i).map(w => [s, w])); return [p.n, {hours: mine.reduce((a, [s, w]) => a + (w.h ?? s.h), 0), times: mine.map(([s, w]) => (w.v || [s]).map(span))}]; });
        const sheet = buildLayout(input.src.schedule, normaliseLayout({...LAYOUTS.find(l => l.key === 'people').layout, group_by: 'none'})).groups[0].lines;
        return {page, own: Object.fromEntries(own), sheet: Object.fromEntries(sheet.map(l => [l.name, {hours: l.hours, times: [...l.cells.values()].flat().map(i => i.facts.find(f => f.key === 'time').text)}]))};"""
    src = {**source()['src'], 'schedule': partly_there(), 'rotations': [], 'targets': []}
    uses = {'pageData': 'page_data', 'pageNames': 'page_data', 'PAGE_PARTS': 'page_data', 'buildLayout': 'export_layout', 'normaliseLayout': 'export_layout', 'LAYOUTS': 'export_layout'}
    out = run(client_modules, code, {'src': src}, **uses)
    assert {n: x['hours'] for n, x in out['own'].items()} == {n: x['hours'] for n, x in out['sheet'].items()} == {'Person 018 Sample': 31, 'Person 019 Sample': 52, 'Person 020 Sample': 12, 'Person 021 Sample': 33}
    # One stretch reads as on the sheet, which has a day or more in words; several are said each, where the sheet has the first and the last.
    for name, x in out['own'].items():
        assert [t[0] if len(t) == 1 else f'{t[0][:5]}–{t[-1][-5:]}' for t in x['times']] == [re.sub(r' days?$', '', t) for t in out['sheet'][name]['times']], name
    seats = [[{k: v for k, v in w.items() if k != 'p'} for w in s['w']] for s in out['page']['sessions']]
    assert seats[0] == [{'v': [{'a': '08:00', 'b': '12:00'}], 'h': 4}, {'v': [{'a': '08:00', 'b': '10:00'}, {'a': '14:00', 'b': '16:00'}], 'h': 4}, {}]
    assert [(s['a'], s['b'], s.get('e'), s.get('z'), s['h']) for s in out['page']['sessions'][1:3]] == [('08:00', '08:00', 1, 1, 24), ('08:00', '08:00', 2, 1, 48)] and seats[1:3] == [[{}], [{}]]
    # Who leaves before midnight does not work the night; who begins after it has the next day's date.
    assert seats[3] == [{'v': [{'a': '20:00', 'b': '23:00'}], 'h': 3, 'i': 0}, {'v': [{'a': '02:00', 'b': '08:00', 'f': 1, 'e': 1}], 'h': 6}, {}]
    assert seats[4] == [{'v': [{'a': '23:00', 'b': '04:00', 'e': 1}], 'h': 6}, {}]
    # Switched off, neither is in the file by another way.
    bare = run(client_modules, code.split('const own')[0] + 'return page;', {'src': src, 'parts': ['people', 'duty']}, **uses)
    assert not re.search(r'"[vhiabefz]":', json.dumps(bare['sessions']))


def test_the_departments_own_marks_go_with_the_file(client_modules):
    """A renamed or hidden mark reads on the page as it does in the app: one registry, and only the marks somebody has."""
    code = """configureLegendMarks([{key: 'lead', short: 'IC', label: 'In charge'}, {key: 'ot', on: false}]);
        return pageData({...input.src, name: String}, PAGE_PARTS, true);"""
    who = [{'person_id': 'p000', 'team_lead': True, 'overtime': True}, {'person_id': 'p001', 'participation': 'trainee'}, {'person_id': 'p002', 'external': True}]
    page = run(client_modules, code, source(schedule=schedule([session(0, '2026-12-07', who)], people(3), ['2026-12-07'])), pageData='page_data', PAGE_PARTS='page_data', configureLegendMarks='dom')
    assert page['marks'] == {'L': ['IC', 'In charge', 'indigo'], 'T': ['TR', 'Trainee', 'violet'], 'E': ['E', 'External', 'slate']}
    assert [w.get('m') for w in page['sessions'][0]['w']] == ['L', 'T', 'E']


def test_ranks_go_in_the_departments_order_and_the_afternoon_begins_where_it_does_there(client_modules):
    """Only the ranks of people on the page, in the order of the catalogue; noon only where the department has another."""
    who = [{'person_id': 'p000', 'dims': {'rank': ['Resident'], 'programme': [], 'tag': []}}, {'person_id': 'p001', 'dims': {'rank': ['Consultant'], 'programme': [], 'tag': []}}]
    day = '2026-12-07'
    for start, noon in (('12:00', None), ('13:30', '13:30')):
        data = schedule([session(0, day, who, part={'key': 'A', 'name': 'Afternoon', 'start': start})], people(2), [day])
        src = {**source(schedule=data)['src'], 'ranks': ['Consultant', 'Unused rank', 'Resident']}
        page = run(client_modules, "return pageData({...input.src, name: String}, PAGE_PARTS, true);", {'src': src}, pageData='page_data', PAGE_PARTS='page_data')
        assert page['ranks'] == ['Consultant', 'Resident']
        assert page.get('noon') == noon
    without = run(client_modules, "return pageData({...input.src, name: String}, ['people', 'time'], true);", {'src': src}, pageData='page_data')
    assert 'ranks' not in without
