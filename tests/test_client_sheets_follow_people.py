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
    const data = buildPrintData(ctx, {workspace: {id: 'w', status: 'draft', validation: input.check}, shifts: input.rota}, {mode: 'week', days: ['2026-10-05', '2026-10-06', '2026-10-07'], weekStart: 0,
        label: {parts: ['full'], honorific: 'none'}, checks: true, tallies: true, whom});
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
        return input.map(view => { const hides = hidesPeople({dims, view: {hiddenGroups: [], ...view}}); return hides && Object.keys(keys).filter(id => hides({}, {person_id: id})); });""",
              [{'layout': 'people', 'group': 'rank', 'hiddenGroups': ['r2']}, {'layout': 'grid', 'group': 'rank', 'hiddenGroups': ['r1', '']}, {'layout': 'grid', 'group': 'rank', 'hiddenGroups': ['r1', 'r2']},
               {'layout': 'board', 'group': 'rank', 'hiddenGroups': ['r2']}, {'layout': 'people', 'group': 'service', 'hiddenGroups': ['r2']}, {'layout': 'people', 'group': 'rank'}, {'layout': 'people', 'group': 'none', 'hiddenGroups': ['r2']}],
              hidesPeople='wb_schedule')
    assert got == [['b'], ['a', 'd'], ['a', 'b', 'c'], None, None, None, None], json.dumps(got)
