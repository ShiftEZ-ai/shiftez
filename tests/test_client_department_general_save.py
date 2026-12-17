"""Client unit tests for Department settings General save placement:
1. The Department settings form's Unsaved changes save bar sits inside the Department settings card itself
   (immediately under the tabbed General/Swaps/Announcements/Governance/Advanced form, ahead of Name and logo,
   Sign-in sessions, Rules page and Where is everyone).
2. Untouched, neither the General card nor Where is everyone exposes an active Save button; editing Department name
   reveals and enables Save settings inside the Department name card, and pressing the nearest Save button under
   Department name opens Save department settings and sends department.settings (never Save Where is everyone).
3. Editing Where is everyone reveals and enables its own card-level Save, preserves validation, opens
   Save Where is everyone, sends department.display on its drawn revision, and hides Save again on revert or save.
"""
import json
import subprocess

from tests.test_client_app_fragments import cut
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


def _run_department_page(client_modules, body, *, can_edit_organisation=True):
    app_src = (client_modules / 'app.js').read_text(encoding='utf-8')
    dept_fn = cut(app_src, r'\n(async function departmentSettingsPage\(target, mySerial\) \{.*?\n\})\n')
    rules_fn = cut(app_src, r'\n(function ruleCataloguePanel\(saved\) \{.*?\n\})\n')
    where_fn = cut(app_src, r'\n(function whereaboutsPanel\(saved, onDirty\) \{.*?\n\})\n')

    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    gen_url = json.dumps((client_modules / 'generated.js').as_uri())
    terms_url = json.dumps((client_modules / 'terms.js').as_uri())
    base_url = json.dumps((client_modules / 'settings_base.js').as_uri())
    findings_url = json.dumps((client_modules / 'findings.js').as_uri())
    gov_url = json.dumps((client_modules / 'governance.js').as_uri())
    rc_url = json.dumps((client_modules / 'rule_catalogue.js').as_uri())

    harness = DEPT_DOM + f"""
const DOM_URL = {dom_url};
const GEN_URL = {gen_url};
const TERMS_URL = {terms_url};
const BASE_URL = {base_url};
const FINDINGS_URL = {findings_url};
const GOV_URL = {gov_url};
const RC_URL = {rc_url};
const dom = await import(DOM_URL);
const gen = await import(GEN_URL);
const {{TERMS}} = await import(TERMS_URL);
const {{drawnBase}} = await import(BASE_URL);
const {{LEAVE_DISPLAY_CHOICES}} = await import(FINDINGS_URL);
const {{SWAP_KIND_WORDS}} = await import(GOV_URL);
const {{SAFETY_RETIREMENT_NOTICE}} = await import(RC_URL);
const {{
  el, field, select, multi, check, tabs, button, saveBar, sectionHead,
  helpButton, attachHelp, inlineCheck, note, readFailed, weekdayOptions, roleLabel,
  footerStatus, markSettingsSaved, settingsSavedAt, paintSettingsFooter,
  CAPABILITY, onlyHolders,
}} = dom;
const {{
  BULK_SETTING_FIELDS, COVER_ALERT_LEAD_TIMES, EVENT_HORIZON_MAX_DAYS, INSTALLATION_ADMIN_ROLE,
  MAX_APPROVALS_REQUIRED, OFFLINE_DUTIES_TTL_HOURS_DEFAULT, OFFLINE_DUTIES_TTL_HOURS_LIMITS,
  PRINT_MIN_SCALE_DEFAULT, PRINT_MIN_SCALE_LIMITS,
  SWAP_KINDS, SWAP_LIMITS, WHEREABOUTS_DEFAULTS, WHEREABOUTS_LIMITS,
}} = gen;

let renderSerial = 1, departmentTab = 'general', keptAccess = null, leaveCheck = null;
let me = {{
  can_edit_organisation_settings: {json.dumps(can_edit_organisation)},
  organisation: {{id: 'org-1', name: 'Synthetic Health', revision: 4, timezone: 'UTC', week_start: 6, share_people_between_departments: false}},
  department: {{
    id: 'dept-1', name: 'Clinical Unit', revision: 7,
    weekend_days: [4, 5], leave_reason_display: 'type',
    event_horizon_days: 365, event_receipt_window_days: 14,
    policy_retire_approvals_required: 1,
    display_settings: {{whereabouts: {{area_share: 25, max_areas: 2}}}},
  }},
}};
const confirmations = [], commands = [], notices = [];
const confirmAction = (title, description, onConfirm, label) => {{
  confirmations.push({{title, description, label, onConfirm}});
}};
const command = async (kind, payload, targetId, expectedRevision) => {{
  commands.push({{kind, payload, targetId, expectedRevision}});
  if (kind === 'department.settings') {{
    return {{
      department: {{...me.department, name: payload.department_name, revision: me.department.revision + 1}},
      organisation: {{...me.organisation, name: payload.organisation_name, revision: me.organisation.revision + 1}},
    }};
  }}
  if (kind === 'department.display') {{
    return {{
      department: {{
        ...me.department,
        revision: me.department.revision + 1,
        display_settings: {{...(me.department.display_settings || {{}}), ...payload}},
      }},
    }};
  }}
  return {{}};
}};
const notify = msg => notices.push(msg);
const settingsSaved = async result => {{
  if (result.organisation) me.organisation = result.organisation;
  if (result.department) me.department = result.department;
}};
const discardSettings = () => {{}};
const applyDisplay = () => {{}};
const ensureCatalogues = async () => {{}};
const rows = () => [];
const choices = () => [];
let may = () => true;
const kindLabel = () => 'Department settings';
const couldntLoad = what => 'Could not load ' + what + '.';
const sessionChanged = () => false;
const ruleCatalogueOn = () => false;
const alive = n => n.isConnected;
const setLeaveCheck = (_serial, fn) => {{ leaveCheck = fn; }};
const undoInPlace = () => {{}};
const watchChangedWhileEditing = () => ({{refused: () => false, stop: () => {{}}}});
const background = async () => me;
const refresh = async () => {{}};
const leaving = () => true;
const get = async url => {{
  if (url === '/api/access') return {{sessions: {{idle_minutes: 30, max_hours: 12, idle_unlimited: false, max_unlimited: false, inherited: {{idle_minutes: false, max_hours: false}}, defaults: {{idle_minutes: 30, max_hours: 12}}, limits: {{idle_minutes: {{min: 5, max: 1440}}, max_hours: {{min: 1, max: 720}}}}}}}};
  if (url.startsWith('/api/review-routes')) return {{routes: [], has_more: false}};
  if (url === '/api/bulk/settings') return {{settings: {{bulk_direct_max: 25, bulk_max_items: 500, bulk_staged_days: 14, rate_bulk_preview_per_minute: 30}}}};
  return {{}};
}};
const brandingPanel = async () => el('section', {{class: 'panel brand-settings'}}, el('h3', {{}}, 'Name and logo'), button('Edit', () => {{}}, 'secondary'));
const sessionsPanel = () => el('section', {{class: 'panel'}}, el('h3', {{}}, 'Sign-in sessions'), button('Edit session settings', () => {{}}, 'secondary'));

{dept_fn}
{rules_fn}
{where_fn}

const target = el('div', {{class: 'config-pane'}});
document.body.append(target);
await departmentSettingsPage(target, 1);

const isShown = node => {{
  let cur = node;
  while (cur) {{
    if (cur.hidden) return false;
    cur = cur.parentElement;
  }}
  return true;
}};
const inputFor = labelText => {{
  const label = target.querySelectorAll('label').find(l => l.textContent.trim().startsWith(labelText));
  if (!label) throw new Error('missing label: ' + labelText);
  return target.querySelector('#' + label.getAttribute('for'));
}};
const visibleSaveButtonsAfter = anchor => {{
  const all = target.all();
  const pos = all.indexOf(anchor);
  if (pos < 0) throw new Error('anchor not in target');
  return all.slice(pos + 1).filter(n => n.tagName === 'BUTTON' && isShown(n) && /save/i.test(n.textContent.trim()));
}};
const out = {{}};
{body}
console.log(JSON.stringify(out));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', harness], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_department_name_save_sits_inside_general_card_and_never_triggers_whereabouts(client_modules):
    out = _run_department_page(client_modules, r"""
const deptInput = inputFor('Department name');
const deptPanel = deptInput.closest('section');
const bar = target.querySelector('.save-bar');
const whereHeading = target.querySelectorAll('h3').find(h => h.textContent === 'Where is everyone');
const wherePanel = whereHeading.closest('section');
const whereSave = wherePanel.querySelectorAll('button').find(b => b.textContent.trim() === 'Save');

// 1. Clean initial state: saveBar is inside the Department settings card and hidden;
//    Where is everyone's Save is hidden & disabled so no neighbouring Save sits under Department name.
const panels = target.querySelectorAll('section');
out.initial = {
  barInDeptPanel: deptPanel.contains(bar),
  deptPanelBeforeWherePanel: panels.indexOf(deptPanel) < panels.indexOf(wherePanel),
  barHidden: bar.hidden,
  whereSaveShown: isShown(whereSave),
  whereSaveDisabled: whereSave.disabled,
  visibleSavesAfterDeptName: visibleSaveButtonsAfter(deptInput).map(b => b.textContent.trim()),
};

// 2. Edit Department name: Save settings appears inside the Department name card, ahead of Where is everyone.
deptInput.value = 'Renamed Clinical Unit';
deptInput.dispatchEvent(new Event('input', {bubbles: true}));
const savesAfterEdit = visibleSaveButtonsAfter(deptInput);
const nearest = savesAfterEdit[0];
out.afterDeptEdit = {
  barHidden: bar.hidden,
  whereSaveShown: isShown(whereSave),
  whereSaveDisabled: whereSave.disabled,
  visibleSavesAfterDeptName: savesAfterEdit.map(b => b.textContent.trim()),
  nearestInDeptPanel: !!nearest && deptPanel.contains(nearest),
  nearestText: nearest?.textContent.trim() || null,
  nearestDisabled: nearest?.disabled ?? null,
};

// 3. Pressing the nearest Save under Department name opens Save department settings and saves Department name.
nearest.click();
const confirm = confirmations.at(-1);
await confirm.onConfirm('Update department display name');
out.afterSavePress = {
  dialogTitle: confirm.title,
  confirmLabel: confirm.label,
  commands: commands.map(c => ({kind: c.kind, department_name: c.payload.department_name, targetId: c.targetId, expectedRevision: c.expectedRevision})),
};
""")
    assert out['initial'] == {
        'barInDeptPanel': True,
        'deptPanelBeforeWherePanel': True,
        'barHidden': True,
        'whereSaveShown': False,
        'whereSaveDisabled': True,
        'visibleSavesAfterDeptName': [],
    }
    assert out['afterDeptEdit'] == {
        'barHidden': False,
        'whereSaveShown': False,
        'whereSaveDisabled': True,
        'visibleSavesAfterDeptName': ['Save settings'],
        'nearestInDeptPanel': True,
        'nearestText': 'Save settings',
        'nearestDisabled': False,
    }
    assert out['afterSavePress']['dialogTitle'] == 'Save department settings'
    assert out['afterSavePress']['confirmLabel'] == 'Save settings'
    assert out['afterSavePress']['commands'] == [{
        'kind': 'department.settings',
        'department_name': 'Renamed Clinical Unit',
        'targetId': 'dept-1',
        'expectedRevision': 4,
    }]


def test_where_is_everyone_keeps_its_own_scoped_save_validation_and_revert(client_modules):
    out = _run_department_page(client_modules, r"""
const deptInput = inputFor('Department name');
const deptPanel = deptInput.closest('section');
const bar = target.querySelector('.save-bar');
const findWhere = () => target.querySelectorAll('h3').find(h => h.textContent === 'Where is everyone').closest('section');
const wherePanel = findWhere();
const shareInput = inputFor('Share of a column’s duties that names an area (%)');
const mostInput = inputFor('Areas named at most');
const whereSave = wherePanel.querySelectorAll('button').find(b => b.textContent.trim() === 'Save');

// 1. Invalid out-of-range edit exposes Save, but reportValidity stops before opening a dialog.
shareInput.value = '0';
shareInput.dispatchEvent(new Event('input', {bubbles: true}));
whereSave.click();
out.afterInvalid = {
  barHidden: bar.hidden,
  whereSaveShown: isShown(whereSave),
  whereSaveDisabled: whereSave.disabled,
  confirmations: confirmations.length,
  commands: commands.length,
};

// 2. Reverting to saved values hides and disables Where is everyone's Save again.
shareInput.value = '25';
shareInput.dispatchEvent(new Event('input', {bubbles: true}));
out.afterRevert = {
  dirty: wherePanel.dataset.dirty,
  whereSaveShown: isShown(whereSave),
  whereSaveDisabled: whereSave.disabled,
};

// 3. Editing both cards keeps each card's Save inside its own card; Department name's nearest Save stays Save settings.
deptInput.value = 'Another Unit Name';
deptInput.dispatchEvent(new Event('input', {bubbles: true}));
shareInput.value = '50';
shareInput.dispatchEvent(new Event('input', {bubbles: true}));
mostInput.value = '1';
mostInput.dispatchEvent(new Event('input', {bubbles: true}));
const deptSaves = visibleSaveButtonsAfter(deptInput);
const whereSaves = visibleSaveButtonsAfter(mostInput);
out.bothDirty = {
  nearestAfterDept: deptSaves[0]?.textContent.trim() || null,
  nearestAfterDeptInDeptPanel: !!deptSaves[0] && deptPanel.contains(deptSaves[0]),
  nearestAfterWhere: whereSaves[0]?.textContent.trim() || null,
  nearestAfterWhereInWherePanel: !!whereSaves[0] && wherePanel.contains(whereSaves[0]),
};

// 4. Pressing Where is everyone's Save opens Save Where is everyone, saves department.display on drawn base,
//    and replaces the panel cleanly without dropping unsaved Department name edits.
whereSave.click();
const confirm = confirmations.at(-1);
await confirm.onConfirm('One main area a month');
const refreshedWhere = findWhere();
const refreshedSave = refreshedWhere.querySelectorAll('button').find(b => b.textContent.trim() === 'Save');
out.afterWhereSave = {
  dialogTitle: confirm.title,
  confirmLabel: confirm.label,
  commands: commands.map(c => ({kind: c.kind, whereabouts: c.payload.whereabouts, targetId: c.targetId, expectedRevision: c.expectedRevision})),
  notices,
  deptNameStillUnsaved: deptInput.value,
  barStillVisible: !bar.hidden,
  refreshedWhereSaveShown: isShown(refreshedSave),
  refreshedWhereSaveDisabled: refreshedSave.disabled,
};
""")
    assert out['afterInvalid'] == {
        'barHidden': True,
        'whereSaveShown': True,
        'whereSaveDisabled': False,
        'confirmations': 0,
        'commands': 0,
    }
    assert out['afterRevert'] == {
        'dirty': 'false',
        'whereSaveShown': False,
        'whereSaveDisabled': True,
    }
    assert out['bothDirty'] == {
        'nearestAfterDept': 'Save settings',
        'nearestAfterDeptInDeptPanel': True,
        'nearestAfterWhere': 'Save',
        'nearestAfterWhereInWherePanel': True,
    }
    assert out['afterWhereSave'] == {
        'dialogTitle': 'Save Where is everyone',
        'confirmLabel': 'Save',
        'commands': [{
            'kind': 'department.display',
            'whereabouts': {'area_share': 50, 'max_areas': 1},
            'targetId': 'dept-1',
            'expectedRevision': 7,
        }],
        'notices': ['Where is everyone settings saved.'],
        'deptNameStillUnsaved': 'Another Unit Name',
        'barStillVisible': True,
        'refreshedWhereSaveShown': False,
        'refreshedWhereSaveDisabled': True,
    }


def test_offline_copy_can_be_disabled_from_general_settings(client_modules):
    out = _run_department_page(client_modules, r"""
const hours = inputFor('Offline duties copy');
out.initial = Number(hours.value);
hours.value = '0';
hours.dispatchEvent(new Event('input', {bubbles: true}));
visibleSaveButtonsAfter(hours)[0].click();
await confirmations.at(-1).onConfirm('Disable offline copies');
out.saved = commands.at(-1).payload.offline_duties_ttl_hours;
""")
    assert out == {'initial': 24, 'saved': 0}


def test_organisation_fields_explain_why_they_are_locked_without_the_grant(client_modules):
    out = _run_department_page(client_modules, r"""
const reason = 'Ask an Installation admin to change organisation-wide settings.';
const described = node => (node.getAttribute('aria-describedby') || '').split(' ').filter(Boolean)
  .map(id => target.querySelector('#' + id)?.textContent);
// A checkbox sits inside its label (dom.check), so it has no `for` target.
const control = text => {
  const label = target.querySelectorAll('label').find(l => l.textContent.trim().startsWith(text));
  return label.getAttribute('for') ? inputFor(text) : label.querySelector('input');
};
const organisation = ['Organisation name', 'Scheduling timezone', 'First day of week', 'Allow searches across departments'];
out.locked = Object.fromEntries(organisation.map(label => [label, control(label).disabled]));
out.explained = Object.fromEntries(organisation.map(label => [label, described(control(label)).includes(reason)]));
out.departmentNameLocked = inputFor('Department name').disabled;
// The switch label is a reversed flex row: the reason belongs under its text, not beside the switch.
const sharing = control('Allow searches across departments').closest('label');
out.sharingLayout = {children: sharing.children.map(n => n.tagName), textSecond: sharing.children[1]?.classList.contains('check-text'),
  reasonInText: sharing.querySelector('.check-text').querySelectorAll('small.hint').some(n => n.textContent === reason)};
out.shownReasons = target.querySelectorAll('small.hint').filter(n => n.textContent === reason).length;
""", can_edit_organisation=False)
    organisation = ('Organisation name', 'Scheduling timezone', 'First day of week', 'Allow searches across departments')
    assert out == {'locked': dict.fromkeys(organisation, True), 'explained': dict.fromkeys(organisation, True),
                   'departmentNameLocked': False, 'shownReasons': 2,
                   'sharingLayout': {'children': ['INPUT', 'SPAN'], 'textSecond': True, 'reasonInText': True}}
