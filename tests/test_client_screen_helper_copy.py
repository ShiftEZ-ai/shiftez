"""Compiled-client regression tests confirming helper sentences and secondary labels stay removed across all 9 screens:
1. Schedule, Add session dialog: no local-time/draft header subtitle, no "Problems can be fixed later..." note,
   and time zone shown only as a short suffix beside each time input (with aria-describedby).
2. Schedule, session panel: planner shortcut rows omit secondary labels ("Which rule wins, and change it",
   "Work, requests and related records", "Colour, code, tags", etc.).
3. Schedule, auto-schedule result: no "You can undo" helper text in the panel footer or results dialog, and the
   total change count is not repeated in the Changes heading or row subtitles (Apply carries the total once).
4. Insights, Exports: Downloads rows show row names and Download actions without second-sentence descriptions, and
   One person’s duties omits the repeated "Choose a person to download." prompt above the Person control.
5. Rules, empty list and tree: empty state omits "Filter shows empty types and ended lines." and shows only the
   next step for editors (none for read-only viewers).
6. Rules Propose and History dialogs and Configuration Name and logo dialog: title and form only, no explanatory
   subtitles.
7. Configuration, Locations edit dialog: Active switch has no description, and the Capacity explanation sits behind
   the shared inline help button (attachHelp / .field-head / aria-describedby) instead of a boxed paragraph.
8. Access, Review routes: cards show state only ("In use", "Off", "Nobody can approve their own work") without
   explanatory sentences underneath.
9. Inbox, empty, as a staff member: shows "Your inbox is clear" only without the sentence listing item kinds.
"""
from __future__ import annotations

import json
import pathlib
import subprocess

from tests.test_client_app_fragments import cut
from tests.test_client_settings_sections import DEPT_DOM

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'

BASE_DOM = DEPT_DOM + r"""
globalThis.Element = N;
N.prototype.cloneNode = function (deep) {
  const c = new N(this.tagName === '#TEXT' ? '#text' : this.tagName.toLowerCase(), this._t);
  Object.assign(c.attrs, this.attrs);
  Object.assign(c.dataset, this.dataset);
  if (deep) for (const k of this.kids) c.appendChild(k.cloneNode(true));
  return c;
};
Object.defineProperty(N.prototype, 'placeholder', {
  get() { return this.attrs.placeholder || ''; },
  set(v) { this.attrs.placeholder = String(v); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'required', {
  get() { return 'required' in this.attrs && this.attrs.required !== 'false'; },
  set(v) { if (v) this.attrs.required = ''; else delete this.attrs.required; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'nextElementSibling', {
  get() {
    const p = this.parentElement;
    if (!p) return null;
    const kids = p.children;
    const idx = kids.indexOf(this);
    return idx >= 0 && idx + 1 < kids.length ? kids[idx + 1] : null;
  },
  configurable: true,
});
const _store = new Map();
globalThis.localStorage = {
  getItem: k => _store.has(k) ? _store.get(k) : null,
  setItem: (k, v) => _store.set(k, String(v)),
  removeItem: k => _store.delete(k),
};
globalThis.sessionStorage = globalThis.localStorage;
globalThis.matchMedia = () => ({matches: false, addEventListener() {}});
globalThis.requestAnimationFrame = cb => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0,
  localStorage: globalThis.localStorage,
  location: {origin: 'http://localhost', pathname: '/', hash: '#', href: 'http://localhost/#'},
});
"""


def _run_node(script: str) -> dict:
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_add_session_panel_removes_header_and_draft_helper_and_keeps_zone_suffix(client_modules):
    forms_url = json.dumps((client_modules / 'forms.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    got = _run_node(BASE_DOM + f"""
globalThis.fetch = async () => json({{people: []}});
const dom = await import({dom_url});
dom.setWeekStart(6, 'Asia/Riyadh');
const forms = await import({forms_url});
const pageCtx = {{
  ...ctx,
  me: {{organisation: {{timezone: 'Asia/Riyadh', week_start: 6}}, department: {{name: 'Unit'}}, roles: ['coordinator']}},
  catalogues: {{
    assignment_types: [{{id: 't1', name: 'Day duty', active: true, definition: {{purpose: 'staffed', default_timing: {{start_time: '09:00', end_time: '17:00'}}}}}}],
    locations: [{{id: 'l1', name: 'Ward A', active: true}}],
    services: [{{id: 's1', name: 'Clinic 1', active: true}}],
    people: [],
  }},
}};
const data = {{
  workspace: {{id: 'ws-1', revision: 1, starts_on: '2026-10-05', ends_on: '2026-10-12', status: 'draft'}},
  shifts: [],
  can_change_fixed: true,
}};
forms.shiftForm(pageCtx, data);
await settle();
const panel = document.body.querySelector('.dock-panel');
const head = panel.querySelector('header');
const boxes = panel.querySelectorAll('.datetime-box').map(box => {{
  const kids = box.children;
  const time = kids.find(k => k.classList.contains('time-text'));
  const zone = kids.find(k => k.classList.contains('time-zone'));
  return {{
    timeValue: time?.value || '',
    zoneText: zone?.textContent || '',
    zoneImmediatelyAfterTime: !!time && !!zone && kids.indexOf(zone) === kids.indexOf(time) + 1,
    timeDescribedBy: time?.getAttribute('aria-describedby') || '',
    zoneId: zone?.id || '',
  }};
}});
console.log(JSON.stringify({{
  title: head?.querySelector('h2')?.textContent || '',
  headSub: head?.querySelector('p, small')?.textContent || '',
  text: panel.textContent,
  boxes,
  failures,
}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['title'] == 'Add session'
    assert got['headSub'] == ''
    assert 'local time' not in got['text']
    assert 'Changes stay in the draft until reviewed and published.' not in got['text']
    assert 'Problems can be fixed later in the draft, but they block submitting it for review.' not in got['text']
    assert len(got['boxes']) == 2
    for box in got['boxes']:
        assert box['zoneText'] == 'Asia/Riyadh'
        assert box['zoneImmediatelyAfterTime'] is True
        assert box['zoneId'] and box['zoneId'] in box['timeDescribedBy'].split()
    css = APP_CSS.read_text(encoding='utf-8')
    assert '.datetime-box>.time-zone{' in css and 'color:var(--muted)' in css


def test_session_panel_shortcuts_omit_secondary_labels(client_modules):
    app_src = (client_modules / 'app.js').read_text(encoding='utf-8')
    shortcuts_fn = cut(app_src, r'\n(function plannerShortcuts\(data, t, draft\) \{.*?\n\})\n')
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    got = _run_node(BASE_DOM + f"""
const dom = await import({dom_url});
const {{menuItem, labelOf, formatDate}} = dom;
const result = (() => {{
  const CAPABILITY = {{ADMIN: 'admin', COORDINATOR: 'coordinator'}};
  const permits = () => true;
  const may = () => true;
  const allowsException = () => true;
  const fullNameOf = p => p.display_name;
  const rows = kind => ({{
    people: [{{id: 'p1', display_name: 'Dr Alex'}}],
    policies: [{{id: 'pol1', status: 'active'}}],
    assignment_types: [{{id: 't1', name: 'Day duty'}}],
    locations: [{{id: 'l1', name: 'Ward A'}}],
    services: [{{id: 'svc1', name: 'Clinic 1'}}],
  }}[kind] || []);
  const pinRules = () => {{}};
  const personDetails = () => {{}};
  const catalogueForm = () => {{}};
  const availabilityForm = () => {{}};
  const exceptionForm = () => {{}};
  const policyForm = () => {{}};
  const shiftForm = () => {{}};
  const selected = new Set();
  const updateSelectionBar = () => {{}};
  const dayTitle = d => d;
  const ctx = () => ({{}});
  {shortcuts_fn}
  const shift = {{id: 'sh1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['svc1'], type_snapshot: {{name: 'Day duty'}}, participants: [{{person_id: 'p1'}}]}};
  const data = {{shifts: [shift]}};
  const personRows = plannerShortcuts(data, {{shift, person_id: 'p1', day: '2026-10-05'}}, true);
  const sessionRows = plannerShortcuts(data, {{shift, day: '2026-10-05', shifts: ['sh1']}}, true);
  const rendered = personRows.map(m => {{
    const item = menuItem(m.label, m.icon, m.run, {{}}, m.hint || '');
    return {{label: m.label, hint: m.hint || '', renderedHint: item.querySelector('.hint')?.textContent || ''}};
  }});
  return {{
    rendered,
    sessionHints: sessionRows.map(m => ({{label: m.label, hint: m.hint || ''}})),
  }};
}})();
console.log(JSON.stringify(result));
""")
    by_label = {r['label']: r for r in got['rendered']}
    assert by_label['Rules that apply here']['hint'] == '' and by_label['Rules that apply here']['renderedHint'] == ''
    assert by_label['View person']['hint'] == '' and by_label['View person']['renderedHint'] == ''
    assert by_label['Edit Dr Alex']['hint'] == '' and by_label['Edit Dr Alex']['renderedHint'] == ''
    assert by_label['Request a rule exception']['hint'] == ''
    assert by_label['Add a rule for Dr Alex']['hint'] == ''
    all_hints = [r['hint'] for r in got['rendered']] + [r['hint'] for r in got['sessionHints']]
    for removed in (
        'Which rule wins, and change it',
        'Work, requests and related records',
        'Colour, code, tags',
        'Approved separately',
        'Needs approval',
        'Then close, lock, remove or copy together',
        'Same duty, place and times',
        'Staffing, timing, colour',
    ):
        assert removed not in all_hints


def test_autoschedule_result_drops_undo_hint_and_shows_change_count_once(client_modules):
    app_src = (client_modules / 'app.js').read_text(encoding='utf-8')
    res_url = json.dumps((client_modules / 'autoschedule_result.js').as_uri())
    got = _run_node(BASE_DOM + f"""
const res = await import({res_url});
const facts = {{
  scoreDelta: 4.5,
  before: {{must: 1, could: 0, checked_at: null, places_filled: 0, places_total: 2, places_open: 2}},
  after: {{must: 0, could: 0, checked_at: null, places_filled: 2, places_total: 2, places_open: 0}},
  beforeCauses: [{{id: 'c1', level: 'must', sentence: '2 sessions need cover.', meta: 'Sun 4 Oct'}}],
  afterCauses: [],
  conflict: null,
  currency: 'current',
  reconciliation: null,
  outcome: {{status: 'OPTIMAL', candidate: 'valid', strict_status: null, optimality_proven: true}},
  fixListMissing: '',
}};
const head = res.resultHead(facts, {{changes: 2, scoreDelta: 4.5, optimality: 'Best proposal for these priorities'}});
const {{runDid}} = await import({json.dumps((client_modules / 'run_findings.js').as_uri())});
const day = d => ({{start: `2026-10-0${{d}}T06:00:00Z`, end: `2026-10-0${{d}}T10:00:00Z`}});
const changes = runDid([{{did: ['place filled', 'places filled'], rows: [day(4), day(4)]}}]);
const footText = 'Discard Apply 2 changes';
const combined = [...head.nodes.map(n => n.textContent), changes.textContent, footText].join(' ');
console.log(JSON.stringify({{
  changesHeading: changes.querySelector('h3')?.textContent || '',
  rowText: changes.querySelector('.home-need-text')?.textContent || '',
  countOccurrences: (combined.match(/2 changes/g) || []).length,
}}));
""")
    assert got['changesHeading'] == 'Changes'
    assert got['rowText'] == 'places filledSun 4 Oct'
    assert got['countOccurrences'] == 1
    assert 'You can undo' not in app_src
    assert 'What changes · ${rows.length}' not in app_src


def test_insights_exports_removes_row_sentences_and_repeated_person_prompt(client_modules):
    app_src = (client_modules / 'app.js').read_text(encoding='utf-8')
    exports_fn = cut(app_src, r'\n(async function exportsPage\(target\) \{.*?\n\})\n')
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    loading_url = json.dumps((client_modules / 'loading.js').as_uri())
    fairness_url = json.dumps((client_modules / 'fairness.js').as_uri())
    got = _run_node(BASE_DOM + f"""
const dom = await import({dom_url});
const {{skeleton}} = await import({loading_url});
const {{exportDownloadRow, personalCalendarExportRow, EXPORTS_UNLINKED_LINE}} = await import({fairness_url});
const {{el, icon, iconButton, helpButton, select, button, withIcon}} = dom;
let me = {{person_id: null}};
let catalogues = {{people: [{{id: 'p1', display_name: 'Dr Alex'}}]}};
const holdsLists = () => true;
const publicationSource = async () => ({{id: 'pub-1', current: true, has_quota_report: true}});
const breakdownSelect = () => select('Report breakdown', [{{value: '', label: 'Whole publication'}}], '', false);
let reportGrouping = '';
const download = () => {{}};
const couldntLoad = what => 'Couldn’t load ' + what + '.';
const nothingPublished = () => el('div');
const allowed = () => true;
const tabsFor = () => [];
const navigate = () => {{}};
const sessionChanged = () => false;
const choices = list => list.map(p => ({{value: p.id, label: p.display_name}}));
const publicationDetail = async () => ({{snapshot: {{people: {{p1: {{id: 'p1', display_name: 'Dr Alex'}}, p2: {{id: 'p2', display_name: 'Dr Blake'}}}}}}}});
{exports_fn}
const target = document.createElement('div');
document.body.append(target);
await exportsPage(target);
await settle();
const rows = target.querySelectorAll('.export-row').map(li => ({{
  title: li.querySelector('.export-what strong')?.textContent || '',
  smalls: li.querySelectorAll('.export-what small').map(s => s.textContent),
  srOnly: li.querySelectorAll('.export-what .sr-only').map(s => s.textContent),
  buttonDisabled: li.querySelector('button')?.disabled ?? false,
  buttonDescribedBy: li.querySelector('button')?.getAttribute('aria-describedby') || '',
}}));
console.log(JSON.stringify({{rows, text: target.textContent, failures}}));
""")
    assert got['failures'] == [], got
    assert [r['title'] for r in got['rows']] == ['Hours per person', 'Every duty', 'Commitments', 'One person’s duties', 'Printed rota', 'Full report']
    # Under each name only what the file is and what it holds: never a sentence.
    for row in got['rows']:
        [line] = row['smalls']
        assert not line.endswith('.') and len(line) < 70, row
    personal = got['rows'][3]
    for row in got['rows'][:3] + got['rows'][5:]:
        assert row['srOnly'] == [''], row
        assert row['buttonDescribedBy'] == '', row
    assert personal['buttonDisabled'] is True
    assert personal['srOnly'] == ['Choose a person to download.']
    assert personal['buttonDescribedBy'] == 'export-why-one-person-s-duties'
    for removed in (
        'Duties and hours per person.',
        'Every duty, one row per person.',
        'Quotas and commitments per person.',
        'The whole report, for other tools.',
        'One person’s duties as a calendar file.',
        'Your duties as a calendar file.',
    ):
        assert removed not in got['text']


def test_rules_empty_state_omits_filter_sentence_and_keeps_only_next_step(client_modules):
    tree_url = json.dumps((client_modules / 'rules_tree.js').as_uri())
    got = _run_node(BASE_DOM + f"""
const tree = await import({tree_url});
const render = canEdit => {{
  const target = document.createElement('div');
  document.body.append(target);
  const pageCtx = {{
    ...ctx,
    me: {{organisation: {{timezone: 'UTC', week_start: 6}}, department: {{name: 'Unit'}}, roles: canEdit ? ['coordinator'] : ['auditor']}},
    catalogues: {{policies: [], people: [], categories: [], services: [], assignment_types: [], locations: [], tags: []}},
    permits: (...caps) => canEdit || caps.includes('auditor'),
  }};
  const data = {{entries: [], families: [], questions: [], groups: [], day: '2026-10-05', catalogue_version: 2, attention: []}};
  tree.rulesDatabase(pageCtx, target, data, {{parts: [], navigate() {{}}, setLeave() {{}}, openRule() {{}}, openTag() {{}}}}, canEdit, async () => {{}}, null);
  const emptyBox = target.querySelector('.empty-state');
  return {{
    heading: emptyBox?.querySelector('h2')?.textContent || '',
    body: emptyBox?.querySelector('p')?.textContent || '',
    hasParagraph: !!emptyBox?.querySelector('p'),
    text: target.textContent,
  }};
}};
const editor = render(true);
const viewer = render(false);
console.log(JSON.stringify({{editor, viewer, failures}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['editor']['heading'] == 'No rules in use'
    assert got['editor']['body'] == 'Add rule starts one, from its first line.'
    assert 'Filter shows empty types and ended lines.' not in got['editor']['text']
    assert got['viewer']['heading'] == 'No rules in use'
    assert got['viewer']['hasParagraph'] is False
    assert 'Filter shows empty types and ended lines.' not in got['viewer']['text']


def test_rules_propose_and_history_dialogs_have_no_subtitles_and_branding_says_what_saving_does(client_modules):
    branding_url = json.dumps((client_modules / 'branding_settings.js').as_uri())
    rc_url = json.dumps((client_modules / 'rule_catalogue.js').as_uri())
    gen_url = json.dumps((client_modules / 'generated_tables.js').as_uri())
    tree_src = (client_modules / 'rules_tree.js').read_text(encoding='utf-8')
    got = _run_node(BASE_DOM + f"""
const gen = await import({gen_url});
const baseEntry = gen.RULE_CATALOGUE_V2.find(x => !x.safety && x.numbers?.max) || gen.RULE_CATALOGUE_V2[0];
const ruleId = baseEntry.id;
globalThis.fetch = async path => {{
  const url = String(path);
  if (url.includes('/api/admin/branding')) {{
    return json({{
      can_edit: true,
      settings: {{app_name: 'Rota', short_name: 'Rota', institution_name: 'Health', emblem_alt: '', wordmark_alt: ''}},
      branding: {{app_name: 'Rota', short_name: 'Rota', institution_name: 'Health', emblem_url: '/assets/emblem.svg', wordmark_url: '/assets/wordmark.svg', emblem_alt: '', wordmark_alt: '', revision: 1}},
    }});
  }}
  if (url.includes('/history')) {{
    return json({{policies: [], has_more: false}});
  }}
  if (url.includes('/check')) {{
    return json({{duplicates: [], issues: [], lines: []}});
  }}
  if (url.includes('/api/rules/catalogue')) {{
    return json({{
      day: '2026-10-05',
      catalogue_version: 2,
      families: [{{id: baseEntry.family, name: baseEntry.family}}],
      entries: [{{
        ...baseEntry,
        catalogue_version: 2,
        proposed: null, reach: {{}}, people: 0, overlaps: 0,
        rule: {{id: 'pol1', revision: 1, status: 'active', definition: {{rule: {{id: ruleId, on: true, settings: {{}}, lines: [{{id: 'l1', who: {{}}, where: {{}}, numbers: {{...(baseEntry.default_line?.numbers || {{}})}}, starts_on: '2026-01-01', ends_on: null}}]}}}}}},
      }}],
      questions: [], groups: [], conflicts: [], attention: [],
    }});
  }}
  if (url.includes('/api/policies')) return json({{policies: []}});
  return json({{}});
}};
const branding = await import({branding_url});
const rc = await import({rc_url});
const host = {{me: () => ({{department: {{id: 'd1', revision: 1}}, organisation: {{id: 'o1', revision: 1}}}}), may: () => true, saved: async () => {{}}, patched() {{}}, discard() {{}}, reload() {{}}, setLeave() {{}}, navigate() {{}}, calendars: () => [], opens: () => false}};
const brandBox = document.createElement('div');
document.body.append(brandBox);
await branding.brandingSection(brandBox, host, () => true);
const shortName = brandBox.querySelectorAll('input').find(i => i.getAttribute('name') === 'Short name');
shortName.value = 'Ward'; shortName.dispatchEvent(new Event('input', {{bubbles: true}}));
brandBox.querySelectorAll('button').find(b => b.textContent.trim() === 'Save settings').click();
await settle();
const dlgHead = dlg => {{
  const head = dlg.querySelector('.dialog-head');
  return {{
    title: head?.querySelector('h2')?.textContent || '',
    sub: head?.querySelector('p')?.textContent || '',
  }};
}};
const brandDlg = [...document.querySelectorAll('dialog')].at(-1);
const brandHead = dlgHead(brandDlg);
brandDlg.close(); brandDlg.remove();

const ruleTarget = document.createElement('div');
document.body.append(ruleTarget);
const pageCtx = {{
  ...ctx,
  me: {{identity_id: 'u1', organisation: {{timezone: 'UTC', week_start: 6}}, department: {{name: 'Unit'}}, roles: ['coordinator', 'admin']}},
  catalogues: {{policies: [], people: [], categories: [], services: [], assignment_types: [], locations: [], tags: []}},
  permits: () => true,
}};
await rc.ruleCataloguePage(pageCtx, ruleTarget, {{parts: [ruleId], navigate() {{}}, setLeave() {{}}, openTag() {{}}}});
await settle();

// Open History dialog from rule page
ruleTarget.querySelectorAll('button').find(b => b.textContent.trim() === 'History').click();
await settle();
const histDlg = [...document.querySelectorAll('dialog')].at(-1);
const histHead = dlgHead(histDlg);
histDlg.close(); histDlg.remove();

// Toggle the rule switch so Propose becomes enabled, then open the Propose dialog
const sw = ruleTarget.querySelector('input[role="switch"]');
sw.checked = false;
sw.dispatchEvent(new Event('change', {{bubbles: true}}));
await settle();
ruleTarget.querySelectorAll('button').find(b => b.textContent.trim().startsWith('Propose')).click();
await settle();
const propDlg = [...document.querySelectorAll('dialog')].at(-1);
const propHead = dlgHead(propDlg);
console.log(JSON.stringify({{ruleName: baseEntry.name, brandHead, histHead, propHead, failures}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['brandHead'] == {'title': 'Save name and logo', 'sub': 'Every department shows these, and so does the sign-in page.'}
    assert got['histHead'] == {'title': f"History · {got['ruleName']}", 'sub': ''}
    assert got['propHead']['title'].startswith('Propose ') and got['propHead']['sub'] == ''
    assert 'One new version of ' not in tree_src
    assert 'Retiring a version later brings back the one before.' not in tree_src


def test_locations_edit_dialog_removes_active_description_and_moves_capacity_behind_help_button(client_modules):
    forms_url = json.dumps((client_modules / 'forms.js').as_uri())
    got = _run_node(BASE_DOM + f"""
const forms = await import({forms_url});
const pageCtx = {{
  ...ctx,
  me: {{organisation: {{timezone: 'UTC', week_start: 6}}, department: {{name: 'Unit'}}, roles: ['admin']}},
  catalogues: {{
    location_types: [{{id: 'lt1', name: 'Room', active: true}}],
    locations: [{{id: 'loc1', name: 'Room 1', location_type_id: 'lt1', capacity: 2, active: true, starts_on: '2026-01-01'}}],
    operating_calendars: [],
  }},
}};
forms.catalogueForm(pageCtx, 'locations', pageCtx.catalogues.locations[0]);
await settle();
const dlg = [...document.querySelectorAll('dialog')].at(-1);
const activeLabel = dlg.querySelectorAll('label.checkbox').find(l => l.textContent.includes('Active for future use'));
const capLabel = dlg.querySelectorAll('label').find(l => l.textContent.trim() === 'Concurrent session capacity');
const capHead = capLabel?.parentElement;
const capField = capLabel?.closest('.field');
const helpBtn = capHead?.children.find(k => k.tagName === 'BUTTON' && k.hasAttribute('data-help'));
const capInput = capField?.querySelector('input');
const descId = capInput?.getAttribute('aria-describedby') || '';
const descEl = descId ? capField?.querySelector('#' + descId) : null;
console.log(JSON.stringify({{
  activeHint: activeLabel?.querySelector('.hint')?.textContent || '',
  notices: dlg.querySelectorAll('.notice').map(n => n.textContent),
  headClass: capHead?.className || '',
  helpImmediatelyAfterLabel: !!helpBtn && capHead?.children.indexOf(helpBtn) === capHead?.children.indexOf(capLabel) + 1,
  helpAriaLabel: helpBtn?.getAttribute('aria-label') || '',
  helpTip: helpBtn?.getAttribute('data-tip') || '',
  descClass: descEl?.className || '',
  descText: descEl?.textContent || '',
  failures,
}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['activeHint'] == ''
    assert got['notices'] == []
    assert got['headClass'] == 'field-head'
    assert got['helpImmediatelyAfterLabel'] is True
    assert got['helpAriaLabel'] == 'About Concurrent session capacity'
    expected_tip = 'Capacity counts simultaneous sessions consuming this resource, including sessions in child locations. It does not count people.'
    assert got['helpTip'] == expected_tip
    assert got['descClass'] == 'sr-only'
    assert got['descText'] == expected_tip


def test_access_review_routes_cards_show_state_only(client_modules):
    gov_url = json.dumps((client_modules / 'governance.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    got = _run_node(BASE_DOM + f"""
globalThis.fetch = async path => {{
  const url = String(path);
  if (url.includes('/api/review-routes')) return json({{routes: [], total: 0, has_more: false}});
  if (url.includes('/api/self-approval')) return json({{actions: [], permissions: [], limits: {{default_days: 30}}}});
  if (url.includes('/api/review-delegations')) return json({{delegations: [], reviewers: [], delegations_partial: false, reviewers_partial: false}});
  return json({{}});
}};
const dom = await import({dom_url});
dom.setWeekStart(6, 'UTC');
const gov = await import({gov_url});
const target = document.createElement('div');
document.body.append(target);
const pageCtx = {{
  ...ctx,
  me: {{...ctx.me, identity_id: 'admin-1', display_name: 'Admin User', roles: ['admin', 'approver']}},
}};
await gov.routingPage(pageCtx, target, {{phone: false}});
const defaultCard = target.querySelector('.route-default');
const urgentCard = target.querySelector('.urgent-route-state');
const selfEmpty = target.querySelector('.empty-state');
console.log(JSON.stringify({{
  pageText: target.textContent,
  defaultText: defaultCard?.textContent || '',
  defaultParagraphs: defaultCard?.querySelectorAll('p').map(p => p.textContent) || [],
  urgentText: urgentCard?.textContent || '',
  selfTitle: selfEmpty?.querySelector('h2')?.textContent || '',
  selfParagraphs: selfEmpty?.querySelectorAll('p').map(p => p.textContent) || [],
  failures,
}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert 'In use' in got['defaultText']
    assert got['defaultParagraphs'] == []
    assert got['urgentText'] == 'Off'
    assert got['selfTitle'] == 'Nobody can approve their own work'
    assert got['selfParagraphs'] == []
    for removed in (
        'The review route applies automatically for the rota period.',
        'Every routine rota uses this until a review route is approved.',
        'Urgent amendments need an explicit route.',
        'Urgent is not offered on published rotas',
        'Every decision needs a second person.',
    ):
        assert removed not in got['pageText']


def test_staff_empty_inbox_shows_heading_only(client_modules):
    inbox_src = (client_modules / 'inbox_page.js').read_text(encoding='utf-8')
    inbox_fn = cut(inbox_src, r'\n(export async function inboxPage\(target, host\) \{.*?\n\})\n').replace(
        'export async function inboxPage', 'async function inboxPage', 1
    )
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    tv_url = json.dumps((client_modules / 'table_view.js').as_uri())
    got = _run_node(BASE_DOM + f"""
const dom = await import({dom_url});
const {{dataTable, tableFilters, tableSearch, openFiltered, renderMorePager}} = await import({tv_url});
const {{el, button, sectionHead, withIcon, iconButton, formatDate, departmentToday, toLocal, phoneQuery}} = dom;
const CAPABILITY = {{ADMIN: 'admin', COORDINATOR: 'coordinator'}};
const me = {{identity_id: 'staff-1', roles: ['staff'], organisation: {{timezone: 'UTC', week_start: 6}}}};
const permits = () => false;
const get = async () => ({{notifications: [], total: 0, unread_total: 0, has_more: false}});
const background = get;
const inboxRead = path => get(path);
const notify = () => {{}};
const reportError = () => {{}};
const couldntLoad = x => x;
const sessionChanged = () => false;
const refresh = async () => {{}};
const ackAll = async () => {{}};
const catalogueForm = () => {{}};
const zone = () => 'UTC';
const inboxUnreadOnly = () => false;
const inboxSearchQuery = () => '';
const inboxPath = () => '/api/notifications';
const inboxSig = () => '';
const noteItem = () => el('div');
const noteKindOf = () => ['info', 'bell', 'Notice'];
const noteRead = () => true;
const showUnread = () => {{}};
const renderPage = async () => {{}};
let inboxSnapshot = '', inboxDefaulted = '', inboxPending = null, inboxPendingPath = '', seenUnread = 0, seenActivity = 0, inboxPulseKey = null;
const host = {{
  me: () => me, ctx: () => ctx, permits, zone, seenUnread: () => seenUnread, seenActivity: () => seenActivity,
  renderSerial: () => 0, inboxUnreadOnly, inboxSearchQuery, inboxPath, inboxSig,
  takePending: path => {{ const p = inboxPending && inboxPendingPath === path ? inboxPending : null; inboxPending = null; inboxPendingPath = ''; return p; }},
  defaulted: () => inboxDefaulted, setDefaulted: id => {{ inboxDefaulted = id; }},
  setPulseKey: key => {{ inboxPulseKey = key; }}, setSnapshot: sig => {{ inboxSnapshot = sig; }},
  ackAll, noteItem, noteKindOf, noteRead, showUnread, refresh, renderPage,
}};
{inbox_fn}
const target = document.createElement('div');
document.body.append(target);
await inboxPage(target, host);
await settle();
const emptyBox = target.querySelector('.empty-state');
console.log(JSON.stringify({{
  title: emptyBox?.querySelector('h2')?.textContent || '',
  paragraphs: emptyBox?.querySelectorAll('p').map(p => p.textContent) || [],
  text: target.textContent,
  failures,
}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['title'] == 'Your inbox is clear'
    assert got['paragraphs'] == []
    assert 'Rota publications, reviews, requests, swaps and announcements for you appear here.' not in got['text']
