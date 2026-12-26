"""The sheets of Print or export say who is absent exactly to the readers whose List says it, and never why: the server's own
answer to each reader, through the compiled client."""
import json

import pytest

from .export_layout_support import run
from .governance_support import identity
from .test_schedule_export import issue_rota

PRIVATE = 'Synthetic private explanation'
WORDS = """
    const found = ({people, services, locations}) => ({people: Object.values(people), services: Object.values(services), locations: Object.values(locations)});
    const ctx = {me: {organisation: {timezone: input.timezone, week_start: 0}, department: {}}, catalogues: {...found(input), assignment_types: [], categories: [], memberships: [], tags: [], tag_members: []}};
    const data = {workspace: {id: 'w', status: 'published', validation: null}, shifts: input.shifts};
    const paper = buildPrintData(ctx, data, {mode: 'week', days: input.days, weekStart: 0, label: {parts: ['full'], honorific: 'none'}, checks: false});
    return {list: input.shifts.flatMap(s => [...absentFrom(s, 'published')]), sheets: x.LAYOUTS.map(({key}) => {
        const m = x.buildLayout(paper, layout(key)), d = r.renderLayout(m);
        return [key, [d.root.textContent, ...d.root.querySelectorAll('[aria-label]').map(n => n.getAttribute('aria-label')),
            ...x.layoutRows(x.buildLayout(paper, x.csvForm(layout(key))), r.markWords).map(z => z.join(' | '))].join('\\n')]; })};
"""


@pytest.mark.parametrize('role, colleagues, sees', [('coordinator', False, True), ('staff', False, True), ('staff_two', False, False), ('staff_two', True, False)])
def test_only_a_reader_whose_list_says_absent_reads_it_on_a_sheet(h, client_modules, role, colleagues, sees):
    source, _, both, _ = issue_rota(h)
    identity(h, 'staff_two', ['staff'], person=h.seed['people'][1])
    issued = h.get('coordinator', '/api/publications/' + source['id'])['snapshot']['shifts']
    mine = next(p for s in issued if s['id'] == both for p in s['participants'] if p['person_id'] == h.seed['people'][0])
    h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': source['id'], 'category': 'sick', 'assignment_id': mine['id'],
                                          'reason': PRIVATE, 'note': PRIVATE})
    read = h.get(role, '/api/schedule/sessions?start=2026-10-04&end=2026-10-11' + ('&include_colleagues=true' if colleagues else ''))
    assert both in [s['id'] for s in read['shifts']]
    said = run(client_modules, WORDS, {**{k: read[k] for k in ('people', 'services', 'locations', 'shifts', 'timezone')},
                                       'days': [f'2026-10-{d:02}' for d in range(4, 11)]}, buildPrintData='schedule_print', absentFrom='planner_logic')
    assert said['list'] == ([h.seed['people'][0]] if sees else [])
    for key, words in said['sheets']:
        assert ('absent' in words) == (sees and key != 'totals'), (key, words)
        assert not any(why in words.lower() for why in ('sick', 'leave', 'reported', PRIVATE.lower())), key
