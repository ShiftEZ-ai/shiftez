"""Compiled-client and CSS regression tests for issue 1254 daily-sweep polish fixes:
1. Phone Requests Wish points + Wish calendar icon alignment (no orphaned calendar icon row).
2. Self-approved request panel deduplicated decision reason (shown once, factual History kept).
3. Disambiguated narrow person pill labels when a Schedule side panel is docked.
4. Monotonic auto-schedule preparation progress (never drops 15% -> 2%, resets cleanly per job).
5. Superseding stale Undo/Redo toast actions so only the current message offers an action.
"""
import json
import subprocess
from pathlib import Path

from .client_clock import RUNNING_CLOCK
from .test_client_empty_state_actions import run as run_client_page
from .test_client_phone_saved_view_toolbar import _collect_rules
from .test_client_toast_save import FAKE_DOM

ROOT = Path(__file__).resolve().parents[1]
APP_CSS_PATH = ROOT / 'apps/web/public/assets/app.css'


def _node(script: str) -> dict:
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


RICH_DOM = FAKE_DOM + """
globalThis.Element = N;
document.createDocumentFragment = () => new N('fragment');
for (const k of ['HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLFormElement', 'HTMLFieldSetElement', 'HTMLButtonElement', 'HTMLAnchorElement'])
  globalThis[k] ??= class extends N { checkValidity() { return true; } };
globalThis.window = globalThis;
const _winEvents = new EventTarget();
window.addEventListener = _winEvents.addEventListener.bind(_winEvents);
window.removeEventListener = _winEvents.removeEventListener.bind(_winEvents);
window.dispatchEvent = _winEvents.dispatchEvent.bind(_winEvents);
globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, String(v)); }, removeItem(k) { this._m.delete(k); } };
globalThis.sessionStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, String(v)); }, removeItem(k) { this._m.delete(k); } };
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
globalThis.Headers = globalThis.Headers || class { constructor(o = {}) { this._o = o; } get(k) { return this._o[k] || this._o[k.toLowerCase()] || null; } };
"""


def test_phone_requests_wish_calendar_stays_beside_summary_without_orphaning(client_modules):
    rules = _collect_rules(APP_CSS_PATH.read_text(encoding='utf-8'))

    def find(selector: str, media: str = ''):
        return [
            decls
            for _, ats, sel, decls in rules
            if sel.strip() == selector and (not media or any(media in a for a in ats))
        ]

    # Base rules keep calendar icon beside summary (flex-wrap: nowrap + flex: none) and never use display: contents.
    wishes_base = find('.request-wishes')
    assert wishes_base and wishes_base[-1].get('flex-wrap') == 'nowrap', wishes_base
    summary_base = find('.request-wish-summary:not([hidden])')
    assert summary_base and summary_base[-1].get('display') == 'flex' and summary_base[-1].get('flex-wrap') == 'wrap', summary_base
    tool_base = find('.request-wishes>.dt-tool')
    assert tool_base and tool_base[-1].get('flex') == 'none', tool_base

    # Phone rules (<= 720px) keep the full-row wishes bar non-wrapping so the calendar icon stays beside the summary,
    # and compact the points text + meter minimum width so the meter and words stay on one row at 390px.
    phone_group = find('.dt-toolbar>.request-wishes', 'max-width:720px')
    assert phone_group and phone_group[-1].get('font-size') == 'var(--text-xs)', phone_group
    phone_wishes = find('.dt-toolbar>.request-wishes:has(>.request-wish-summary:not([hidden]))', 'max-width:720px')
    assert phone_wishes and phone_wishes[-1].get('flex') == '1 1 100%' and phone_wishes[-1].get('flex-wrap') == 'nowrap', phone_wishes
    phone_summary = find('.dt-toolbar>.request-wishes>.request-wish-summary:not([hidden])', 'max-width:720px')
    assert phone_summary and phone_summary[-1].get('display') == 'flex' and phone_summary[-1].get('flex') == '1 1 0', phone_summary
    phone_meter = find('.dt-toolbar>.request-wishes meter', 'max-width:720px')
    assert phone_meter and phone_meter[-1].get('min-width') == '36px', phone_meter
    phone_tool = find('.dt-toolbar>.request-wishes>.dt-tool', 'max-width:720px')
    assert phone_tool and phone_tool[-1].get('flex') == 'none', phone_tool

    # Compiled requests.js renders summary (meter + words) directly beside the Wish calendar button.
    got = run_client_page(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const req = await mod('requests.js');

globalThis.fetch = async url => {
  const u = String(url);
  const body = u.includes('/api/requests/all')
    ? { items: [], total: 0, limit: 100, offset: 0, has_more: false,
        counts: { to_decide: 0, stages: {} },
        wishes: { used: 2, budget_points: 10, period: 'month', start: '2026-10-01', multiplier: 1 } }
    : u.includes('/api/requests/overtime-eligibility')
      ? { eligible: false, offers: [], choices: { services: null, assignment_types: null } }
      : u.includes('/api/table-views') ? { views: [], defaults: {} }
      : { balances: [] };
  return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) };
};

tv.clearTableViews();
setPhoneMode(true);
document.body.replaceChildren();
const main = dom.el('main', { id: 'main' });
document.body.append(main);
const c = {
  ...ctx,
  me: { roles: ['staff'], person_id: 'p1', identity_id: 'id-1', staff_swap_access: false, organisation: { timezone: 'UTC', week_start: 6 } },
  permits: (...ks) => ks.some(k => dom.hasAccess(['staff'], k)),
  catalogues: { people: [{ id: 'p1', display_name: 'Dr Keiko Cooper' }], leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [] },
  refresh: async () => {},
  navigate: () => {},
};
await req.requestsPage(c, main, { query: new URLSearchParams(), setQuery: () => {}, showDay: () => {} });
const group = main.querySelector('.request-wishes');
const kids = group ? group.children.map(n => ({ tag: n.tagName.toLowerCase(), cls: n.className, hidden: n.hidden, label: n.getAttribute('aria-label') })) : [];
const summary = group?.querySelector('.request-wish-summary');
const words = summary?.querySelector('.request-wish-words')?.textContent || '';
const hasMeter = Boolean(summary?.querySelector('meter'));
const calBtn = group?.querySelector('button.dt-tool');
calBtn?.click();
const afterOpen = { summaryHidden: summary?.hidden, expanded: calBtn?.getAttribute('aria-expanded') };
console.log(JSON.stringify({ kids, words, hasMeter, afterOpen }));
process.exit(0);
""")
    assert [k['cls'] for k in got['kids']] == ['request-wish-summary', 'dt-tool']
    assert got['kids'][0]['hidden'] is False and got['kids'][1]['label'] == 'Wish calendar'
    assert got['hasMeter'] is True and 'Wish points: 2 of 10 used' in got['words']
    assert got['afterOpen'] == {'summaryHidden': True, 'expanded': 'true'}


def test_self_approved_request_panel_shows_decision_reason_once_and_keeps_factual_history(client_modules):
    got = run_client_page(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const req = await mod('requests.js');
const pl = await mod('person_label.js');

const people = [{ id: 'p1', revision: 1, display_name: 'Dr Keiko Cooper' }];
pl.useNames({ rows: () => people, person: id => people.find(p => p.id === id), label: () => ({ parts: ['full'] }) });

const reason = 'Reviewed with a colleague by phone';
const earlierReason = 'Earlier staffing check before review';
const selfApprovedItem = {
  id: 'req-self', revision: 3, source: 'request', type: 'other', kind: 'administrative',
  stage: 'approved', status: 'approved', self_approved: true, can_decide: false,
  person_id: 'p1', person_name: 'Dr Keiko Cooper', created_by: 'id-1',
  start: '2026-10-10T00:00:00Z', end: '2026-10-11T00:00:00Z',
  decision_reason: reason,
};
const detailPayload = {
  item: selfApprovedItem,
  history: [
    { action: 'created', at: '2026-10-01T08:00:00Z', actor: 'Dr Keiko Cooper', actor_person_id: 'p1', reason: '' },
    { action: 'request.decide', at: '2026-10-01T09:00:00Z', actor: 'Dr Keiko Cooper', actor_person_id: 'p1', reason: earlierReason },
    { action: 'request.undo', at: '2026-10-01T09:05:00Z', actor: 'Dr Keiko Cooper', actor_person_id: 'p1', reason: 'Undo' },
    { action: 'request.decide', at: '2026-10-01T09:10:00Z', actor: 'Dr Keiko Cooper', actor_person_id: 'p1', reason, self_approved: true },
  ],
};

globalThis.fetch = async url => {
  const u = String(url);
  const body = u.includes('/api/requests/all?id=req-self')
    ? detailPayload
    : u.includes('/api/requests/all')
      ? { items: [selfApprovedItem], total: 1, limit: 100, offset: 0, has_more: false,
          counts: { to_decide: 0, stages: { approved: 1 } }, wishes: null }
      : u.includes('/api/table-views') ? { views: [], defaults: {} }
      : { balances: [] };
  return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) };
};

tv.clearTableViews();
setPhoneMode(false);
document.body.replaceChildren();
const main = dom.el('main', { id: 'main' });
document.body.append(main);
const c = {
  ...ctx,
  me: { roles: ['admin'], person_id: 'p1', identity_id: 'id-1', staff_swap_access: false, organisation: { timezone: 'UTC', week_start: 6 } },
  permits: (...ks) => ks.some(k => dom.hasAccess(['admin'], k)),
  catalogues: { people, leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [] },
  refresh: async () => {},
  navigate: () => {},
};
await req.requestsPage(c, main, { query: new URLSearchParams('open=req-self'), setQuery: () => {}, showDay: () => {} });
await new Promise(r => setTimeout(r, 20));

const panel = document.body.querySelector('.request-panel');
const statusText = panel?.querySelector('.request-status')?.textContent || '';
const factsDl = panel?.querySelector('.request-facts');
const facts = {};
if (factsDl) {
  for (let i = 0; i < factsDl.children.length; i += 2) {
    facts[factsDl.children[i].textContent.trim()] = {
      text: factsDl.children[i + 1].textContent.trim(),
      isPrivate: factsDl.children[i + 1].hasAttribute('data-private'),
    };
  }
}
const historyEl = panel?.querySelector('.request-history');
const historyItems = historyEl ? historyEl.children.map(li => ({
  what: li.querySelector('.request-history-what')?.textContent || '',
  why: li.querySelector('.request-history-why')?.textContent || '',
})) : [];
const fullPanelText = panel?.textContent || '';
const occurrences = fullPanelText.split(reason).length - 1;
console.log(JSON.stringify({ statusText, facts, historyItems, occurrences }));
process.exit(0);
""")
    assert 'Approved' in got['statusText'] and 'Self-approved' in got['statusText']
    assert 'Reviewed with a colleague by phone' not in got['statusText']
    assert got['facts']['Decision reason'] == {'text': 'Reviewed with a colleague by phone', 'isPrivate': True}
    assert got['occurrences'] == 1, got
    assert any('Self-approved' in item['what'] and item['why'] == '' for item in got['historyItems']), got['historyItems']
    assert any(item['why'] == 'Earlier staffing check before review' for item in got['historyItems']), got['historyItems']


def test_narrow_person_pill_names_disambiguate_colliding_people_in_docked_schedule(client_modules):
    script = RICH_DOM + f"""
const pl = await import({json.dumps((client_modules / 'person_label.js').as_uri())});
const pill = await import({json.dumps((client_modules / 'person_pill.js').as_uri())});

const people = [
  {{ id: 'u1', revision: 1, display_name: 'Dr. Elena Parker' }},
  {{ id: 'u2', revision: 1, display_name: 'Dr. Nico Miller' }},
  {{ id: 'c1', revision: 1, display_name: 'Dr. Keiko Al Cooper' }},
  {{ id: 'c2', revision: 1, display_name: 'Dr. Kopofiku Al Cooper' }},
  {{ id: 'm1', revision: 1, display_name: 'Dr. Fictional Diego Lewis' }},
  {{ id: 'm2', revision: 1, display_name: 'Dr. Fictional Avery Lewis' }},
  {{ id: 's1', revision: 1, display_name: 'Staff 01 (test)' }},
  {{ id: 's2', revision: 1, display_name: 'Staff 02 (test)' }},
  {{ id: 'd1', revision: 1, display_name: 'Dr. Iris Al Cooper' }},
  {{ id: 'd2', revision: 1, display_name: 'Prof. Iris Al Cooper' }},
];
pl.forgetNames();
pl.useNames({{
  rows: kind => kind === 'people' ? people : [],
  person: id => people.find(p => p.id === id),
  label: () => ({{ parts: ['full'] }}),
}});

const readPill = p => {{
  const el = pill.personPill({{ label: p.display_name, full: p.display_name, person: p.id }});
  return {{
    label: el.querySelector('.pchip-name')?.textContent || '',
    narrow: el.querySelector('.pl-narrow')?.textContent || '',
    tight: el.querySelector('.pl-tight')?.textContent || '',
    tip: el.dataset.tip || '',
  }};
}};
const byId = Object.fromEntries(people.map(p => [p.id, readPill(p)]));
console.log(JSON.stringify(byId));
"""
    got = _node(script)
    # Unique short forms stay compact.
    assert got['u1']['narrow'] == 'E. Parker'
    assert got['u2']['narrow'] == 'N. Miller'
    # Colliding initial + family expand to given + family (never identical "K. Al Cooper").
    assert got['c1']['narrow'] == 'Keiko Al Cooper'
    assert got['c2']['narrow'] == 'Kopofiku Al Cooper'
    assert got['c1']['narrow'] != got['c2']['narrow']
    # Colliding first + family expand to full bare name (preserving middle name).
    assert got['m1']['narrow'] == 'Fictional Diego Lewis'
    assert got['m2']['narrow'] == 'Fictional Avery Lewis'
    # Names without honorific where distinguishing token is in the middle omit colliding narrow form and keep distinct codes.
    assert got['s1']['narrow'] == '' and got['s2']['narrow'] == ''
    assert got['s1']['tight'] and got['s2']['tight'] and got['s1']['tight'] != got['s2']['tight']
    # Identical bare names never emit colliding narrow text; tight codes stay unique.
    assert got['d1']['narrow'] == '' and got['d2']['narrow'] == ''
    assert got['d1']['tight'] and got['d2']['tight'] and got['d1']['tight'] != got['d2']['tight']


def test_autoschedule_progress_is_monotonic_during_preparing_and_resets_per_job(client_modules):
    script = RICH_DOM + f"""
const go = await import({json.dumps((client_modules / 'generation_options.js').as_uri())});
const pctOf = job => Number(go.generationProgress(job, 1).querySelector('progress')?.value);

const seq1 = [
  pctOf({{ id: 'job-1', status: 'running', attempts: 1, progress: {{ stage: 'checking', elapsed_seconds: 1 }} }}),
  pctOf({{ id: 'job-1', status: 'running', attempts: 1, progress: {{ stage: 'preparing', elapsed_seconds: 2 }} }}),
  pctOf({{ id: 'job-1', status: 'running', attempts: 1, progress: {{ stage: 'preparing', prepared_sessions: 8, total_sessions: 10, elapsed_seconds: 3 }} }}),
  pctOf({{ id: 'job-1', status: 'running', attempts: 1, progress: {{ stage: 'preparing', prepared_sessions: 10, total_sessions: 10, elapsed_seconds: 4 }} }}),
  // A preparing update missing prepared_sessions/total_sessions or out-of-order read must never regress back to 2%.
  pctOf({{ id: 'job-1', status: 'running', attempts: 1, progress: {{ stage: 'preparing', elapsed_seconds: 5 }} }}),
  pctOf({{ id: 'job-1', status: 'running', attempts: 1, progress: {{ stage: 'preparing', prepared_sessions: 0, total_sessions: 10, elapsed_seconds: 5 }} }}),
  pctOf({{ id: 'job-1', status: 'running', attempts: 1, progress: {{ stage: 'improving', elapsed_seconds: 15, search_elapsed_seconds: 10, time_limit_seconds: 100 }} }}),
];
const newJobStart = pctOf({{ id: 'job-2', status: 'running', attempts: 1, progress: {{ stage: 'checking', elapsed_seconds: 1 }} }});
const requeued = pctOf({{ id: 'job-1', status: 'queued', attempts: 1, progress: {{ stage: 'queued', elapsed_seconds: 0 }} }});
const restartedAttempt = pctOf({{ id: 'job-1', status: 'running', attempts: 2, progress: {{ stage: 'preparing', elapsed_seconds: 1 }} }});
console.log(JSON.stringify({{ seq1, newJobStart, requeued, restartedAttempt }}));
"""
    got = _node(script)
    assert got['seq1'] == [2, 2, 12, 15, 15, 15, 23], got['seq1']
    assert got['seq1'] == sorted(got['seq1'])
    assert got['newJobStart'] == 2
    assert got['requeued'] == 0
    assert got['restartedAttempt'] == 2


def test_undo_and_redo_toasts_supersede_older_undo_actions_only(client_modules):
    script = FAKE_DOM + RUNNING_CLOCK + f"""
globalThis.window = globalThis;
const ev = new EventTarget();
window.addEventListener = ev.addEventListener.bind(ev);
window.removeEventListener = ev.removeEventListener.bind(ev);
window.dispatchEvent = ev.dispatchEvent.bind(ev);

const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const snap = () => body.querySelectorAll('#toast-tray .toast').map(t => ({{
  text: t.querySelector(':scope>span:not(.spinner)')?.textContent || '',
  actions: t.querySelectorAll('.toast-action').map(b => b.textContent),
  withAction: t.classList.contains('with-action'),
}}));

// 1. Session saved (Undo) -> toolbar Undo calls notifyUndone (Redo): stale Session saved + Undo is removed.
dom.notify('Session saved.', 'success', {{ label: 'Undo', run: () => Promise.resolve() }});
const afterSave = snap();
dom.notifyUndone([{{ kind: 'workspace.undo', result: {{ workspace: {{ id: 'ws-1', revision: 4 }} }} }}], 'Undone. The rota is back.');
const afterToolbarUndo = snap();

// 2. Redone (Undo) supersedes the Undone (Redo) toast.
dom.notify('Redone.', 'success', {{ label: 'Undo', run: () => Promise.resolve() }});
const afterToolbarRedo = snap();

// 3. A second independent undoable save keeps the earlier committed change's Undo action intact (D42).
dom.notify('Second edit saved.', 'success', {{ label: 'Undo', run: () => Promise.resolve() }});
const afterSecondSave = snap();

// 4. An unrelated plain message (no action) preserves both active Undo buttons.
dom.notify('Desktop alerts are off.', 'info');
const afterPlain = snap();

// 5. Completing a record Undo cannot consume another record's independent action.
dom.notifyUndone([{{ kind: 'catalogue.update', result: {{}} }}], 'Undone. The previous values are back.');
const afterRecordUndo = snap();

console.log(JSON.stringify({{ afterSave, afterToolbarUndo, afterToolbarRedo, afterSecondSave, afterPlain, afterRecordUndo }}));
process.exit(0);
"""
    got = _node(script)
    assert got['afterSave'] == [{'text': 'Session saved.', 'actions': ['Undo'], 'withAction': True}]
    assert got['afterToolbarUndo'] == [{'text': 'Undone. The rota is back.', 'actions': ['Redo'], 'withAction': True}]
    assert got['afterToolbarRedo'] == [{'text': 'Redone.', 'actions': ['Undo'], 'withAction': True}]
    assert got['afterSecondSave'] == [
        {'text': 'Second edit saved.', 'actions': ['Undo'], 'withAction': True},
        {'text': 'Redone.', 'actions': ['Undo'], 'withAction': True},
    ]
    assert [t['actions'] for t in got['afterPlain']] == [[], ['Undo'], ['Undo']]
    assert got['afterRecordUndo'][0] == {'text': 'Undone. The previous values are back.', 'actions': [], 'withAction': False}
    assert [t for t in got['afterRecordUndo'] if t['withAction']] == got['afterSecondSave']
