"""The web page and the chosen sheets follow a search in People: whoever has no row there is only counted (the real compiled
client in Node, over one draft with a night, a trainee and their supervisor)."""
import json

from .export_layout_support import run

NAMES = {'a': 'Alpha', 'b': 'Beta', 'c': 'Gamma', 'd': 'Delta'}
LAYOUTS = ['services', 'days', 'calendar', 'people', 'bars', 'totals', 'list']


def duty(i, day, start, end, who, last=None):
    at = {'start': f'2026-10-0{day}T{start}:00:00Z', 'end': f'2026-10-0{last or day}T{end}:00:00Z'}
    return {'id': i, **at, 'assignment_type_id': 't', 'location_id': 'l', 'service_ids': ['v'], 'type_snapshot': {'name': 'Clinic', 'definition': {'code': 'CL'}},
            'participants': [{'id': f'{i}{p}', 'person_id': p, **at, **extra} for p, extra in who.items()]}


# Alpha is supervised by Beta and works a night with Gamma; Delta is alone; nobody is on the last one.
ROTA = [duty('s1', 5, '08', '16', {'a': {'participation': 'trainee', 'supervisor_person_id': 'b'}, 'b': {'participation': 'supervisor'}}),
        duty('s2', 6, '21', '07', {'a': {}, 'c': {}}, last=7), duty('s3', 7, '08', '16', {'d': {}}), duty('s4', 7, '09', '12', {})]
CHECK = {'findings': [], 'coverage': [{'shift_id': s['id'], 'status': 'covered', 'required': 2, 'scheduled': 2, 'available_eligible': 2, 'places_needed': 2, 'places_filled': 2, 'places_open': 0} for s in ROTA[:2]]}
SHEETS = """
    const names = Object.entries(input.names), ctx = {me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}}, catalogues: {people: names.map(([id, n]) => ({id, display_name: n + ' Sample', short_code: 'QX' + id})),
        services: [{id: 'v', name: 'Ward'}], locations: [{id: 'l', name: 'Room'}], assignment_types: [{id: 't', name: 'Clinic'}], categories: [], memberships: [], tags: [], tag_members: []}};
    const said = n => [n.textContent, ...[...n.querySelectorAll('*')].flatMap(x => [...x.attributes || []].map(a => a.value))].join('\\n');
    const whom = whomShown(input.find, ctx.catalogues.people, p => p.short_code, input.hidden ? (s, p) => input.hidden.includes(p.person_id) : null);
    const build = (proposal, shifts = input.rota) =>
        buildPrintData(ctx, {workspace: {id: 'w', status: 'draft', validation: input.check}, shifts}, {mode: 'week', days: ['2026-10-05', '2026-10-06', '2026-10-07'], weekStart: 0,
            label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true, whom, proposal});
    const data = build(input.proposal);
    const left = {names: ['by search'], on: true, sessions: input.rota.map(s => s.id), people: Object.keys(input.names), rows: null};
"""
NEEDS = {'buildPrintData': 'schedule_print', 'whomShown': 'planner_people', 'filteredWords': 'export_filtered'}


def sheets(client_modules, find='', hidden=None, rota=ROTA):
    return run(client_modules, SHEETS + """
        const all = Object.fromEntries(input.keys.map(k => { const l = layout(k), m = x.buildLayout(data, l);
            return [k, [said(r.renderLayout(m).root), x.layoutRows(x.buildLayout(data, x.csvForm(l)), r.markWords).map(z => z.join(' | ')).join('\\n'), filteredWords([{filters: [], left, schedule: data, layout: l}], [])]]; }));
        return {all, sessions: data.sessions.map(s => [s.id, s.participants.map(p => p.person_id), s.hidden_count, s.participants.map(p => p.supervisor_person_id)]), roles: data.sessions[0].participants.map(p => p.participation)};""",
               {'names': NAMES, 'rota': rota, 'check': CHECK, 'find': find, 'hidden': hidden, 'keys': LAYOUTS}, **NEEDS)


def test_a_sheet_names_whom_the_search_in_people_finds_and_counts_the_others(client_modules):
    whole = sheets(client_modules)
    assert whole['sessions'] == [['s1', ['a', 'b'], 0, ['b', None]], ['s2', ['a', 'c'], 0, [None, None]], ['s3', ['d'], 0, [None]], ['s4', [], 0, []]]
    for key, (page, _, line) in whole['all'].items():
        assert all(f'{n} Sample' in page for n in NAMES.values()) and line == '', key  # so a name that is missing below was there to be left out
    for how in ({'find': ' ALPHA '}, {'find': 'qxa'}, {'hidden': ['b', 'c', 'd']}, {'find': 'sample', 'hidden': ['b', 'c', 'd']}):
        got = sheets(client_modules, **how)
        # The night is whole, with one more; a session none of them is on is left out, one nobody is on stays; the supervisor is not pointed at.
        assert got['sessions'] == [['s1', ['a'], 1, [None]], ['s2', ['a'], 1, [None]], ['s4', [], 0, []]], how
        for key, (page, rows, line) in got['all'].items():
            assert 'Alpha Sample' in page and 'Alpha Sample' in rows, (key, how)
            for other in ('Beta', 'Gamma', 'Delta', 'QXb', 'QXc', 'QXd'):
                assert other not in page + rows, (key, how, other)
            # Places are the session's: the line says so where the sheet has them.
            assert line == 'by search · 1 of 4 people · places count everybody', (key, line)
    assert '+1' in got['all']['list'][0] and '+1' in got['all']['services'][0]


def test_a_sheet_says_the_role_on_the_duty_beside_the_supervisor_the_view_shows(client_modules):
    """The role by rank comes as a label beside the stored one, a chosen role is the stored one: a sheet says both alike."""
    def rota(alpha, beta):
        return [duty('s1', 5, '08', '16', {'a': {'supervisor_person_id': 'b', **alpha}, 'b': beta}), *ROTA[1:]]
    chosen, plain = sheets(client_modules), sheets(client_modules, rota=rota({}, {}))
    for alpha in ({'participation': 'staff', 'role_on_duty': 'trainee'}, {'participation': 'trainee'}):
        got = sheets(client_modules, rota=rota(alpha, {'participation': 'staff', 'role_on_duty': 'supervisor'}))
        assert (got['roles'], got['sessions'][0]) == (['trainee', 'supervisor'], ['s1', ['a', 'b'], 0, ['b', None]])
        assert got['all'] == chosen['all'] != plain['all']  # so a sheet that lost the role would differ
        found = sheets(client_modules, 'alpha', rota=rota(alpha, {'participation': 'staff', 'role_on_duty': 'supervisor'}))
        assert (found['roles'], found['sessions'][0]) == (['trainee'], ['s1', ['a'], 1, [None]])  # still a trainee, whose supervisor is not named


def test_a_view_hides_whoever_is_only_in_groups_it_hides(client_modules):
    """Where each group has its own people (People, Grid); a Board or a List names everybody on a session it keeps."""
    got = run(client_modules, """
        const keys = {a: ['r1'], b: ['r2'], c: ['r1', 'r2'], d: ['']}, dims = {keys: (_, s, p) => keys[p.person_id]};
        return input.map(view => { const hides = hidesPeople({dims, view: {hiddenGroups: [], status: [], ...view}}); return hides && Object.keys(keys).filter(id => hides({}, {person_id: id})); });""",
              [{'layout': 'people', 'group': 'rank', 'hiddenGroups': ['r2']}, {'layout': 'grid', 'group': 'rank', 'hiddenGroups': ['r1', '']}, {'layout': 'grid', 'group': 'rank', 'hiddenGroups': ['r1', 'r2']},
               {'layout': 'board', 'group': 'rank', 'hiddenGroups': ['r2']}, {'layout': 'people', 'group': 'service', 'hiddenGroups': ['r2']}, {'layout': 'people', 'group': 'rank'}, {'layout': 'people', 'group': 'none', 'hiddenGroups': ['r2']}],
              hidesPeople='wb_schedule')
    assert got == [['b'], ['a', 'd'], ['a', 'b', 'c'], None, None, None, None], json.dumps(got)


def test_the_interactive_page_holds_only_whom_people_shows(client_modules):
    """The others are nowhere in the object: no name, code, rank or place in a list; the night has one more, the trainee no supervisor to point at."""
    def page(**how):
        return run(client_modules, SHEETS + """
            const rows = {away: new Map(names.map(([id]) => [id, new Set(['2026-10-06'])])), targets: names.map(([id]) => ({person_id: id, have: 8, amount: 40, period: 'Week'})), rotations: names.map(([id, n]) => ({person_id: id, first: '2026-10-05', last: '2026-10-07', name: 'Block ' + n, hue: 'sky'}))};
            const page = pageData({schedule: data, title: 'Week', department: 'Dept', period: '5–7 Oct', draft: true, status: 'Draft', by: 'Me', made: 'now', revision: 1, left, filters: ['by search'], name: pageNames(data), ...rows}, PAGE_PARTS, true);
            return {text: embedded(page), page, says: pageHolds(page).says};""",
                   {'names': NAMES, 'rota': ROTA, 'check': CHECK, 'find': '', 'hidden': None, **how}, buildPrintData='schedule_print', whomShown='planner_people',
                   pageData='page_data', pageNames='page_data', pageHolds='page_data', PAGE_PARTS='page_data', embedded='page_data')
    whole = page()
    assert all(f'{n} Sample' in whole['text'] and f'Block {n}' in whole['text'] for n in NAMES.values()) and whole['page']['left'] == 'Filtered by search'
    line = 'Filtered by search · 1 of 4 people · places count everybody'
    for how in ({'find': 'ALPHA'}, {'hidden': ['b', 'c', 'd']}):
        got = page(**how)
        assert not [n for n in ('Beta', 'Gamma', 'Delta', 'QX', 'ALPHA') if n in got['text']], (how, got['text'])
        assert [p['n'] for p in got['page']['people']] == ['Alpha Sample'], how
        assert [([w['p'] for w in s.get('w', [])], s.get('more'), s.get('e')) for s in got['page']['sessions']] == [([0], 1, None), ([0], 1, 1), ([], None, None)], how
        assert not any('s' in w for s in got['page']['sessions'] for w in s.get('w', [])), how
        assert (len(got['page']['away']), len(got['page']['rot']), len(got['page']['goal'])) == (1, 1, 1), how
        assert got['page']['left'] == line and line in got['says'], how


def told_everywhere():
    """The same draft where those left out also stand in findings, absences, notes, a closure, the lead's place and a suggestion."""
    text = json.dumps({'names': NAMES, 'rota': ROTA})
    for k, name in NAMES.items():
        for old in (f'"{k}": ', f'"person_id": "{k}"', f'"supervisor_person_id": "{k}"'):
            text = text.replace(old, old.replace(f'"{k}"', f'"id-{name.lower()}"'))
    given = json.loads(text)
    said = 'Alpha Sample and Beta Sample overlap, Gamma Sample is off, Delta Sample wrote this'
    for s in given['rota']:
        s |= {'notes': said, 'note': said, 'cancellation_reason': said, 'attributes': {'note': said}}
        s['absence_reports'] = [{'person_id': p['person_id'], 'assignment_id': p['id'], 'request_id': 'req', 'status': 'submitted', 'note': said} for p in s['participants'] if p['person_id'] != 'id-alpha']
        for p in s['participants']:
            p |= {'id': 'seat-of-' + p['person_id'], 'team_lead': p['person_id'] != 'id-alpha', 'notes': said}
    given['rota'][1]['participants'][0]['participation'] = 'trainee'  # with nobody to supervise them: a sheet says so in words
    codes = ('SUPERVISION_PAIRING', 'LEAD_GAP', 'TIME_OVERLAP', 'COVERAGE_GAP', 'LEAD_NOT_QUALIFIED', 'UNAVAILABLE')
    check = {**CHECK, 'findings': [{'code': c, 'severity': 'error', 'shift_id': s['id'], 'person_id': p['person_id'], 'message': said, 'detail': {'person_ids': list(given['names']), 'note': said}}
                                   for c in codes for s in given['rota'] for p in s['participants']]}
    return {**given, 'check': check, 'proposal': {'additions': [{'shift_id': 's1', 'participant': {'person_id': 'id-delta'}}, {'shift_id': 's2', 'participant': {'person_id': 'id-alpha'}}], 'removals': []}}


def test_nobody_left_out_is_in_any_byte_of_a_saved_sheet(client_modules):
    """Not as a finding's words, a title or label, an absence, a note, a team lead, a suggestion or an id: the web page of every sheet with
    every field and part on, what is drawn with all its attributes, and the data. The control: with nobody left out, the same files name them all."""
    given = told_everywhere()

    def files(find):
        return run(client_modules, SHEETS + """
            const include = ['title', 'period', 'status', 'key', 'filters', 'page_numbers', 'printed_by', 'signature'], out = {};
            return (async () => { for (const k of input.keys) { const base = layout(k), l = layout(k, {properties: x.fieldsOf(base).map(f => ({key: f.key, on: true}))});
                const src = {title: 'Week', department: 'Dept', period: '5–7 Oct', status: 'Rota', draft: true, by: 'Me', filters: ['by search'], left, schedule: data, layout: l, view: null, days: {asked: data.days, shown: data.days}};
                const root = r.renderLayout(x.buildLayout(data, l)).root;
                // Bars are measured in a browser before they are written: here as they are drawn, by the file's own writer.
                out[k] = [k === 'bars' ? r.markup(root) : await htmlOf([src], {...p.STANDARD, include, layout: l}, () => false), said(root), layoutCsv([src], include)]; } return out; })();""",
                   {**given, 'find': find, 'hidden': None, 'keys': LAYOUTS}, **NEEDS, htmlOf='schedule_export', layoutCsv='schedule_export')
    for key, both in files('').items():
        assert all(f'{n} Sample' in text for text in both for n in NAMES.values()), key
    for key, both in files('alpha').items():
        assert key == 'totals' or 'Needs supervisor' in both[1], key  # so a finding's words had their chance
        for text in both:
            assert 'Alpha Sample' in text, key
            assert not [w for n in ('Beta', 'Gamma', 'Delta') for w in (n, f'id-{n.lower()}') if w in text] and 'wrote this' not in text and 'overlap' not in text, key


def test_nobody_left_out_is_in_any_byte_of_the_interactive_page(client_modules):
    """The same people and the same places to stand in, with every part on, and leave, rotations and targets read for everybody."""
    given = told_everywhere()

    def text(find):
        return run(client_modules, SHEETS + """
            const rows = {away: new Map(names.map(([id]) => [id, new Set(data.days)])), targets: names.map(([id]) => ({person_id: id, have: 8, amount: 40, period: 'Week'})),
                rotations: names.map(([id, n]) => ({person_id: id, first: '2026-10-05', last: '2026-10-07', name: 'Block ' + n, hue: 'sky'}))};
            const page = pageData({schedule: data, title: 'Week', department: 'Dept', period: '5–7 Oct', draft: true, status: 'Rota', by: 'Me', made: 'now', revision: 1, left, filters: ['by search'], name: pageNames(data), ...rows}, PAGE_PARTS, true);
            return pageFile(page, 'Week', {css: '', tokens: '', font: '', program: ''}, 'organisation department');""",
                   {**given, 'find': find, 'hidden': None}, buildPrintData='schedule_print', whomShown='planner_people', pageData='page_data', pageNames='page_data', PAGE_PARTS='page_data', pageFile='page_file')
    whole, one = text(''), text('alpha')
    assert all(f'{n} Sample' in whole and f'Block {n}' in whole for n in NAMES.values())
    assert 'Alpha Sample' in one and 'Block Alpha' in one and 'Needs supervisor' in one
    assert not [w for n in ('Beta', 'Gamma', 'Delta') for w in (n, f'id-{n.lower()}') if w in one] and 'id-alpha' not in one and 'wrote this' not in one and 'overlap' not in one


def test_print_reads_each_proposal_change_once_for_the_selected_sessions(client_modules):
    got = run(client_modules, SHEETS + """
        const trial = (count, selected, stride) => {
            let reads = 0;
            const shifts = Array.from({length: count}, (_, i) => ({...input.rota[0], id: 'd' + i}));
            const changes = shifts.filter((_, i) => i % stride === 0).map(s => ({
                get shift_id() { reads++; return s.id; }, participant: {person_id: 'c'}, assignment_id: 's1a'
            }));
            const {sessions} = build({additions: changes, removals: changes}, shifts.slice(0, selected));
            return [reads, sessions.length, sessions.filter(s => s.participants[0].proposed_remove).length,
                sessions.flatMap(s => s.proposed_additions).length];
        };
        return [trial(1, 1, 1), trial(1500, 1500, 1), trial(1500, 350, 100), trial(1500, 1, 1), trial(1500, 0, 1)];
    """, {'names': NAMES, 'rota': ROTA, 'find': '', 'check': CHECK}, **NEEDS)
    assert got == [[2, 1, 1, 1], [3000, 1500, 1500, 1500], [30, 350, 4, 4], [3000, 1, 1, 1], [0, 0, 0, 0]]


def test_proposal_order_counts_and_hidden_names_match_across_sheets_and_csv(client_modules):
    # A trainee with a hidden supervisor, a second duty, a wholly hidden one, and one outside the selected days.
    rota = [ROTA[0], {**ROTA[1], 'id': '2'}, ROTA[2], duty('s4', 8, '09', '12', {})]
    check = {'findings': [], 'coverage': [{**CHECK['coverage'][0], 'status': 'gap', 'required': 7, 'places_needed': 7, 'places_open': 5}]}
    got = run(client_modules, SHEETS + """
        const add = (shift_id, person_id) => ({shift_id, participant: {person_id}});
        const remove = (shift_id, assignment_id) => ({shift_id, assignment_id});
        const proposal = freeze({
            additions: [add('s1', 'c'), add('2', 'e'), add('s1', 'b'), add('s1', 'e'), add('s1', 'c'),
                        add(2, 'a'), add('s3', 'a'), add('s4', 'a')],
            removals: [remove('s1', 's1a'), remove('s1', 's1a'), remove(2, 's2c')]
        });
        const actual = build(proposal), expected = structuredClone(data);
        const [first, second] = expected.sessions;
        // Five open, four additions (including the hidden person), one distinct removal.
        first.open_places = first.open_known = 2;
        first.participants[0].proposed_remove = true;
        first.proposed_additions = ['c', 'e', 'c'].map(person_id => ({person_id}));
        second.proposed_additions = [{person_id: 'e'}];
        const csv = (schedule, k, include) => layoutCsv(nameOnce([{schedule, layout: layout(k)}]), include);
        const mismatches = input.keys.flatMap(k => [[], ['status']].flatMap(include => {
            const text = csv(actual, k, include);
            return !!text && !text.includes('Beta') && !text.includes('Delta')
                && Buffer.from(text).equals(Buffer.from(csv(expected, k, include))) ? [] : [[k, include]];
        }));
        return {actual, expected, mismatches, changed: csv(actual, 'list', ['status']) !== csv(data, 'list', ['status'])};
    """, {'names': {**NAMES, 'e': 'Écho'}, 'rota': rota, 'check': check, 'find': '', 'hidden': ['b', 'd'], 'keys': LAYOUTS},
              **NEEDS, nameOnce='schedule_print', layoutCsv='schedule_export')
    assert got['actual'] == got['expected']
    sessions = got['actual']['sessions']
    assert [s['id'] for s in sessions] == ['s1', '2']
    assert sessions[0]['hidden_count'] == 1 and sessions[0]['participants'][0]['supervisor_person_id'] is None
    assert got['changed'] and not got['mismatches'], got['mismatches']
