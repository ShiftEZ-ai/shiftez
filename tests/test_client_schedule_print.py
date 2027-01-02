"""Schedule print: paper short labels without titles expanding only for printed-set collisions,
compact Month and Week flow without cutting any printed name, repeated per-page key, off-screen
paper sizing, and one-page fit (compiled client in Node + static print CSS/wiring checks).
Synthetic names only."""
import json
from pathlib import Path
import re
import subprocess

from .export_layout_support import days, people, run, schedule, session
from .test_client_home_rota_strip import HOME_DOM

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
WEB_SRC = ROOT / 'apps/web/src'

# Extend HOME_DOM with deep cloneNode(true), HTMLAnchorElement, and querySelectorAll support for
# comma/attribute selectors used by schedule_print.ts and schedule_export.ts.
PRINT_DOM = HOME_DOM + r"""
globalThis.HTMLAnchorElement = class HTMLAnchorElement extends N {};
globalThis.HTMLTableElement = class HTMLTableElement extends N {};
globalThis.MutationObserver = class { observe(){} disconnect(){} };
"""


def run_node(client_modules, body, payload=None):
    script = (
        PRINT_DOM
        + f"\nconst pl = await import({json.dumps((client_modules / 'person_label.js').as_uri())});"
        + f"\nconst dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        + f"\nconst sp = await import({json.dumps((client_modules / 'schedule_print.js').as_uri())});"
        + f"\nconst se = await import({json.dumps((client_modules / 'schedule_export.js').as_uri())});"
        + f"\nconst pw = await import({json.dumps((client_modules / 'planner_week.js').as_uri())});"
        + f"\nconst pp = await import({json.dumps((client_modules / 'print_presets.js').as_uri())});"
        + "\nconst input = JSON.parse(process.argv[1]);"
        + f"\nconst out = (() => {{{body}}})();"
        + "\nconsole.log(JSON.stringify(out));"
    )
    proc = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(proc.stdout)


def test_paper_labels_strips_titles_expands_collisions_and_preserves_caller_snapshots(client_modules):
    body = r"""
        const P = (id, display_name, extra = {}) => Object.freeze({id, revision: 1, display_name, ...extra});
        const label = Object.freeze({parts: Object.freeze(['short']), honorific: 'dr', separator: 'dot'});
        const by = Object.freeze({parts: Object.freeze(['short']), honorific: 'dr', separator: 'dot'});
        // 16 synthetic people colliding on "M. (test)" plus one non-colliding titled clinician.
        const crowd = Array.from({length: 16}, (_, i) => P(`m${i + 1}`, `Dr. Member ${String(i + 1).padStart(2, '0')} (test)`));
        const unique = P('u1', 'Prof. Clinician Unique');
        const list = Object.freeze([...crowd, unique, crowd[0]]);
        const fn = pl.paperLabels(list, label, by);
        const crowdOut = crowd.map(fn);
        const uniqueOut = fn(unique);

        // Two titled clinicians colliding once titles are stripped, plus a third who shares given + family name.
        const a = P('a', 'Dr. Keiko Al Cooper');
        const b = P('b', 'Prof. Kopofiku Al Cooper');
        const c = P('c', 'Dr. Keiko Iris Al Cooper');
        const d = P('d', 'Dr. Keiko Nico Al Cooper');
        const e = P('e', 'Dr. Nico Miller');
        const team = Object.freeze([a, b, c, d, e]);
        const teamFn = pl.paperLabels(team, label);
        const soloFn = pl.paperLabels(Object.freeze([a, e]), label);

        // Custom department title & particle settings are respected on paper.
        const prevTitles = [...dom.codeRules.titles], prevParticles = [...dom.codeRules.particles];
        dom.codeRules.titles = ['Rev'];
        dom.codeRules.particles = ['Ter'];
        const customA = P('ca', 'Rev Iris Ter Walker');
        const customFn = pl.paperLabels(Object.freeze([customA]), Object.freeze({parts: Object.freeze(['short']), honorific: 'keep'}));
        const customOut = customFn(customA);
        dom.codeRules.titles = prevTitles;
        dom.codeRules.particles = prevParticles;

        return {
            crowdOut,
            crowdUniqueCount: new Set(crowdOut).size,
            uniqueOut,
            teamOut: [a, b, c, d, e].map(teamFn),
            soloOut: [a, e].map(soloFn),
            customOut,
            labelHonorificUnchanged: label.honorific,
            byHonorificUnchanged: by.honorific,
        };
    """
    got = run_node(client_modules, body)
    assert got['crowdUniqueCount'] == 16
    assert all(not n.startswith(('Dr.', 'Prof.')) for n in got['crowdOut'])
    assert got['crowdOut'][0] == 'Member 01 (test)' and got['crowdOut'][15] == 'Member 16 (test)'
    assert got['uniqueOut'] == 'C. Unique'
    assert got['teamOut'] == [
        'Keiko Al Cooper',
        'Kopofiku Al Cooper',
        'Keiko Iris Al Cooper',
        'Keiko Nico Al Cooper',
        'N. Miller',
    ]
    assert got['soloOut'] == ['K. Al Cooper', 'N. Miller']
    assert got['customOut'] == 'I. Ter Walker'
    assert got['labelHonorificUnchanged'] == 'dr'
    assert got['byHonorificUnchanged'] == 'dr'


def test_render_schedule_print_only_expands_collisions_within_printed_set_and_never_mutates(client_modules):
    body = r"""
        const deepFreeze = o => {
            if (!o || typeof o !== 'object') return o;
            Object.freeze(o);
            for (const v of Object.values(o)) deepFreeze(v);
            return o;
        };
        const props = [
            {key: 'label', on: true}, {key: 'time', on: true}, {key: 'lead', on: true, form: 'chip'},
            {key: 'overtime', on: true, form: 'chip'}, {key: 'supervisor', on: true, form: 'tree'},
            {key: 'open', on: true, form: 'chip'},
        ];
        const people = {
            p1: {id: 'p1', display_name: 'Dr. Keiko Al Cooper'},
            p2: {id: 'p2', display_name: 'Prof. Kopofiku Al Cooper'},
            p3: {id: 'p3', display_name: 'Dr. Nico Miller'},
        };
        const mkShift = (id, day, participants) => ({
            id, day, start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`,
            time: '08:00–12:00', hours: '4 h', type_id: 'dt1', type_name: 'Clinic A', type_code: 'CA',
            service_ids: ['sv1'], service_name: 'Service Alpha', location_id: 'loc1', location_name: 'Room 1',
            colour: 'teal', colour_key: {key: 'c:t:dt1', label: 'Clinic A', colour: 'teal'},
            participants,
        });
        const base = {
            days: ['2026-10-05', '2026-10-06'], week_start: 0, weekend_days: [4, 5], timezone: 'UTC',
            people, label: {parts: ['short'], honorific: 'dr'}, group_by: 'service', then_by: 'none',
            sort_by: 'time', colour_by: 'type', properties: props, staffing: false, checked: true, checks: true,
        };
        // p2 is in data.people catalogue and on a session OUTSIDE data.days (2026-10-12), NOT in the printed set.
        const soloWeekData = deepFreeze({
            ...base, mode: 'week',
            sessions: [
                mkShift('s1', '2026-10-05', [{id: 'a1', person_id: 'p1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z'}]),
                mkShift('s-out', '2026-10-12', [{id: 'a2', person_id: 'p2', start: '2026-10-12T08:00:00Z', end: '2026-10-12T12:00:00Z'}]),
            ],
        });
        const soloWeek = sp.renderSchedulePrint(soloWeekData);
        const soloNames = soloWeek.root.querySelectorAll('.pchip-name').map(n => n.textContent);

        // When both p1 and p2 are on sessions inside data.days (Month mode), they collide and expand while p3 stays compact.
        const clashMonthData = deepFreeze({
            ...base, mode: 'month',
            sessions: [
                mkShift('s1', '2026-10-05', [
                    {id: 'a1', person_id: 'p1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z', participation: 'supervisor', team_lead: true},
                    {id: 'a2', person_id: 'p2', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z', participation: 'trainee', supervisor_person_id: 'p1'},
                    {id: 'a3', person_id: 'p3', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z', participation: 'trainee', supervisor_person_id: 'p1'},
                ]),
            ],
        });
        const clashMonth = sp.renderSchedulePrint(clashMonthData);
        const clashNames = clashMonth.root.querySelectorAll('.pchip-name').map(n => n.textContent);
        const branches = clashMonth.root.querySelectorAll('.sp-branch').map(n => n.textContent);

        return {
            soloInView: soloWeek.sessionsInView,
            soloRendered: soloWeek.sessionsRendered,
            soloNames,
            clashInView: clashMonth.sessionsInView,
            clashRendered: clashMonth.sessionsRendered,
            clashNames,
            branches,
            monthHeads: clashMonth.root.querySelectorAll('.wk-head').length,
            monthRepeatedBands: clashMonth.root.querySelectorAll('.mo-wk').length,
        };
    """
    got = run_node(client_modules, body)
    assert got['soloInView'] == 1 and got['soloRendered'] == 1
    # p2 is not in the printed set, so p1 must remain compact "K. Al Cooper" (never falsely expanded).
    assert got['soloNames'] == ['K. Al Cooper']
    assert got['clashInView'] == 1 and got['clashRendered'] == 1
    assert got['clashNames'] == ['Keiko Al Cooper', 'Kopofiku Al Cooper', 'N. Miller']
    assert got['branches'] == ['├', '└']
    assert got['monthHeads'] == 1 and got['monthRepeatedBands'] == 0


def test_the_week_and_month_print_name_someone_without_a_record_as_the_screen_does(client_modules):
    """Ended or deactivated since, and still on the draft: the screen's words, two told apart, and never an id."""
    who = people(19)
    on = ['p018', {'person_id': 'gone-1', 'participation': 'supervisor'}, {'person_id': 'gone-2', 'participation': 'trainee', 'supervisor_person_id': 'gone-1'}]
    data = schedule([session(1, '2026-12-07', on), session(2, '2026-12-08', ['p018'], proposed_additions=[{'person_id': 'gone-2'}])], who, days('2026-12-07', 7))
    props = [{'key': k, 'on': True} for k in ('label', 'time', 'open')] + [{'key': 'supervisor', 'on': True, 'form': 'tree'}]
    body = """return input.map(data => { const {root} = sp.renderSchedulePrint(data), said = [];
        for (const n of [root, ...root.querySelectorAll('*')]) for (const k of ['aria-label', 'title', 'data-tip']) said.push(n.getAttribute?.(k) || '');
        return [root.textContent, said.join(' ')]; });"""
    cases = [{**data, 'mode': mode, 'properties': props, 'label': {'parts': [part], 'honorific': 'none'}} for mode in ('week', 'month') for part in ('full', 'short', 'code')]
    for text, said in run_node(client_modules, body, cases):
        assert 'Unavailable record (1)' in text and 'Unavailable record (2)' in text and 'gone-' not in text + said


def test_the_week_and_month_print_in_parts_tells_people_apart_once(client_modules):
    """Each week on its own page, or one wide week cut into day ranges: two leavers keep their own number on every part."""
    week, later = days('2026-12-07', 7), days('2026-12-14', 7)
    parts = [schedule([session(1, week[0], ['gone-1']), session(2, week[4], ['gone-2'])], {}, week), schedule([session(3, later[0], ['gone-2'])], {}, later)]
    body = """const [one, two] = sp.nameOnce(input.map(data => ({data}))).map(x => x.data);
        return ['week', 'month'].map(mode => [{...one, days: one.days.slice(0, 3)}, {...one, days: one.days.slice(3)}, two].map(d => sp.renderSchedulePrint({...d, mode}).root.textContent));"""
    props = [{'key': k, 'on': True} for k in ('label', 'time')]
    for shown in run_node(client_modules, body, [{**p, 'properties': props} for p in parts]):
        assert [[f'Unavailable record ({n})' in text for n in (1, 2)] for text in shown] == [[True, False], [False, True], [False, True]]


def test_agenda_names_uses_paper_labels_only_when_printing(client_modules):
    body = r"""
        pl.useLabel(() => ({parts: ['short'], honorific: 'dr'}));
        const p1 = {id: 'p1', revision: 1, display_name: 'Dr. Keiko Al Cooper'};
        const p2 = {id: 'p2', revision: 1, display_name: 'Prof. Kopofiku Al Cooper'};
        const p3 = {id: 'p3', revision: 1, display_name: 'Dr. Nico Miller'};
        const people = new Map([[p1.id, p1], [p2.id, p2], [p3.id, p3]]);
        const sessions = [{id: 's1', participants: [{person_id: 'p1'}, {person_id: 'p2'}, {person_id: 'p3'}]}];
        pw.weekView.forPrint = false;
        const onScreen = pw.agendaNames(sessions, people, pl.displayName);
        const screenOut = [p1, p2, p3].map(onScreen);
        pw.weekView.forPrint = true;
        const onPaper = pw.agendaNames(sessions, people, pl.displayName);
        const paperOut = [p1, p2, p3].map(onPaper);
        pw.weekView.forPrint = false;
        return {screenOut, paperOut};
    """
    got = run_node(client_modules, body)
    # Screen keeps configured honorifics; p1 ("Dr. K. Al Cooper") and p2 ("Prof. K. Al Cooper") differ by title on screen.
    assert got['screenOut'] == ['Dr. K. Al Cooper', 'Prof. K. Al Cooper', 'Dr. N. Miller']
    # Paper strips honorifics first, so p1 and p2 collide on "K. Al Cooper" and expand while p3 stays "N. Miller".
    assert got['paperOut'] == ['Keiko Al Cooper', 'Kopofiku Al Cooper', 'N. Miller']


def test_page_key_repeats_per_page_filters_symbols_and_never_mutates_legends(client_modules):
    body = r"""
        const key = dom.legend('Key');
        const p1 = dom.el('div', {});
        const p2 = dom.el('div', {});
        const wk1 = dom.el('span', {}), wk2 = dom.el('span', {});
        const tm1 = dom.el('span', {}), op2 = dom.el('span', {});
        const dt1 = dom.el('span', {}), td1 = dom.el('span', {});
        key.mark(wk1, 'weekend', 'lg-weekend', 'Weekend', 4);
        key.mark(wk2, 'weekend', 'lg-weekend', 'Weekend', 4);
        key.mark(tm1, 'team', dom.el('span', {class: 'sp-branch'}, '└'), 'Supervision team', 2);
        key.mark(op2, 'open', dom.el('span', {class: 'pchip gap'}, '+1'), 'Open place', 3);
        key.mark(dt1, 'c:t:dt1', 'duty-teal', 'Clinic A', 0);
        key.mark(td1, 'today', 'lg-today', 'Today', 5);
        p1.append(wk1, tm1, dt1, td1);
        p2.append(wk2, op2);
        key.follow([p1, p2]);
        // Simulate screen "+N" overflow hiding a legend entry on screen.
        const itemsBefore = key.root.querySelectorAll('li[data-lg-entry]');
        itemsBefore[0].hidden = true;
        const beforeCount = itemsBefore.length;

        const keyP1Week = se.pageKey([key.root], p1, true);
        const keyP2Week = se.pageKey([key.root], p2, true);
        const keyP1Month = se.pageKey([key.root], p1, false);
        const keysOf = k => k ? k.querySelectorAll('li[data-lg-entry]').map(li => li.dataset.lgK) : [];
        const anyHidden = k => k ? k.querySelectorAll('li[data-lg-entry]').some(li => li.hidden) : false;

        return {
            p1Week: keysOf(keyP1Week),
            p2Week: keysOf(keyP2Week),
            p1Month: keysOf(keyP1Month),
            p1Hidden: anyHidden(keyP1Week),
            sourceCountUnchanged: key.root.querySelectorAll('li[data-lg-entry]').length === beforeCount,
            sourceHiddenUnchanged: key.root.querySelectorAll('li[data-lg-entry]')[0].hidden === true,
        };
    """
    got = run_node(client_modules, body)
    # Page 1 and Page 2 each get their own repeated key filtered to the marks drawn on that page; today is dropped.
    assert 'team' in got['p1Week'] and 'weekend' in got['p1Week']
    assert 'open' not in got['p1Week'] and 'c:t:dt1' not in got['p1Week'] and 'today' not in got['p1Week']
    assert 'open' in got['p2Week'] and 'weekend' in got['p2Week'] and 'team' not in got['p2Week']
    # Month keeps duty-type entries (dropDutyTypes = false).
    assert 'c:t:dt1' in got['p1Month'] and 'today' not in got['p1Month']
    assert got['p1Hidden'] is False
    assert got['sourceCountUnchanged'] is True and got['sourceHiddenUnchanged'] is True


def test_schedule_export_offscreen_host_sets_paper_vars_and_guards_fit_page(client_modules):
    src = (WEB_SRC / 'schedule_export.ts').read_text(encoding='utf-8')
    # Offscreen measurement host must receive --pw, --ph, --pm so header and repeated footer key heights
    # are measured at the exact paper width and margins rather than unconstrained auto width.
    assert re.search(r'setPageVars\(host,\s*box\)', src) or (
        "host.style.setProperty('--pw'" in src and "host.style.setProperty('--ph'" in src
    ), 'Offscreen measurement host must receive paper --pw/--ph/--pm variables'
    assert 'if(room<=0)return {zoom:floor,hitFloor:true};' in src, 'zoomOf must guard non-positive room'

    # Exercise fitZoom + floorOf + dayRanges + plan for one-page fit and compact multi-page budgeting.
    body = r"""
        const fit = se.fitZoom(0.95, 620, k => 780 * k);
        const plan2 = se.plan(
            {units: [{kind:'head'}, {kind:'group'}, {kind:'row'}, {kind:'row'}, {kind:'group'}, {kind:'row'}],
             heights: [28, 24, 180, 180, 24, 180], pre: 0, post: 0, after: false},
            {first: 500, next: 560}, true, () => false,
        );
        const days = se.daysFrom('2026-10-05', '2026-10-18');
        const split = se.dayRanges(days, 7, 0);
        return {
            fitFitsRoom: 780 * fit <= 620.01,
            floorDefault: se.floorOf(undefined),
            planPages: plan2.length,
            planCarry: plan2[1]?.carry ?? -1,
            splitLengths: split.map(r => r.length),
            wallPresetScale: pp.BUILT_INS.find(b => b.id === 'builtin:wall')?.print.scale,
        };
    """
    got = run_node(client_modules, body)
    assert got['fitFitsRoom'] is True
    assert got['floorDefault'] == 0.8
    assert got['planPages'] == 2 and got['planCarry'] == -1
    assert got['splitLengths'] == [7, 7]
    assert got['wallPresetScale'] == 'fit_page'


def test_print_css_and_views_prevent_name_clipping_and_share_paper_labels():
    css = '\n'.join(
        (APP_CSS.parent / name).read_text(encoding='utf-8')
        for name in ('app.css', 'export_print.css')
    )
    # Month paper grid must use minmax(min-content,1fr) so long unbroken names never clip across day columns.
    assert '.sp-month{grid-template-columns:repeat(var(--days),minmax(min-content,1fr));min-width:min-content;' in css
    # Week paper grid must allow ultra-long single-word names to widen a column instead of clipping while keeping --wk-col.
    assert '.export-body .sp-week{grid-template-columns:var(--wk-head) repeat(var(--days),minmax(min-content,1fr));min-width:min-content;' in css
    assert '.export-body .sp-week :is(.wk-day,.sp-cell){min-width:var(--wk-col)}' in css
    # Every pill on paper (including gap pills) must reset overflow:visible and text-overflow:clip.
    assert '.export-body .pchip{white-space:normal;height:auto;overflow:visible;text-overflow:clip}' in css
    # Timeline/Counts and People grids must both wrap person row names without clipping on paper.
    assert '.export-body .people-grid .pg-name :is(strong,small,.truncate){white-space:normal;overflow:visible;text-overflow:clip;overflow-wrap:normal;word-break:normal;hyphens:manual}' in css
    # Compact side-by-side pill flow on Week paper cells and unclipped whole-word wrapping on sp-pchip.
    assert '.export-body .wk-cell{flex-direction:row;flex-wrap:wrap;align-items:flex-start;align-content:flex-start}' in css
    assert '.export-body .sp-pchip .pchip-name{display:inline;white-space:normal;overflow:visible;text-overflow:clip;overflow-wrap:normal;word-break:normal;hyphens:manual}' in css
    # Repeated footer-baseline key never shows screen "+N" overflow.
    assert '.export-key .view-legend .lg-more{display:none}' in css

    # Every schedule renderer shares paperLabels from person_label.ts when printing.
    for filename in ('schedule_print.ts', 'planner_people.ts', 'planner_week.ts', 'schedule_grid.ts', 'schedule.ts'):
        text = (WEB_SRC / filename).read_text(encoding='utf-8')
        assert 'paperLabels' in text, f'{filename} must use single-source paperLabels for print'


def test_paper_counts_everyone_as_the_screen_does_and_breaks_only_words_no_day_can_hold(client_modules):
    """Four people for three places print as 4/3 over, and a day short in one session stays short while another has too many."""
    long_word, kept = 'Wolfeschlegelsteinhausenbergerdorff', 'Papadimitriou-Konstantinopoulou'
    body = r"""
        const N = Object.getPrototypeOf(dom.el('span')).constructor;
        if (!('childNodes' in N.prototype)) Object.defineProperty(N.prototype, 'childNodes', {get() { return [...this.kids]; }, configurable: true});
        if (!('nodeType' in N.prototype)) Object.defineProperty(N.prototype, 'nodeType', {get() { return this.tag === '#text' ? 3 : 1; }, configurable: true});
        const cover = (required, available, open = 0) => ({required, available, open_places: open});
        const session = (id, day, service, more) => ({id, day, start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`, time: '08:00–12:00', hours: '4 h',
            type_id: 't', type_name: 'Clinic', type_code: 'C', service_ids: [service], service_name: service, location_id: 'l', location_name: 'Room', colour: 'teal',
            participants: [{id: 'a' + id, person_id: 'p1', start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`}], ...more});
        const days = ['2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08'];
        const built = sp.renderSchedulePrint({mode: 'week', days, week_start: 0, weekend_days: [4, 5], timezone: 'UTC',
            people: {p1: {id: 'p1', display_name: input.long + ' ' + input.kept}}, label: {parts: ['full'], honorific: 'none'}, group_by: 'service', then_by: 'none', sort_by: 'time', colour_by: 'type',
            properties: [{key: 'label', on: true}, {key: 'open', on: false}], staffing: true, checked: true, checks: true,
            sessions: [session('1', days[0], 'A', cover(1, 2)), session('2', days[0], 'B', cover(2, 2)), session('3', days[1], 'A', cover(1, 3)), session('4', days[1], 'B', cover(2, 1)),
                session('5', days[2], 'A', cover(1, 1)), session('6', days[3], 'A', {...cover(1, 2), closed: true})]});
        const name = built.root.querySelector('.pchip-name');
        return {heads: built.root.querySelectorAll('.wk-head .wk-day').map(n => [n.querySelector('.wk-cov').textContent, ['short', 'over'].filter(c => n.classList.contains(c)).join()]),
            sums: built.root.querySelectorAll('.wk-sum').map(n => n.textContent), name: name.textContent, breaks: name.querySelectorAll('wbr').length};
    """
    got = run_node(client_modules, body, {'long': long_word, 'kept': kept})
    assert got['heads'] == [['4/3', 'over'], ['4/3', 'short'], ['1/1', ''], ['—', '']]
    assert got['sums'] == ['2/1 over', '3/1 over', '1/1 filled', '—', '2/2 filled', '1/2 short', '—', '—']
    assert got['name'] == f'{long_word} {kept}' and got['breaks'] == 3
    assert '.export-body .sp-week :is(.wk-rowhead-in,.sp-group-title) :is(.clamp-2,small){overflow-wrap:anywhere;min-width:0}' in (APP_CSS.parent / 'export_print.css').read_text(encoding='utf-8')


def test_the_schedules_own_published_paper_points_at_nobody(client_modules):
    """What the Schedule's own views draw for paper: a finding stands at its session, never at a name, but for a missing
    supervisor, as on the sheets. Who fills no place is a number, by the sheets' own count. A check that is out of date
    counts nobody."""
    at = {'start': '2026-10-05T08:00:00Z', 'end': '2026-10-05T12:00:00Z'}

    def duty(i, who):
        return {'id': i, **at, 'participants': [{'id': i + p, 'person_id': p, 'team_lead': p == 'b', **at} for p in who]}
    shifts = [duty('alone', ['a']), duty('pair', ['b', 'c']), duty('same', ['a', 'c']), duty('fine', ['b'])]

    def found(code, shift, person, severity='error'):
        return {'code': code, 'severity': severity, 'shift_id': shift, 'person_id': person, 'message': code}
    findings = [found('NOT_ELIGIBLE', 'alone', 'a'), found('LEAD_NOT_QUALIFIED', 'pair', 'b'), found('RESTRICTION', 'pair', 'c'), found('NOT_ELIGIBLE', 'same', 'a'), found('NOT_ELIGIBLE', 'same', 'c'),
                found('MIN_REST', 'pair', 'c'), found('SUPERVISION_GAP', 'pair', 'c')]
    shifts[3]['double_booking_conflicts'] = [{'code': 'TIME_OVERLAP', 'person_id': 'b'}, {'code': 'UNAVAILABLE', 'person_id': 'b'}]
    data = {'workspace': {'id': 'w', 'status': 'published', 'validation': {'findings': findings, 'coverage': []}}, 'shifts': shifts}
    seen, old, kept = run(client_modules, """
        const was = JSON.stringify(input), say = d => [d.workspace.validation.findings.map(f => [f.code, f.person_id]), d.shifts.map(s => [s.uncounted_people || 0, s.participants.filter(p => p.team_lead).length]), d.shifts[3].double_booking_conflicts.map(c => c.person_id)];
        return [say(publishedPaper(input, true)), say(publishedPaper(input, false)), JSON.stringify(input) === was];""", data, publishedPaper='schedule_print')
    left = [['LEAD_NOT_QUALIFIED', None], ['MIN_REST', None], ['SUPERVISION_GAP', 'c']]
    # One of a pair is a number; everybody, or the only one, would be a name.
    assert seen == [left, [[0, 0], [1, 0], [0, 0], [0, 1]], [None, 'b']]
    assert old == [left, [[0, 0]] * 3 + [[0, 1]], [None, 'b']] and kept
