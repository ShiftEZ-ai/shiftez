"""The Week and Month grid keeps the cells an edit does not touch (kept_cells.ts, #4496). Whatever changed, the grid on
screen must equal one drawn from scratch from the same rota, and its controls must act on the rota as it is now."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_schedule import october, settled, show
from .test_browser_schedule_memory import collect

pytestmark = pytest.mark.browser

# A grid in the page, redrawn after each random edit (`steps` of them) as a save redraws it, against one drawn from
# nothing. `kinds` counts the edits, so a run that never tried one of them is no proof of it.
GRID = """async ([unit, seed, steps, stay, watch]) => {
  const m = await window.importBundle('planner_week.js');
  let state = seed; const random = n => {state = (state * 1103515245 + 12345) % 2147483648; return Math.floor(state / 65536) % n;};
  const count = unit === 'month' ? 28 : 7, first = Date.UTC(2026, 9, 4);
  const days = Array.from({length: count}, (_, i) => new Date(first + i * 864e5).toISOString().slice(0, 10));
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null, department: {}},
    catalogues: {people: Array.from({length: 40}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i})), services: [{id: 'v', name: 'Clinic'}, {id: 'u', name: 'Ward'}],
      locations: [{id: 'l', name: 'Room'}, {id: 'k', name: 'Hall'}], memberships: [], categories: [], assignment_types: []}};
  let serial = 0; const seat = (s, extra = {}) => ({id: 'a' + serial++, person_id: 'p' + random(40), start: s.start, end: s.end, participation: 'staff', ...extra});
  const session = i => {const d = days[i % count], s = {id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 3), location_id: i % 2 ? 'l' : 'k', service_ids: [i % 5 ? 'v' : 'u'],
      start: `${d}T0${8 + i % 2}:00:00+02:00`, end: `${d}T13:00:00+02:00`, attributes: {}, type_snapshot: {name: 'Duty ' + (i % 3), definition: {fields: [], requirements: [{minimum: 2}]}}};
    s.participants = [seat(s), seat(s)]; return s;};
  let data = {workspace: {id: 'kept', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-11-30', validation: {findings: [], coverage: [], stale_shift_ids: []}},
    shifts: Array.from({length: count * 6}, (_, i) => session(i)), wishes: []};
  let fresh = true, editable = true, held = null; const selected = new Set(), before = [];
  const patch = (i, f) => {data = {...data, shifts: data.shifts.map((s, n) => n === i ? f(s) : s)};};
  const check = f => {if (!data.workspace.validation) return; data = {...data, workspace: {...data.workspace, validation: f({...data.workspace.validation})}};};
  const any = () => random(data.shifts.length), sid = () => data.shifts[any()].id;
  const EDITS = {
    person: () => patch(any(), s => ({...s, participants: [...s.participants.slice(1), seat(s)]})),
    leaves: () => patch(any(), s => ({...s, participants: s.participants.slice(1)})),
    team: () => patch(any(), s => {const lead = seat(s, {participation: 'supervisor'}); return {...s, participants: [lead, seat(s, {participation: 'trainee', supervisor_person_id: lead.person_id})]};}),
    marks: () => patch(any(), s => ({...s, participants: s.participants.map(p => ({...p, overtime: !p.overtime, team_lead: !p.team_lead}))})),
    lock: () => patch(any(), s => ({...s, locked: !s.locked})),
    closed: () => patch(any(), s => ({...s, cancelled: !s.cancelled, cancellation_reason: 'Fictional'})),
    crowd: () => patch(any(), s => ({...s, participants: Array.from({length: 11}, () => seat(s))})),
    added: () => {const s = session(random(count * 6)); data = {...data, shifts: [...data.shifts, {...s, id: 'n' + serial++}]};},
    removed: () => {const i = any(); data = {...data, shifts: data.shifts.filter((_, n) => n !== i)};},
    finding: () => check(v => ({...v, findings: [...v.findings, {shift_id: sid(), person_id: random(2) ? 'p' + random(40) : null, severity: random(2) ? 'error' : 'warning', code: 'RULE', message: 'Rule ' + random(4)}]})),
    named: () => check(v => {const s = data.shifts[any()], p = s.participants[0]; return p ? {...v, findings: [...v.findings, {shift_id: s.id, person_id: p.person_id, severity: 'error', code: 'RULE', message: 'Named'}]} : v;}),
    cleared: () => check(v => ({...v, findings: v.findings.slice(random(3))})),
    cover: () => check(v => {const id = sid(); return {...v, coverage: [...v.coverage.filter(r => r.shift_id !== id), {shift_id: id, status: 'gap', required: 3, places_needed: 3, places_open: 1, places_filled: 2, available_eligible: 2, scheduled: 2}]};}),
    checking: () => {fresh = !fresh; check(v => ({...v, stale_shift_ids: fresh ? [] : [sid(), sid()]}));},
    read_again: () => {data = structuredClone(data);},
    selected: () => {const id = sid(); selected.has(id) ? selected.delete(id) : selected.add(id);},
    // Boxes ticked on the page, then the selection cleared elsewhere (the bar's Clear) before the redraw.
    ticked: () => {for (const box of [...host.querySelectorAll('input.wk-check')].slice(0, 3)) box.checked = !box.checked; selected.clear();},
    renamed: () => {const i = random(40); ctx.catalogues = {...ctx.catalogues, people: ctx.catalogues.people.map((p, n) => n === i ? {...p, display_name: 'Renamed ' + serial++} : p)};},
    coloured: () => {m.weekView.colourBy = m.weekView.colourBy === 'service' ? 'type' : 'service';},
    dense: () => {m.weekView.compact = !m.weekView.compact;},
    leave: () => patch(any(), s => {const p = s.participants[0]; return p ? {...s, double_booking_conflicts: s.double_booking_conflicts?.length ? [] :
      [{code: 'UNAVAILABLE', person_id: p.person_id, shift_id: s.id}]} : s;}),
    wish: () => patch(any(), s => ({...s, participants: s.participants.map((p, i) => i ? p : {...p, wish_effects: p.wish_effects?.length ? [] : [{effect: random(2) ? 'against' : 'grants'}]})})),
    lost_role: () => {ctx.me = {...ctx.me, roles: ctx.me.roles?.length ? [] : ['approver']}; editable = !editable;},
    submitted: () => {data = {...data, workspace: {...data.workspace, status: data.workspace.status === 'draft' ? 'submitted' : 'draft'}};},
    unchecked: () => {const {validation, ...w} = data.workspace; if (validation) {held = validation; data = {...data, workspace: w};} else data = {...data, workspace: {...w, validation: held}};},
    undo: () => {if (before.length) data = before.splice(-1 - random(Math.min(3, before.length)))[0];},
  };
  const period = {days, page: 0, has_previous: false, has_next: false, unit};
  const reads = new Set(), during = () => /cellContent/.test(new Error().stack); if (watch) Error.stackTraceLimit = 60;
  const spy = (o, deep = {}) => !watch ? o : new Proxy(o, {get(target, key) {if (typeof key === 'string' && during()) reads.add(key); return deep[key] || target[key];}});
  const draw = live => {const hooks = spy({name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null, editable, fresh, selected,
      onSelect: () => {}, refresh: async () => {}, ...(editable ? {lock: () => {}} : {}), ...(live ? {live: () => data} : {})});
    return m.weekGrid(spy(ctx), spy(data, {workspace: spy(data.workspace)}), data.shifts, period, () => {}, hooks);};
  const words = root => {const copy = root.cloneNode(true); copy.querySelectorAll('.wk-nav').forEach(n => n.remove());
    for (const n of [copy, ...copy.querySelectorAll('*')]) {for (const c of ['is-changed', 'is-new', 'rk-pinnable']) n.classList.remove(c); if (!n.className) n.removeAttribute('class');
      n.removeAttribute('tabindex'); n.removeAttribute('data-lg-width'); n.removeAttribute('data-lg-key'); n.removeAttribute('hidden');
      for (const a of ['data-lg', 'data-lg-entry', 'id', 'aria-describedby']) if (n.hasAttribute(a)) n.setAttribute(a, n.getAttribute(a).replace(/k\\d+:/g, 'k:').replace(/\\d+$/, 'N'));
      const list = [...n.attributes].map(x => [x.name, x.value]).sort(); for (const [k] of list) n.removeAttribute(k); for (const [k, v] of list) n.setAttribute(k, v);
      if (n.matches('input')) n.toggleAttribute('data-ticked', n.checked);}
    copy.querySelectorAll('.lg-more').forEach(n => n.remove()); return copy.outerHTML.replace(/></g, '>\\n<').split('\\n');};
  const was = {...m.weekView}, host = document.createElement('div'); document.querySelector('#main').append(host);
  // Where the Tab stop is among the grid's controls, read before a frame could put it right.
  const stops = root => [...root.querySelectorAll('.wk-grid :is(button, input, [tabindex])')].flatMap((n, i) => n.tabIndex === 0 && !n.matches('.dt-resize') ? [i] : []).join();
  const tick = () => new Promise(r => queueMicrotask(() => queueMicrotask(r)));
  const seen = new WeakSet(), kinds = {}; let kept = 0, all = 0, focused = 0, wrong = null;
  try {
    let root = draw(true); host.append(root);
    for (let i = 0; i < steps && !wrong; i++) {
      for (const n of root.querySelectorAll('.wk-cell>*')) seen.add(n);
      const names = Object.keys(EDITS), name = i < names.length ? names[i] : names[random(names.length)]; if (name !== 'undo') before.push(data); EDITS[name](); kinds[name] = (kinds[name] || 0) + 1;
      if (i % 5 === 4) {draw(true); /* a redraw given up before it is shown takes nothing off the screen */}
      if (i % 3 === 0) {const names = root.querySelectorAll('.wk-cell button.pchip:not([hidden])'); names[random(names.length)]?.focus(); focused++;}
      const next = draw(true); (window.__oldGrids ||= []).push(new WeakRef(root.querySelector('.wk-grid'))); root.replaceWith(next); root = next; const stop = stops(root); await tick();
      const cells = [...root.querySelectorAll('.wk-cell>*')], old = cells.filter(n => seen.has(n)).length; kept += old; all += cells.length;
      if (!old && ['added', 'removed'].includes(name)) wrong = {step: i, edit: name, kept: 'nothing: one session more or less drew every cell'};
      const plain = draw(false); document.body.append(plain); const wanted = stops(plain); await tick(); const a = words(root), b = words(plain); plain.remove();
      const at = a.findIndex((l, k) => l !== b[k]); if (at >= 0 || a.length !== b.length) wrong = {step: i, edit: name, screen: a.slice(at - 2, at + 3), scratch: b.slice(at - 2, at + 3), lines: [a.length, b.length]};
      if (!wrong && (stop !== wanted || !/^\\d+$/.test(stop))) wrong = {step: i, edit: name, tab_stop: stop, scratch: wanted};
    }
    if (stay) window.__lastGrid = root;
  } finally {if (!stay) host.remove(); Object.assign(m.weekView, was);}
  const facts = m.CELL_FACTS;
  return {wrong, kinds, kept, all, focused, reads: [...reads].sort(), known: [...Object.keys(facts.view), ...facts.whole, ...Object.keys(facts.apart)]};
}"""


@pytest.mark.parametrize('unit', ['week', 'month'])
def test_a_redraw_that_keeps_cells_equals_one_from_scratch(browser, live_server, h, unit):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        for seed in (1, 2):
            seen = page.evaluate(GRID, [unit, seed, 70])
            assert seen['wrong'] is None, seen
            assert len(seen['kinds']) == 26, seen['kinds']
            assert seen['kept'] > seen['all'] / 2, seen  # it is the kept cells that are compared
    finally:
        context.close()


@pytest.mark.parametrize('unit', ['week', 'month'])
def test_every_fact_a_cell_is_drawn_from_is_entered(browser, live_server, h, unit):
    """A cell is kept while its facts are equal, so one that is read but not entered in planner_week.ts CELL_FACTS would
    leave an old answer on screen. Every hook, account, list and rota field read while a cell is drawn is watched."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        seen = page.evaluate(GRID, [unit, 5, 60, False, True])
        assert seen['wrong'] is None and len(seen['kinds']) == 26, seen
        assert {'editable', 'me', 'catalogues', 'status'} <= set(seen['reads']), seen['reads']  # the watch sees the reads
        missing = set(seen['reads']) - set(seen['known'])
        assert not missing, f'{sorted(missing)}: a cell reads these. Enter them in CELL_FACTS (planner_week.ts), or in cellInputs when they belong to one session'
    finally:
        context.close()


RANGE = """async () => {
  const m = await window.importBundle('planner_week.js'), was = {...m.weekView}, day = n => new Date(Date.UTC(2026, 9, 4 + n)).toISOString().slice(0, 10);
  const all = Array.from({length: 14}, (_, i) => day(i)), start = day(11) + 'T08:00:00+02:00', end = day(11) + 'T12:00:00+02:00';
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null, department: {}}, catalogues: {people: [{id: 'p', display_name: 'Person'}], services: [{id: 'v', name: 'Clinic'}],
    locations: [{id: 'l', name: 'Room'}], assignment_types: [], categories: [{id: 'junior', name: 'Junior', created_at: '1'}, {id: 'senior', name: 'Senior', created_at: '2'}],
    memberships: [{id: '1', person_id: 'p', category_id: 'junior', starts_on: '2020-01-01', ends_on: day(5)}, {id: '2', person_id: 'p', category_id: 'senior', starts_on: day(5), ends_on: null}]}};
  const data = {workspace: {id: 'range', revision: 1, status: 'draft', starts_on: day(0), ends_on: day(14), validation: {findings: [], coverage: [], stale_shift_ids: []}}, wishes: [],
    shifts: [{id: 's', workspace_id: 'range', assignment_type_id: 't', location_id: 'l', service_ids: ['v'], start, end, attributes: {}, type_snapshot: {name: 'Duty', definition: {fields: [], requirements: [{minimum: 1}]}},
      participants: [{id: 'a', person_id: 'p', start, end, participation: 'staff'}]}]};
  const draw = (days, live) => m.weekGrid(ctx, data, data.shifts, {days, page: 0, has_previous: false, has_next: false, unit: 'week'}, () => {}, {name: p => p?.display_name || '', code: () => 'X', details() {}, dnd: n => n,
    proposal: null, editable: true, fresh: true, selected: new Set(), onSelect() {}, refresh: async () => {}, ...(live ? {live: () => data} : {})});
  const host = document.createElement('div'), colour = root => [...root.querySelector('.pchip[data-assignment=a]').classList].find(c => c.startsWith('duty-'));
  document.querySelector('#main').append(host); m.weekView.colourBy = 'role';
  try {const second = draw(all.slice(7), true); host.append(second); const alone = colour(second), both = draw(all, true); second.replaceWith(both);
    return {alone, both: colour(both), anew: colour(draw(all, false))};} finally {host.remove(); Object.assign(m.weekView, was);}
}"""


def test_a_rank_colour_follows_the_days_in_view(browser, live_server, h):
    """Colour by rank reads the rank a person has in the days shown. From the second week to both weeks together the same
    session stays in view while that rank can be another one: its cell is not kept."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        seen = page.evaluate(RANGE)
        assert seen['alone'] != seen['anew'], seen  # the two ranges do differ, or this proves nothing
        assert seen['both'] == seen['anew'], seen
    finally:
        context.close()


def test_kept_cells_keep_no_earlier_grid_alive(browser, live_server, h):
    """A cell first drawn many redraws ago holds on to the newest draw only: every earlier grid is collected."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        seen = page.evaluate(GRID, ['week', 3, 24, True])
        assert seen['wrong'] is None and seen['kept'], seen
        collect(page)
        alive = page.evaluate("() => [window.__oldGrids.length, window.__oldGrids.filter(r => r.deref()).length, window.__lastGrid.isConnected]")
        assert alive == [24, 0, True], alive
    finally:
        context.close()


def test_a_kept_cell_acts_and_keeps_the_focus_after_a_save_elsewhere(browser, live_server, h):
    """The open place of 15 October is not touched by a save on 14 October: its nodes stay, the keyboard stays on it, and
    its issue mark still opens what repairs it."""
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1600, 'height': 1000})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}")
        gap = page.locator('#schedule-view .wk-cell .pchip.gap')
        gap.click()  # the first use of a page just opened draws the whole rota
        expect(page.locator('.wk-panel')).to_be_visible()
        page.keyboard.press('Escape')
        expect(page.locator('.wk-panel')).to_have_count(0)
        settled(page)
        expect(gap).to_be_focused()
        page.evaluate("() => {window.__kept = document.querySelector('#schedule-view .wk-cell .pchip.gap'); window.__grid = document.querySelector('#schedule-view .wk-grid');}")
        name = page.locator('#schedule-view .wk-cell .pchip.draggable')
        with page.expect_response(lambda r: r.url.endswith('/api/commands')) as reply:
            name.first.click(button='right')
            page.get_by_role('menuitem', name=re.compile('^Remove')).click()
        assert reply.value.ok, reply.value.text()
        expect(name).to_have_count(0)
        assert page.evaluate("() => [document.contains(window.__kept), document.contains(window.__grid)]") == [True, False]
        page.evaluate('() => window.__kept.focus()')
        with page.expect_response(lambda r: r.url.endswith('/api/commands')):
            page.keyboard.press('Control+z')
        expect(name).to_have_count(1)
        assert page.evaluate('() => document.activeElement === window.__kept')
        page.evaluate('() => window.__kept.click()')
        expect(page.locator('.wk-panel')).to_be_visible()
    finally:
        context.close()
