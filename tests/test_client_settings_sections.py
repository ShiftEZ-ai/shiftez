"""Client unit tests for Configuration's settings sections, driven through the compiled modules with only fetch replaced:
1. Every setting Department settings held is on exactly one section, and each section saves the one department.settings
   payload with the same fields as before, whichever of them it changes.
2. The save bar names what changed, a value put back is no change, and the dialog lists each old and new value.
3. A value that differs from the contract's default says so and goes back to it.
4. Sign-in sessions keep inheriting what was left alone; Page display sends only what changed.
5. Undo of another section's save keeps the edits on screen, on the new revision.
"""
import json
import re
import subprocess

import pytest

from tests.test_client_form_answers import FORM_DOM

DEPT_DOM = FORM_DOM + r"""
const _observers = [];
globalThis.MutationObserver = class {
  constructor(cb) { this.cb = cb; this.targets = []; }
  observe(target, opts) { this.targets.push({target, opts: opts || {}}); _observers.push(this); }
  disconnect() { this.targets = []; }
};
const _notifyAttr = (node, attr) => {
  for (const obs of _observers) {
    for (const {target, opts} of obs.targets) {
      const hit = target === node || (opts.subtree && target.contains(node));
      if (hit && (!opts.attributeFilter || opts.attributeFilter.includes(attr))) {
        obs.cb([{type: 'attributes', target: node, attributeName: attr}]);
      }
    }
  }
};
Object.defineProperty(N.prototype, 'hidden', {
  get() { return 'hidden' in this.attrs; },
  set(v) { if (v) this.attrs.hidden = ''; else delete this.attrs.hidden; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'disabled', {
  get() { return !!this._disabled; },
  set(v) {
    const next = !!v;
    if (this._disabled !== next) {
      this._disabled = next;
      if (next) this.attrs.disabled = ''; else delete this.attrs.disabled;
      _notifyAttr(this, 'disabled');
    }
  },
  configurable: true,
});
Object.defineProperty(N.prototype, 'checked', {
  get() { return !!this._checked; },
  set(v) { this._checked = !!v; },
  configurable: true,
});
N.prototype.replaceWith = function (...ns) {
  const p = this.parentElement;
  if (!p) return;
  const idx = p.kids.indexOf(this);
  if (idx < 0) return;
  this.parentElement = null;
  const adopted = ns.map(n => {
    const node = typeof n === 'string' ? new N('#text', n) : n;
    node.remove();
    node.parentElement = p;
    return node;
  });
  p.kids.splice(idx, 1, ...adopted);
};
const _origDispatch = EventTarget.prototype.dispatchEvent;
N.prototype.dispatchEvent = function (ev) {
  let cur = this;
  while (cur) {
    _origDispatch.call(cur, ev);
    cur = ev.bubbles ? cur.parentElement : null;
  }
  return true;
};
const _origMatches = N.prototype.matches;
N.prototype.matches = function (s) {
  if (/^h[1-6]$/i.test(s.trim())) return this.tagName === s.trim().toUpperCase();
  return _origMatches.call(this, s);
};
N.prototype.checkValidity = function () {
  if (this.tagName === 'INPUT') {
    const raw = String(this.value ?? '').trim();
    if (this.hasAttribute('required') && !raw) return false;
    if (this.attrs.type === 'number' && raw !== '') {
      const num = Number(raw);
      if (!Number.isFinite(num)) return false;
      if (this.attrs.min !== undefined && num < Number(this.attrs.min)) return false;
      if (this.attrs.max !== undefined && num > Number(this.attrs.max)) return false;
    }
  }
  return true;
};
N.prototype.reportValidity = function () { return this.checkValidity(); };
document.getElementById = id => document.body.querySelector('#' + id);
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0,
  location: {origin: 'http://localhost', pathname: '/', hash: '#configuration/department', href: 'http://localhost/#configuration/department'},
});
"""



SESSIONS = {'idle_minutes': 60, 'max_hours': 24, 'idle_unlimited': False, 'max_unlimited': False,
            'agent_idle_days': 14, 'agent_max_days': 90, 'agent_limits': {'min': 1, 'max': 3650},
            'inherited': dict.fromkeys(('idle_minutes', 'max_hours', 'agent_idle_days', 'agent_max_days'), True),
            'defaults': {'idle_minutes': 60, 'max_hours': 24, 'agent_idle_days': 14, 'agent_max_days': 90},
            'limits': {'idle_minutes': {'min': 5, 'max': 1440}, 'max_hours': {'min': 1, 'max': 720}}}
BULK = {'bulk_max_items': 500, 'bulk_direct_max': 25, 'bulk_staged_days': 14, 'rate_bulk_preview_per_minute': 30,
        'bulk_resolve_max': 50000, 'bulk_page_size': 200, 'bulk_chunk_size': 250, 'bulk_async_threshold': 1000}
# What Department settings sent for an untouched department before its tabs became sections.
UNTOUCHED = {
    'department_name': 'Clinical Unit', 'department_revision': 7, 'organisation_name': 'Synthetic Health', 'timezone': 'UTC', 'week_start': 6,
    'weekend_days': [4, 5], 'leave_reason_display': 'type', 'swap_auto_prepare': True, 'swap_auto_publish': True,
    'swap_kinds_allowed': ['exchange', 'give'], 'swap_open_offers': True, 'swap_offer_window_days': 7, 'swap_open_offer_cap': 25,
    'announcement_send_time': '07:00', 'announcement_auto_reminder_days': None, 'announcement_reminder_interval_hours': 24,
    'score_check_enabled': False, 'agent_access_enabled': False, 'event_horizon_days': 365, 'event_receipt_window_days': 14,
    'cover_alert_lead_hours': [24, 2], 'policy_retire_approvals_required': 1}
# Sent only when changed, as before.
WHEN_CHANGED = {'operating_calendar_id', 'swap_review_route_id', 'share_people_between_departments', 'print_min_scale',
                'offline_duties_ttl_hours', 'bulk_settings', 'older_problems_stop', 'absence_can_publish_uncovered'}


def run_section(client_modules, kind, body, *, organisation=True, may=True, department=None, sessions=None):
    """Draws one section into `target` with a synthetic department; `commands` are what it sent."""
    url = lambda name: json.dumps((client_modules / name).as_uri())
    script = DEPT_DOM + f"""
for (const k of ['Element', 'HTMLElement', 'HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLButtonElement', 'HTMLFormElement', 'HTMLDialogElement', 'HTMLLabelElement'])
  if (!globalThis[k]) globalThis[k] = N;
// A rule across fields makes its field invalid, as in a browser.
N.prototype.setCustomValidity = function (m) {{ this._problem = m; }};
const _valid = N.prototype.checkValidity;
N.prototype.checkValidity = function () {{ return !this._problem && _valid.call(this); }};
N.prototype.reportValidity = N.prototype.checkValidity;
Object.defineProperty(N.prototype, 'placeholder', {{configurable: true, get() {{ return this.getAttribute('placeholder') || ''; }}, set(v) {{ this.setAttribute('placeholder', v); }}}});
let me = {{
  can_edit_organisation_settings: {json.dumps(organisation)},
  organisation: {{id: 'org-1', name: 'Synthetic Health', revision: 4, timezone: 'UTC', week_start: 6, share_people_between_departments: false}},
  department: {{id: 'dept-1', name: 'Clinical Unit', revision: 7, weekend_days: [4, 5], leave_reason_display: 'type',
    event_horizon_days: 365, event_receipt_window_days: 14, policy_retire_approvals_required: 1, display_settings: {{}}, ...{json.dumps(department or {})}}},
}};
const commands = [], reads = [], failing = new Set();
const reply = (body, status = 200) => new Response(JSON.stringify(body), {{status, headers: {{'Content-Type': 'application/json'}}}});
globalThis.fetch = async (url, opts) => {{
  const path = String(url).replace(/^https?:\/\/[^/]+/, '');
  if (path.startsWith('/api/commands')) {{
    const sent = JSON.parse(opts.body); commands.push(sent);
    return reply({{department: {{...me.department, revision: me.department.revision + 1}},
      ...(sent.kind === 'department.settings' ? {{organisation: {{...me.organisation, revision: me.organisation.revision + 1}}}} : {{}})}});
  }}
  reads.push(path);
  if (failing.has(path.split('?')[0])) return reply({{detail: 'Synthetic failure'}}, 503);
  if (path === '/api/access') return reply({{sessions: {json.dumps(sessions or SESSIONS)}}});
  if (path.startsWith('/api/review-routes')) return reply({{routes: [], has_more: false}});
  if (path === '/api/bulk/settings') return reply({{settings: {json.dumps(BULK)}}});
  if (path === '/api/organisation') return reply({{settings: {{invitation_days: 3, password_reset_hours: 24, invitation_email_domains: [], clear_leaver_absence_notes: true}},
    departments: [{{id: 'dept-1', name: 'Clinical Unit', people: 4, admins: ['Synthetic admin']}}, {{id: 'dept-2', name: 'Front desk', people: 0, admins: []}}]}});
  if (path === '/api/organisation/members') return reply({{members: [{{id: 'i-1', name: 'Synthetic member', disabled: false,
    roles: [{{id: 'b-1', revision: 1, department_id: 'dept-2', role: 'coordinator', starts_on: '2020-01-01', ends_on: null}}]}}]}});
  if (path === '/api/me') return reply(me);
  return reply({{}});
}};
const defs = await import({url('settings_defs.js')});
const pages = await import({url('settings_pages.js')});
const api = await import({url('api.js')});
let leave = () => false, drawn = 0;
const patch = r => {{ if (r.department) me.department = r.department; if (r.organisation) me.organisation = r.organisation; }};
const host = {{me: () => me, may: () => {json.dumps(may)}, saved: async r => {{ patch(r); drawn++; }}, patched: patch, discard: () => {{}}, reload: () => {{}},
  setLeave: d => {{ leave = d; }}, navigate: () => {{}}, calendars: () => [], opens: () => false}};
const target = document.createElement('div');
document.body.append(target);
const draw = async kind => {{ target.replaceChildren();
  if (kind === 'display') pages.displaySection(target, host);
  else if (kind === 'sign_in_sessions') await pages.sessionsSection(target, host, () => true);
  else if (kind === 'organisation') await pages.organisationSection(target, host, () => true);
  else await pages.departmentSection(target, kind, host, () => true); }};
const rowOf = key => target.querySelectorAll('[data-setting]').find(r => r.getAttribute('data-setting') === key);
const named = (key, words) => rowOf(key).querySelectorAll('button').find(b => (b.getAttribute('aria-label') || b.textContent).startsWith(words));
const control = key => rowOf(key).querySelector('input,select');
const fire = c => {{ for (const type of ['input', 'change']) c.dispatchEvent(new Event(type, {{bubbles: true}})); }};
const put = (key, value) => {{ const c = control(key); if (typeof value === 'boolean') c.checked = value; else c.value = String(value); fire(c); }};
const bar = () => target.querySelector('.save-bar'), saveButton = () => bar().querySelectorAll('button').at(-1);
const until = async done => {{ for (let i = 0; i < 400 && !done(); i++) await new Promise(r => setTimeout(r, 5)); }};
const save = async reason => {{ const sent = commands.length, was = drawn; saveButton().click(); const d = document.body.querySelectorAll('dialog').at(-1);
  if (!d) return null; const said = d.textContent; d.querySelector('textarea').value = reason;
  d.querySelector('form').dispatchEvent(new Event('submit', {{bubbles: true, cancelable: true}})); await until(() => commands.length > sent && drawn > was); return said; }};
const described = c => (c.getAttribute('aria-describedby') || '').split(' ').filter(Boolean).map(id => target.querySelector('#' + id)?.textContent);
await draw({json.dumps(kind)});
const out = {{}};
{body}
console.log(JSON.stringify(out));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_every_department_setting_keeps_one_place_and_the_same_payload(client_modules):
    out = run_section(client_modules, 'department', """
out.keys = {}; out.missing = [];
for (const kind of defs.DEPARTMENT_SECTIONS) {
  await draw(kind);
  out.keys[kind] = target.querySelectorAll('.set-row').map(r => r.getAttribute('data-setting'));
  for (const [key] of defs.settingsOf(kind)) if (!rowOf(key)) out.missing.push(key);
}
const saved = defs.savedSettings(me.department, me.organisation, {'bulk_max_items': 500, 'bulk_direct_max': 25, 'bulk_staged_days': 14, 'rate_bulk_preview_per_minute': 30});
out.untouched = defs.settingsPayload(saved, saved, 7, 'x');
""")
    placed = [key for keys in out['keys'].values() for key in keys]
    assert out['missing'] == [] and len(placed) == len(set(placed))
    sent = (set(UNTOUCHED) | WHEN_CHANGED) - {'department_revision', 'bulk_settings'} | set(BULK)
    organisation = {'organisation_name', 'timezone', 'week_start', 'share_people_between_departments'}
    assert set(placed) == sent - organisation  # on the Organisation page
    assert out['untouched'] == {**UNTOUCHED, 'reason': 'x'}


@pytest.mark.parametrize('kind,key,value,sent', [
    ('department', 'department_name', 'Renamed Unit', {'department_name': 'Renamed Unit'}),
    ('department', 'print_min_scale', 85, {'print_min_scale': 0.85}),
    ('department', 'offline_duties_ttl_hours', 0, {'offline_duties_ttl_hours': 0}),
    ('swaps', 'swap_offer_window_days', 10, {'swap_offer_window_days': 10}),
    ('swaps', 'swap_auto_publish', False, {'swap_auto_publish': False}),
    ('changes', 'policy_retire_approvals_required', 2, {'policy_retire_approvals_required': 2}),
    ('changes', 'older_problems_stop', True, {'older_problems_stop': True}),
    ('changes', 'absence_can_publish_uncovered', False, {'absence_can_publish_uncovered': False}),
    ('changes', 'bulk_direct_max', 12, {'bulk_settings': {**BULK, 'bulk_direct_max': 12}}),
    ('reminders', 'announcement_send_time', '06:30', {'announcement_send_time': '06:30'}),
    ('reminders', 'announcement_auto_reminder_days', 3, {'announcement_auto_reminder_days': 3}),
    ('reminders', 'event_horizon_days', 120, {'event_horizon_days': 120}),
    ('ai', 'agent_access_enabled', True, {'agent_access_enabled': True}),
])
def test_one_changed_setting_changes_only_its_own_part_of_the_payload(client_modules, kind, key, value, sent):
    out = run_section(client_modules, kind, f"""
put({json.dumps(key)}, {json.dumps(value)});
await save('A synthetic reason');
out.sent = commands;
""")
    [command] = out['sent']
    assert command['kind'] == 'department.settings'
    assert (command['target_id'], command['expected_revision']) == ('dept-1', 4)
    assert command['payload'] == {**UNTOUCHED, **sent, 'reason': 'A synthetic reason'}


def test_the_save_bar_names_changes_and_a_value_put_back_is_no_change(client_modules):
    out = run_section(client_modules, 'swaps', """
out.clean = [bar().hidden, leave()];
put('swap_offer_window_days', 10);
put('swap_open_offers', false);
out.edited = [bar().hidden, leave(), saveButton().dataset.changes];
out.marks = target.querySelectorAll('.set-row.edited').map(r => r.getAttribute('data-setting'));
put('swap_open_offers', true);
out.oneLeft = saveButton().dataset.changes;
out.dialog = await save('Longer offers');
put('swap_offer_window_days', 7);
out.back = [bar().hidden, leave()];
""")
    assert out['clean'] == [True, False]
    assert out['edited'] == [False, True, 'Open swap offers, Swap offer open for']
    assert out['marks'] == ['swap_open_offers', 'swap_offer_window_days']
    assert out['oneLeft'] == 'Swap offer open for'
    assert 'Swap offer open for: 7 days → 10 days' in out['dialog']
    assert out['back'] == [True, False]


def test_a_changed_default_is_said_and_put_back(client_modules):
    out = run_section(client_modules, 'swaps', """
const said = key => { const d = rowOf(key).querySelector('.set-default'); return d && !d.hidden ? d.textContent.trim() : null; };
out.before = [said('swap_offer_window_days'), said('swap_open_offer_cap'), said('swap_review_route_id')];
named('swap_offer_window_days', 'Use default').click();
out.after = [control('swap_offer_window_days').value, said('swap_offer_window_days')];
await save('Back to the default');
out.sent = commands[0].payload.swap_offer_window_days;
""", department={'swap_offer_window_days': 30})
    assert out['before'] == ['Default: 7 days Use default', None, None]
    assert out['after'] == ['7', None]
    assert out['sent'] == 7


def test_a_switch_put_back_to_default_updates_the_save_bar(client_modules):
    out = run_section(client_modules, 'swaps', """
put('swap_open_offers', false);
out.changed = [
    bar().hidden,
    saveButton().dataset.changes,
    target.querySelectorAll('.set-row.edited').map(r => r.getAttribute('data-setting')),
];
named('swap_open_offers', 'Use default').click();
out.restored = [
    control('swap_open_offers').checked,
    bar().hidden,
    saveButton().dataset.changes,
    target.querySelectorAll('.set-row.edited').map(r => r.getAttribute('data-setting')),
];
""", department={'swap_open_offers': True})
    assert out['changed'] == [False, 'Open swap offers', ['swap_open_offers']]
    assert out['restored'] == [True, True, '', []]


def test_lead_times_are_added_and_removed_never_formatted_by_hand(client_modules):
    out = run_section(client_modules, 'reminders', """
const removes = () => row.querySelectorAll('button').filter(b => (b.getAttribute('aria-label') || '').startsWith('Remove '));
const row = rowOf('cover_alert_lead_hours'), add = row.querySelector('input'), shown = () => row.querySelectorAll('li .sr-only').map(l => l.textContent);
const enter = v => { add.value = v; add.dispatchEvent(Object.assign(new Event('keydown', {bubbles: true, cancelable: true}), {key: 'Enter'})); };
out.start = shown();
enter('48'); out.added = shown();
enter('48'); out.twice = [shown().length, add._problem];
add.value = ''; add.dispatchEvent(new Event('input', {bubbles: true}));
removes()[1].click(); out.removed = shown();
removes()[0].click(); out.last = [shown(), removes()[0].disabled];
await save('Fewer alerts');
out.sent = commands[0].payload.cover_alert_lead_hours;
""")
    assert out['start'] == ['24 hours before', '2 hours before']
    assert out['added'] == ['48 hours before', '24 hours before', '2 hours before']
    assert out['twice'] == [3, 'Use each lead time once.']
    assert out['removed'] == ['48 hours before', '2 hours before']
    assert out['last'] == [['2 hours before'], True]  # one always stays
    assert out['sent'] == [2]


def test_organisation_settings_say_who_may_change_them(client_modules):
    out = run_section(client_modules, 'organisation', """
const keys = ['organisation_name', 'timezone', 'week_start', 'share_people_between_departments'];
out.locked = keys.map(k => control(k).disabled);
out.why = keys.map(k => described(control(k)).includes('Ask an Installation admin to change organisation-wide settings.'));
out.rest = !!rowOf('invitation_days'); out.reads = reads;
""", organisation=False)
    assert out == {'locked': [True] * 4, 'why': [True] * 4, 'rest': False, 'reads': []}


def test_the_organisation_page_sends_only_what_changed(client_modules):
    out = run_section(client_modules, 'organisation', """
out.missing = defs.settingsOf('organisation').map(([k]) => k).filter(k => !rowOf(k));
out.said = target.textContent;
put('week_start', '1'); put('invitation_email_domains', 'Example.org, clinic.example.org'); put('invitation_days', 7);
put('clear_leaver_absence_notes', false);
await save('A synthetic reason');
out.sent = commands;
""")
    assert out['missing'] == []
    assert 'Synthetic member' in out['said'] and 'Coordinator · Front desk' in out['said']
    assert 'Front desk' in out['said'] and 'No active admin' in out['said']
    [command] = out['sent']
    assert (command['kind'], command['target_id'], command['expected_revision']) == ('organisation.settings', 'org-1', 4)
    assert command['payload'] == {'week_start': 1, 'reason': 'A synthetic reason', 'settings': {
        'invitation_days': 7, 'invitation_email_domains': ['Example.org', 'clinic.example.org'],
        'clear_leaver_absence_notes': False}}


def test_the_removal_dialog_says_what_the_organisation_setting_does(client_modules):
    out = run_section(client_modules, 'department', f"""
const {{removeDetailsText}} = await import({json.dumps((client_modules / 'terms.js').as_uri())});
out.cleared = removeDetailsText(true); out.kept = removeDetailsText(false);
""")
    texts = 'the notes and document references on their absence reports'
    removed, _, rest = out['cleared'].partition('are removed for good')
    assert texts in removed and texts not in rest.lower()
    removed, _, rest = out['kept'].partition('are removed for good')
    assert texts not in removed and f'{texts} are kept' in rest.lower()
    for said in (out['cleared'], out['kept']):
        assert 'private leave reasons and notes' in said and 'Rotas, publications and the audit log keep what they recorded' in said
        assert 'The dates and kinds of their leave and absences stay' in said


@pytest.mark.parametrize('on,may,locked', [(False, False, True), (True, False, False), (False, True, False)])
def test_only_developers_turn_agent_access_on_and_any_admin_turns_it_off(client_modules, on, may, locked):
    out = run_section(client_modules, 'ai', """
out.locked = control('agent_access_enabled').disabled;
out.why = described(control('agent_access_enabled')).join(' ');
if (!out.locked) { put('agent_access_enabled', !control('agent_access_enabled').checked); await save('Switch it'); out.sent = commands[0].payload.agent_access_enabled; }
""", may=may, department={'agent_access_enabled': on})
    assert out['locked'] is locked
    assert ('Only Developers turn on agent access.' in out['why']) is locked
    if not locked:
        assert out['sent'] is (not on)


def test_safety_retirement_never_reads_as_optional(client_modules):
    out = run_section(client_modules, 'changes', """
const c = control('policy_retire_approvals_required');
out.says = described(c).join(' '); out.bounds = [c.getAttribute('min'), c.getAttribute('max')];
""")
    assert 'Retiring a safety rule needs approval from at least two different people' in out['says']
    assert out['bounds'] == ['1', '3']


def test_unread_bulk_limits_are_read_only_and_never_sent(client_modules):
    out = run_section(client_modules, 'department', """
failing.add('/api/bulk/settings');
await draw('changes');
out.note = target.textContent.includes('Couldn’t load the bulk limits.');
out.locked = ['bulk_max_items', 'bulk_direct_max', 'bulk_staged_days', 'rate_bulk_preview_per_minute'].map(k => [control(k).disabled, control(k).value]);
put('policy_retire_approvals_required', 2);
await save('Two approvers');
out.sent = 'bulk_settings' in commands[0].payload;
""")
    assert out == {'note': True, 'locked': [[True, '']] * 4, 'sent': False}


def test_sessions_keep_inheriting_what_was_left_alone(client_modules):
    out = run_section(client_modules, 'sign_in_sessions', """
put('agent_idle_days', 100);
put('agent_max_days', 30);
out.refused = [await save('Wrong order'), commands.length];
put('agent_idle_days', 21);
put('agent_max_days', 95);
await save('Shorter agent access');
out.sent = commands[0];
""")
    assert out['refused'] == [None, 0]
    assert out['sent']['kind'] == 'department.sessions' and out['sent']['expected_revision'] == 7
    assert out['sent']['payload'] == {'idle_minutes': None, 'max_hours': None, 'idle_unlimited': False, 'max_unlimited': False,
                                      'agent_idle_days': 21, 'agent_max_days': 95, 'reason': 'Shorter agent access'}


def test_an_unlimited_session_warns_and_keeps_its_saved_number(client_modules):
    own = {**SESSIONS, 'inherited': dict.fromkeys(SESSIONS['inherited'], False)}
    out = run_section(client_modules, 'sign_in_sessions', """
const warning = target.querySelector('.notice');
out.before = warning.hidden;
put('idle_minutes', 4);
put('idle_unlimited', true);
out.after = [warning.hidden, control('idle_minutes').disabled];
await save('Shared desk');
out.sent = [commands[0].payload.idle_minutes, commands[0].payload.idle_unlimited];
""", sessions=own)
    assert out == {'before': True, 'after': [False, True], 'sent': [60, True]}


def test_page_display_sends_only_what_changed(client_modules):
    out = run_section(client_modules, 'display', """
put('max_areas', 3);
await save('More areas');
await draw('display');
put('max_areas', 2); put('rule_catalogue', true);
await save('Catalogue');
out.sent = commands.map(c => [c.kind, c.payload]);
""")
    assert out['sent'][0] == ['department.display', {'whereabouts': {'area_share': 25, 'max_areas': 3}, 'reason': 'More areas'}]
    assert out['sent'][1] == ['department.display', {'rule_catalogue': True, 'reason': 'Catalogue'}]


def test_undo_of_another_sections_save_keeps_the_edits_on_the_new_revision(client_modules):
    out = run_section(client_modules, 'department', """
put('department_name', 'Unsaved name');
await api.applyUndone([{kind: 'department.sessions', result: {department: {...me.department, revision: 9}}}]);
out.kept = [control('department_name').value, bar().hidden, me.department.revision];
await save('Now saved');
out.sent = [commands[0].payload.department_name, commands[0].payload.department_revision];
""")
    assert out == {'kept': ['Unsaved name', False, 9], 'sent': ['Unsaved name', 9]}


def test_the_footer_says_unsaved_then_the_time_it_was_saved(client_modules):
    out = run_section(client_modules, 'swaps', """
const foot = () => target.querySelector('.footer-status').textContent;
out.clean = foot();
put('swap_offer_window_days', 9); out.edited = foot();
put('swap_offer_window_days', 7); out.back = foot();
me.department.updated_at = '2026-10-10T09:15:00Z'; await draw('swaps');
out.saved = foot();
""")
    assert out == {'clean': 'Saved', 'edited': 'Unsaved changes', 'back': 'Saved', 'saved': out['saved']}
    assert re.fullmatch(r'Saved \d\d:15', out['saved'])


def test_pictures_say_what_the_server_does(client_modules):
    """The week starts on the chosen day; a swap's steps say who acts; automatic reminders repeat at the longer of the two
    settings (services/announcements.py), never simply at the hours between reminders."""
    week = run_section(client_modules, 'department', """
const cells = () => rowOf('weekend_days').querySelectorAll('input').map(i => Number(i.value));
out.saved = cells(); me.organisation.week_start = 0; await draw('department'); out.monday = cells();
""")
    assert week['saved'] == [6, 0, 1, 2, 3, 4, 5] and week['monday'] == [0, 1, 2, 3, 4, 5, 6]
    swaps = run_section(client_modules, 'swaps', """
const steps = () => target.querySelector('.set-flow').children.map(li => li.querySelector('b').textContent + ': ' + li.querySelector('small').textContent);
put('swap_auto_prepare', false); put('swap_auto_publish', true); out.steps = steps();
put('swap_auto_prepare', true); put('swap_auto_publish', false); out.other = steps();
""")
    assert swaps['steps'] == ['Both agree: Staff', 'Submitted: A coordinator', 'Approved: Rota review route', 'Published: Automatic']
    assert swaps['other'][1] == 'Submitted: Automatic' and swaps['other'][3] == 'Published: A coordinator'
    reminders = run_section(client_modules, 'reminders', """
const line = () => target.querySelector('.set-timeline').children.map(li => li.querySelector('b').textContent);
out.none = line(); put('announcement_auto_reminder_days', 2); put('announcement_reminder_interval_hours', 24); out.days = line();
put('announcement_reminder_interval_hours', 72); out.hours = line();
""")
    assert reminders['none'][1:] == ['No reminders']
    assert reminders['days'][1:] == ['2 days later', 'Every 2 days'] and reminders['hours'][1:] == ['2 days later', 'Every 3 days']


def test_the_whole_meaning_shows_while_a_setting_is_changed(client_modules):
    out = run_section(client_modules, 'swaps', """
const said = () => rowOf('swap_open_offers').querySelectorAll('.set-line').filter(n => !n.hidden).map(n => n.textContent);
out.quiet = said(); out.described = described(control('swap_open_offers')); put('swap_open_offers', false); out.changing = said();
""")
    assert out['quiet'] == ['To everyone eligible. First to answer takes it.']
    [whole] = out['described']
    assert whole.startswith('Staff may offer a duty to every eligible colleague') and out['changing'] == [whole]


def test_no_setting_shows_more_than_a_short_line(client_modules):
    lines = run_section(client_modules, 'swaps', """
out.lines = Object.entries(defs.SETTINGS).flatMap(([kind, list]) => Object.entries(list).map(([key, d]) => [kind + '.' + key, d.line || '']));
""")['lines']
    assert len(lines) > 80
    assert [line for line in lines if len(line[1].split()) > 9] == []


RELOAD = """
let routes = [{id: 'r1', name: 'First route'}, {id: 'r2', name: 'Second route'}].map(r => ({...r, purpose: 'swap', status: 'active'}));
const plain = globalThis.fetch;
// As in a browser, a list holds only what it offers.
const make = document.createElement.bind(document);
document.createElement = tag => { const n = make(tag); if (tag !== 'select') return n; let held = '';
  const offers = v => n.querySelectorAll('option').some(o => String(o.attrs.value ?? o.value ?? '') === v);
  Object.defineProperty(n, 'value', {get: () => offers(held) ? held : '', set: v => { held = String(v); }}); return n; };
globalThis.fetch = async (url, opts) => String(url).includes('/api/review-routes') ? reply({routes, has_more: false})
  : String(url).includes('/api/commands') ? reply({error: {code: 'STALE_REVISION', message: 'x'}}, 409) : plain(url, opts);
const box = () => target.querySelector('.two-editors'), said = () => box().querySelectorAll('.notice').map(n => n.textContent);
const reloaded = async (kind, meanwhile) => {
  host.reload = async () => { await meanwhile(); await draw(kind); };
  saveButton().click(); const d = document.body.querySelectorAll('dialog').at(-1); d.querySelector('textarea').value = 'Synthetic reason';
  d.querySelector('form').dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
  const again = () => target.querySelectorAll('button').find(b => b.textContent === 'Reload'); await until(again);
  const old = target.querySelector('.settings-rows'); again().click(); await until(() => target.querySelector('.settings-rows') && target.querySelector('.settings-rows') !== old && box()); };
"""


def test_an_entry_without_a_place_after_reload_is_said(client_modules):
    """A choice that is gone, and a setting that can no longer be changed: neither goes without a word."""
    gone = run_section(client_modules, 'swaps', RELOAD + """
await draw('swaps'); put('swap_review_route_id', 'r2'); put('swap_open_offer_cap', 9);
await reloaded('swaps', () => { routes = routes.slice(0, 1); });
out.said = said(); out.hidden = box().hidden; out.values = [control('swap_review_route_id').value, control('swap_open_offer_cap').value];
""", department={'swap_review_route_id': 'r1'})
    assert gone['said'] == ['“Who approves swaps” no longer offers your entry “Second route”; it was not saved.']
    assert gone['hidden'] is False and gone['values'] == ['r1', '9']  # what still has its place is put back
    locked = run_section(client_modules, 'organisation', RELOAD + """
put('organisation_name', 'My name for it');
await reloaded('organisation', () => { me = {...me, can_edit_organisation_settings: false}; });
out.said = said(); out.value = control('organisation_name').value;
""")
    assert locked == {'said': ['“Organisation name” can no longer be changed here; your entry “My name for it” was not saved.'], 'value': 'Synthetic Health'}


WAITING = RELOAD + """
await draw('swaps'); put('swap_open_offer_cap', 9);
await reloaded('swaps', () => { me = {...me, department: {...me.department, revision: 8, swap_open_offer_cap: 5}}; });
const asks = () => /9 offers/.test(box().textContent) && !box().hidden;
"""


@pytest.mark.parametrize('beside', ['', "put('swap_offer_window_days', 3);"], ids=['alone', 'beside-another-edit'])
def test_a_question_without_an_answer_is_unsaved_for_undo_and_leaving(client_modules, beside):
    """Both changed the cap and nobody has chosen yet: no Undo and no closing of the page drops the typed 9 unsaid."""
    entry = {'id': 'e1', 'at': '2026-12-25T10:00:00Z', 'actor': 'Synthetic Person', 'reason': 'Synthetic', 'first': False,
             'department': None, 'changes': [{'section': 'swaps', 'field': 'swap_open_offer_cap', 'known': True, 'was': 25, 'now': 5, 'about': None}],
             'undo': {'kind': 'department.settings.restore', 'target_id': 'dept-1', 'expected_revision': 8, 'latest': True,
                      'payload': {'history_id': '01900000-0000-7000-8000-000000000001'}}}
    out = run_section(client_modules, 'swaps', WAITING + beside + """
const dom = await import({}), before = globalThis.fetch;
globalThis.fetch = async (url, opts) => String(url).includes('/api/settings/history') ? reply({{entries: [{}], next_cursor: null, sections: ['swaps']}}) : before(url, opts);
out.unsaved = [asks(), leave(), target.querySelector('.save-bar').hidden, dom.typedWords([target]).join().includes('9 offers')];
const buttonNamed = (root, words) => root.querySelectorAll('button').find(b => words.test([b.textContent, b.attrs['aria-label'], b.attrs.title, b.attrs['data-tip']].join(' ')));
buttonNamed(target, /history/i).click(); await until(() => buttonNamed(document.body, /Undo this change/)); buttonNamed(document.body, /Undo this change/).click();
await until(() => document.body.textContent.includes('Save or discard your changes first.')); out.history = [document.body.textContent.includes('Save or discard your changes first.'), asks()];
let redrawn = 0; api.onUndone(async () => {{ redrawn++; await draw('swaps'); }});
await api.applyUndone([{{kind: 'department.sessions', result: {{department: {{...me.department, revision: 9}}}}}}]);
out.section = [redrawn, asks()];
const sent = commands.length; saveButton().click(); out.save = [commands.length - sent, asks()];
const theirs = box().querySelectorAll('input').at(-1); theirs.checked = true; theirs.dispatchEvent(new Event('change', {{bubbles: true}}));
out.answered = [saveButton().disabled, leave()];
""".format(json.dumps((client_modules / 'dom.js').as_uri()), json.dumps(entry)))
    assert out == {'unsaved': [True, True, False, True], 'history': [True, True], 'section': [0, True], 'save': [0, True],
                   'answered': [not beside, bool(beside)]}


def test_a_section_that_is_not_shown_again_names_every_entry(client_modules):
    out = run_section(client_modules, 'department', RELOAD + """
put('department_name', 'My ward');
host.reload = async () => { target.replaceChildren(); };
saveButton().click(); const d = document.body.querySelectorAll('dialog').at(-1); d.querySelector('textarea').value = 'Synthetic reason';
d.querySelector('form').dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
const again = () => target.querySelectorAll('button').find(b => b.textContent === 'Reload'); await until(again); again().click();
await until(() => document.body.textContent.includes('were not saved')); out.said = document.body.textContent.includes('your entries were not saved: Department name “My ward”');
""")
    assert out == {'said': True}


def test_a_setting_that_is_gone_is_said_and_joined_settings_are_one_question(client_modules):
    out = run_section(client_modules, 'sign_in_sessions', f"""
const r = await import({json.dumps((client_modules / 'settings_rows.js').as_uri())}), of = key => defs.defOf('sign_in_sessions', key);
const rows = (saved, keys) => r.settingRows('sign_in_sessions', saved, keys.map(k => [k, k.endsWith('unlimited') ? r.switchControl(of(k), saved[k]) : r.numberControl(of(k), saved[k], {{min: 1}})]));
const all = ['idle_minutes', 'idle_unlimited', 'max_hours', 'max_unlimited'], was = {{idle_minutes: 60, idle_unlimited: false, max_hours: 24, max_unlimited: false}};
const mine = rows(was, all);
const page = mine.panel(), typed = page.querySelectorAll('input'); typed[0].value = '30'; typed.at(-2).value = '12';
const kept = mine.typed(), now = rows({{...was, idle_unlimited: true}}, all.slice(0, 2)), {{asks, lost}} = now.putBack(kept);
out.kept = kept.now; out.lost = lost; out.lines = asks.map(a => a.lines);
// The same new value from both is no question; what this person typed beside it is still theirs to keep.
const both = rows({{...was, idle_unlimited: true}}, all.slice(0, 2)), agreed = both.putBack({{start: was, now: {{idle_minutes: 30, idle_unlimited: true}}, said: {{idle_minutes: ['x', 'x'], idle_unlimited: ['x', 'x']}}}});
out.agreed = [agreed, both.values().idle_minutes, both.values().idle_unlimited];
asks[0].pick('mine'); out.mine = [now.values().idle_minutes, now.values().idle_unlimited];
asks[0].pick('theirs'); out.theirs = [now.values().idle_minutes, now.values().idle_unlimited];
""")
    assert out['kept'] == {'idle_minutes': 30, 'max_hours': 12}
    assert out['lost'] == ['“Longest session” is no longer here; your entry “12 hours” was not saved.']
    assert out['lines'] == [[{'label': 'Sign out after inactivity', 'mine': '30 minutes', 'theirs': '60 minutes'},
                             {'label': 'No inactivity limit', 'mine': 'Off', 'theirs': 'On'}]]
    assert out['mine'] == [30, False] and out['theirs'] == [60, True]
    assert out['agreed'] == [{'asks': [], 'lost': []}, 30, True]


def test_unanswered_cap_survives_a_second_live_reload(client_modules):
    live = json.dumps((client_modules / 'changed_while_editing.js').as_uri())
    out = run_section(client_modules, 'swaps', WAITING + f"const live = await import({live});" + """
host.reload = async () => draw('swaps');
const again = () => target.querySelectorAll('button').find(b => b.textContent === 'Reload');
out.waiting = [];
for (const cap of [6, 6]) {
  me.department = {...me.department, revision: me.department.revision + 1, swap_open_offer_cap: cap};
  live.notifyChangedWhileEditing([{scope: 'settings'}]);
  await until(again); const old = box(); again().click(); await until(() => box() && box() !== old);
  out.waiting.push([asks(), box().textContent.includes('6 offers'), leave(), control('swap_open_offer_cap').value]);
}
const mine = box().querySelector('input');
if (mine) { mine.checked = true; mine.dispatchEvent(new Event('change', {bubbles: true})); }
out.picked = [control('swap_open_offer_cap').value, leave()];
""")
    assert out == {'waiting': [[True, True, True, '6']] * 2, 'picked': ['9', True]}
