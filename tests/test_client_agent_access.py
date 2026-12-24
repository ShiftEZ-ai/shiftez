"""Compiled-client unit tests for read-only agent access (issue 1818):
- Department settings Agents tab permission handling (operator vs admin) and Undo contract
- Session limits agent idle/max days fields, inheritance preservation, validation, and summary sentence
- Admin and personal Connected agents collections (columns, plain-text agent cell, armed Revoke, setting-off notice,
  read-error unavailableNote, footer counts, hidden empty section when off)
- Standalone OAuth consent screen (title focus, details, loopback warning, equal-weight Deny/Allow, refusals)
- Signed-out sessionStorage authorize continuation (valid one-time replay, oversize/invalid refusal, clear on Deny/error)
"""
import json
import subprocess

from tests.test_client_department_general_save import DEPT_DOM, _run_department_page

AGENT_DOM = DEPT_DOM + r"""
// What a test waits for, never a fixed time: a busy machine answers late.
const until = async (never, there) => {
  for (const end = performance.now() + 20000; !there();) {
    if (performance.now() > end) throw new Error(never);
    await new Promise(r => setTimeout(r, 1));
  }
};
if (typeof globalThis.Element === 'undefined') globalThis.Element = Node;
if (!Object.getOwnPropertyDescriptor(Node.prototype, 'placeholder')) {
  Object.defineProperty(Node.prototype, 'placeholder', {
    get() { return this.attrs?.placeholder || ''; },
    set(v) { if (this.attrs) this.attrs.placeholder = String(v); },
  });
}
if (typeof globalThis.ResizeObserver === 'function' && !globalThis.ResizeObserver.prototype.unobserve) {
  globalThis.ResizeObserver.prototype.unobserve = () => {};
}
"""


def _run_node(script: str) -> dict:
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
    return json.loads(done.stdout.strip().splitlines()[-1]) if done.stdout.strip() else {}


def _memory_storage_js() -> str:
    return r"""
function makeStorage() {
  const map = new Map();
  return {
    getItem: k => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(String(k), String(v)); },
    removeItem: k => { map.delete(String(k)); },
    clear: () => { map.clear(); },
    get length() { return map.size; },
    _map: map,
  };
}
"""


def test_department_settings_agents_tab_permissions_and_save(client_modules):
    # 1. Non-operator admin with agent_access_enabled=false: switch disabled with capability reason.
    out_admin_off = _run_department_page(client_modules, r"""
may = p => p !== 'access.system_roles';
me.department.agent_access_enabled = false;
target.replaceChildren();
await departmentSettingsPage(target, 1);
const agentsTab = target.querySelectorAll('button').find(b => b.getAttribute('role') === 'tab' && b.textContent.trim() === 'Agents');
if (!agentsTab) throw new Error('missing Agents tab');
agentsTab.click();
const toggle = target.querySelectorAll('input').find(i => i.getAttribute('name') === 'Agent access');
const wrap = toggle?.closest('label');
const descId = toggle?.getAttribute('aria-describedby') || '';
const hint = descId ? wrap?.querySelector('#' + descId)?.textContent || '' : '';
out.disabled = !!toggle?.disabled;
out.checked = !!toggle?.checked;
out.hint = hint;
""")
    assert out_admin_off['disabled'] is True
    assert out_admin_off['checked'] is False
    assert 'Only Developers turn on agent access.' in out_admin_off['hint']

    # 2. Non-operator admin with agent_access_enabled=true: switch enabled so admin can turn it OFF.
    out_admin_on = _run_department_page(client_modules, r"""
may = p => p !== 'access.system_roles';
me.department.agent_access_enabled = true;
target.replaceChildren();
await departmentSettingsPage(target, 1);
target.querySelectorAll('button').find(b => b.getAttribute('role') === 'tab' && b.textContent.trim() === 'Agents').click();
const toggle = target.querySelectorAll('input').find(i => i.getAttribute('name') === 'Agent access');
out.disabled = !!toggle.disabled;
out.checked = !!toggle.checked;
toggle.checked = false;
toggle.dispatchEvent(new Event('change', {bubbles: true}));
const saveBtn = target.querySelectorAll('button').find(b => b.textContent.trim() === 'Save settings');
saveBtn.click();
await confirmations.at(-1).onConfirm('Turn off agent access');
out.sent = commands.at(-1);
""")
    assert out_admin_on['disabled'] is False
    assert out_admin_on['checked'] is True
    assert out_admin_on['sent']['kind'] == 'department.settings'
    assert out_admin_on['sent']['payload']['agent_access_enabled'] is False

    # 3. Operator (access.system_roles) can turn agent_access_enabled ON.
    out_op = _run_department_page(client_modules, r"""
may = () => true;
me.department.agent_access_enabled = false;
target.replaceChildren();
await departmentSettingsPage(target, 1);
target.querySelectorAll('button').find(b => b.getAttribute('role') === 'tab' && b.textContent.trim() === 'Agents').click();
const toggle = target.querySelectorAll('input').find(i => i.getAttribute('name') === 'Agent access');
out.disabled = !!toggle.disabled;
toggle.checked = true;
toggle.dispatchEvent(new Event('change', {bubbles: true}));
const saveBtn = target.querySelectorAll('button').find(b => b.textContent.trim() === 'Save settings');
saveBtn.click();
await confirmations.at(-1).onConfirm('Enable agent access');
out.sent = commands.at(-1);
""")
    assert out_op['disabled'] is False
    assert out_op['sent']['kind'] == 'department.settings'
    assert out_op['sent']['payload']['agent_access_enabled'] is True


def test_session_settings_agent_limits_summary_inheritance_and_validation(client_modules):
    accounts_url = json.dumps((client_modules / 'accounts.js').as_uri())
    api_url = json.dumps((client_modules / 'api.js').as_uri())
    script = AGENT_DOM + f"""
globalThis.fetch = async (url, opts) => {{
  const body = JSON.parse(opts.body);
  sentCommands.push(body);
  return new Response(JSON.stringify({{
    department: {{id: 'dept-1', revision: 8}},
    sessions: {{
      idle_minutes: 60, max_hours: 24, idle_unlimited: false, max_unlimited: false,
      agent_idle_days: body.payload.agent_idle_days ?? 14,
      agent_max_days: body.payload.agent_max_days ?? 90,
      agent_limits: {{min: 1, max: 3650}},
      inherited: {{idle_minutes: true, max_hours: true, agent_idle_days: body.payload.agent_idle_days === null, agent_max_days: body.payload.agent_max_days === null}},
      defaults: {{idle_minutes: 60, max_hours: 24, agent_idle_days: 14, agent_max_days: 90}},
      limits: {{idle_minutes: {{min: 5, max: 1440}}, max_hours: {{min: 1, max: 720}}}},
    }},
    previous: {{idle_minutes: null, max_hours: null, idle_unlimited: false, max_unlimited: false, agent_idle_days: null, agent_max_days: null}},
  }}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
}};
const sentCommands = [];
const {{sessionsPanel}} = await import({accounts_url});
await import({api_url});

const dept = {{id: 'dept-1', revision: 7}};
const sessions = {{
  idle_minutes: 60, max_hours: 24, idle_unlimited: false, max_unlimited: false,
  agent_idle_days: 14, agent_max_days: 90,
  agent_limits: {{min: 1, max: 3650}},
  inherited: {{idle_minutes: true, max_hours: true, agent_idle_days: true, agent_max_days: true}},
  defaults: {{idle_minutes: 60, max_hours: 24, agent_idle_days: 14, agent_max_days: 90}},
  limits: {{idle_minutes: {{min: 5, max: 1440}}, max_hours: {{min: 1, max: 720}}}},
}};
let savedCount = 0;
const panel = sessionsPanel(dept, sessions, async () => {{ savedCount++; }});
document.body.append(panel);
const summary = panel.textContent;

// Open dialog and verify fields + invalid order refusal + valid override + inheritance preservation.
panel.querySelectorAll('button').find(b => b.textContent.includes('Edit session settings')).click();
const dlg = document.body.querySelector('dialog');
const inputs = dlg.querySelectorAll('input');
const agentIdle = inputs.find(i => i.closest('.field')?.querySelector('label')?.textContent === 'Agent connection ends after unused (days)');
const agentMax = inputs.find(i => i.closest('.field')?.querySelector('label')?.textContent === 'Longest agent connection (days)');
if (!agentIdle || !agentMax) throw new Error('missing agent session inputs');

// 1. Unchanged inherited values send null to preserve deployment inheritance.
const form = dlg.querySelector('form');
form.dispatchEvent(new Event('submit', {{bubbles: true, cancelable: true}}));
await until('the first save never ended', () => savedCount === 1);
const inheritedPayload = sentCommands.at(-1)?.payload;

// 2. Re-open and test invalid ordering (agent_idle_days > agent_max_days) is rejected client-side.
panel.querySelectorAll('button').find(b => b.textContent.includes('Edit session settings')).click();
const dlg2 = document.body.querySelectorAll('dialog').at(-1);
const idle2 = dlg2.querySelectorAll('input').find(i => i.closest('.field')?.querySelector('label')?.textContent === 'Agent connection ends after unused (days)');
const max2 = dlg2.querySelectorAll('input').find(i => i.closest('.field')?.querySelector('label')?.textContent === 'Longest agent connection (days)');
idle2.value = '100';
max2.value = '30';
const beforeInvalid = sentCommands.length;
dlg2.querySelector('form').dispatchEvent(new Event('submit', {{bubbles: true, cancelable: true}}));
await until('the refusal was never said', () => dlg2.textContent.includes('cannot be longer than') && !dlg2.querySelector('button[type=submit]').disabled);
const invalidSent = sentCommands.length - beforeInvalid;
const invalidError = dlg2.textContent;

// 3. Valid custom values are sent as numbers.
idle2.value = '21';
max2.value = '95';
dlg2.querySelector('form').dispatchEvent(new Event('submit', {{bubbles: true, cancelable: true}}));
await until('the second save never ended', () => savedCount === 2);
const customPayload = sentCommands.at(-1)?.payload;

console.log(JSON.stringify({{
  summary,
  savedCount,
  inheritedPayload,
  invalidSent,
  invalidError,
  customPayload,
}}));
process.exit(0);
"""
    out = _run_node(script)
    assert 'Agents connect again after 14 days unused, and after 90 days at the latest.' in out['summary']
    assert out['inheritedPayload']['agent_idle_days'] is None
    assert out['inheritedPayload']['agent_max_days'] is None
    assert out['invalidSent'] == 0
    assert 'cannot be longer than the longest agent connection' in out['invalidError']
    assert out['customPayload']['agent_idle_days'] == 21
    assert out['customPayload']['agent_max_days'] == 95
    assert out['savedCount'] == 2


def test_signed_out_authorize_continuation_bounds_replay_once_and_clearing(client_modules):
    mod_url = json.dumps((client_modules / 'agent_access.js').as_uri())
    script = _memory_storage_js() + f"""
const mod = await import({mod_url});
const storage = makeStorage();

const validQuery = new URLSearchParams({{
  response_type: 'code',
  client_id: 'https://agent.example.test/client',
  redirect_uri: 'http://127.0.0.1:32180/callback',
  resource: 'https://app.example.test/mcp',
  code_challenge: 'a'.repeat(43),
  code_challenge_method: 'S256',
  state: 'synthetic-state',
}}).toString();

// 1. Capture from URL strips agent_authorize, stores in sessionStorage, keeps short fixed return hash.
const cap = mod.capturePreauthFromLocation('https://app.example.test/?agent_authorize=' + encodeURIComponent(validQuery) + '#agent-consent', storage);
const storedAfterCap = storage.getItem(mod.AUTHORIZE_STORAGE_KEY);

// 2. takeAuthorizeRequest replays ONCE then clears.
const firstTake = mod.takeAuthorizeRequest(storage);
const secondTake = mod.takeAuthorizeRequest(storage);
const storedAfterTake = storage.getItem(mod.AUTHORIZE_STORAGE_KEY);

// 3. Oversize (>8192 bytes) and field-limit violations are refused and clear any stashed entry.
mod.stashAuthorizeRequest(validQuery, storage);
const oversizeCap = mod.capturePreauthFromLocation(
  'https://app.example.test/?agent_authorize=' + encodeURIComponent(validQuery + '&state=' + 'x'.repeat(9000)) + '#agent-consent',
  storage,
);
const storedAfterOversize = storage.getItem(mod.AUTHORIZE_STORAGE_KEY);

const fieldLimitBad = mod.validateAuthorizeQuery(new URLSearchParams({{
  client_id: 'https://agent.example.test/client',
  state: 'x'.repeat(1025),
}}).toString());
const challengeLimitBad = mod.validateAuthorizeQuery(new URLSearchParams({{
  client_id: 'https://agent.example.test/client',
  code_challenge: 'a'.repeat(44),
}}).toString());
const unknownKeyBad = mod.validateAuthorizeQuery('client_id=https%3A%2F%2Fa.example%2Fc&extra=1');
const nullByteBad = mod.validateAuthorizeQuery('client_id=https%3A%2F%2Fa.example%2Fc&state=bad%00val');
const missingClientBad = mod.validateAuthorizeQuery('state=only-state');

// 4. Corrupted sessionStorage returns null and clears itself.
storage.setItem(mod.AUTHORIZE_STORAGE_KEY, 'not=valid&extra=bad');
const corruptTake = mod.takeAuthorizeRequest(storage);
const storedAfterCorrupt = storage.getItem(mod.AUTHORIZE_STORAGE_KEY);

console.log(JSON.stringify({{
  cap,
  storedAfterCap: Boolean(storedAfterCap),
  firstTakeMatches: firstTake === validQuery,
  secondTake,
  storedAfterTake,
  oversizeCap,
  storedAfterOversize,
  fieldLimitBad,
  challengeLimitBad,
  unknownKeyBad,
  nullByteBad,
  missingClientBad,
  corruptTake,
  storedAfterCorrupt,
  parsedResume: mod.parseConsentHash('#agent-consent'),
  parsedId: mod.parseConsentHash('#agent-consent/11111111-1111-4111-8111-111111111111'),
  parsedErr: mod.parseConsentHash('#agent-consent?error=off'),
  parsedUnknownErr: mod.parseConsentHash('#agent-consent?error=weird'),
  parsedMalformed: mod.parseConsentHash('#agent-consent/a/b'),
}}));
"""
    out = _run_node(script)
    assert out['cap'] == {'captured': True, 'invalid': False, 'nextUrl': '/#agent-consent'}
    assert out['storedAfterCap'] is True
    assert out['firstTakeMatches'] is True
    assert out['secondTake'] is None
    assert out['storedAfterTake'] is None
    assert out['oversizeCap'] == {'captured': True, 'invalid': True, 'nextUrl': '/#agent-consent?error=invalid'}
    assert out['storedAfterOversize'] is None
    assert out['fieldLimitBad'] is None
    assert out['challengeLimitBad'] is None
    assert out['unknownKeyBad'] is None
    assert out['nullByteBad'] is None
    assert out['missingClientBad'] is None
    assert out['corruptTake'] is None
    assert out['storedAfterCorrupt'] is None
    assert out['parsedResume'] == {'kind': 'resume'}
    assert out['parsedId'] == {'kind': 'consent', 'consentId': '11111111-1111-4111-8111-111111111111'}
    assert out['parsedErr'] == {'kind': 'error', 'code': 'off'}
    assert out['parsedUnknownErr'] == {'kind': 'error', 'code': 'invalid'}
    assert out['parsedMalformed'] == {'kind': 'error', 'code': 'invalid'}


def test_consent_screen_details_loopback_equal_buttons_and_refusals(client_modules):
    mod_url = json.dumps((client_modules / 'agent_access.js').as_uri())
    api_url = json.dumps((client_modules / 'api.js').as_uri())
    script = AGENT_DOM + _memory_storage_js() + f"""
globalThis.fetch = async () => new Response(JSON.stringify({{deployment: 'test'}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
const mod = await import({mod_url});
const {{ApiError}} = await import({api_url});
const storage = makeStorage();
const root = document.body;

const validQuery = new URLSearchParams({{
  response_type: 'code',
  client_id: 'https://agent.example.test/client',
  redirect_uri: 'http://127.0.0.1:32180/callback',
  resource: 'https://app.example.test/mcp',
  code_challenge: 'a'.repeat(43),
  code_challenge_method: 'S256',
}}).toString();
mod.stashAuthorizeRequest(validQuery, storage);

let navigated = [];
let decisions = [];
let backed = 0;

// 1. Loopback consent screen: title focused, plain-text agent, warning, equal-weight Deny/Allow (Deny first, neither primary).
await mod.agentConsentPage(root, {{kind: 'consent', consentId: 'cid-1'}}, {{
  deployment: 'test',
  storage,
  onBack: () => {{ backed++; }},
  navigateTo: url => {{ navigated.push(url); }},
  readConsent: async () => ({{
    client_name: 'Synthetic Helper',
    client_host: 'agent.example.test',
    redirect_host: '127.0.0.1',
    redirect_loopback: true,
    scopes: ['employee.read'],
    department_name: 'Clinical Unit',
    display_name: 'Staff 01(test)',
  }}),
  decideConsent: async (id, allow) => {{
    decisions.push({{id, allow}});
    return {{redirect_to: allow ? 'http://127.0.0.1:32180/callback?code=ok' : 'http://127.0.0.1:32180/callback?error=access_denied'}};
  }},
}});

const h1 = root.querySelector('h1');
const links = root.querySelectorAll('a');
const buttons = root.querySelector('.agent-consent-actions').querySelectorAll('button');
const denyBtn = buttons[0], allowBtn = buttons[1];
const loopbackState = {{
  title: h1?.textContent,
  titleFocused: document.activeElement === h1,
  linkCount: links.length,
  bodyText: root.textContent,
  buttonLabels: buttons.map(b => b.textContent),
  buttonTypes: buttons.map(b => b.getAttribute('type')),
  buttonClasses: buttons.map(b => b.className),
  sameClass: denyBtn?.className === allowBtn?.className,
  hasPrimary: buttons.some(b => b.classList.contains('primary')),
}};

// Pressing Enter while title is focused does not submit.
h1.dispatchEvent(Object.assign(new Event('keydown', {{bubbles: true, cancelable: true}}), {{key: 'Enter'}}));
const decisionsAfterEnter = decisions.length;

// Clicking Deny clears sessionStorage and navigates to server redirect_to.
denyBtn.click();
await new Promise(r => setTimeout(r, 10));
const afterDeny = {{
  decisions: [...decisions],
  navigated: [...navigated],
  storageAfterDeny: storage.getItem(mod.AUTHORIZE_STORAGE_KEY),
}};

// 2. Non-loopback omits loopback warning; Allow posts allow:true.
decisions = [];
navigated = [];
await mod.agentConsentPage(root, {{kind: 'consent', consentId: 'cid-2'}}, {{
  deployment: 'test',
  storage,
  onBack: () => {{ backed++; }},
  navigateTo: url => {{ navigated.push(url); }},
  readConsent: async () => ({{
    client_name: 'Cloud Reader',
    client_host: 'reader.example.test',
    redirect_host: 'reader.example.test',
    redirect_loopback: false,
    scopes: ['employee.read'],
    department_name: 'Clinical Unit',
    display_name: 'Staff 01(test)',
  }}),
  decideConsent: async (id, allow) => {{
    decisions.push({{id, allow}});
    return {{redirect_to: 'https://reader.example.test/cb?code=xyz'}};
  }},
}});
const nonLoopbackText = root.textContent;
root.querySelector('.agent-consent-actions').querySelectorAll('button')[1].click();
await new Promise(r => setTimeout(r, 10));
const afterAllow = {{decisions: [...decisions], navigated: [...navigated]}};

// 3. Refusals: off, expired, invalid, account (mapped from ApiError and direct error route).
const refusals = {{}};
for (const [label, err] of [
  ['off', new ApiError('AGENT_ACCESS_OFF', 'Agent access is off', 403)],
  ['expired', new ApiError('AGENT_CONSENT_EXPIRED', 'Expired', 404)],
  ['invalid', new ApiError('SCHEMA_INVALID', 'Invalid', 422)],
  ['account', new ApiError('AGENT_ACCOUNT_REQUIRED', 'Cannot connect', 403)],
]) {{
  mod.stashAuthorizeRequest(validQuery, storage);
  await mod.agentConsentPage(root, {{kind: 'consent', consentId: 'cid-' + label}}, {{
    deployment: 'test',
    storage,
    onBack: () => {{ backed++; }},
    readConsent: async () => {{ throw err; }},
  }});
  const alertEl = root.querySelectorAll('div').find(d => d.getAttribute('role') === 'alert');
  const btns = root.querySelectorAll('button');
  refusals[label] = {{
    title: root.querySelector('h1')?.textContent,
    alertText: alertEl?.textContent,
    buttons: btns.map(b => b.textContent),
    storageCleared: storage.getItem(mod.AUTHORIZE_STORAGE_KEY) === null,
  }};
}}
root.querySelector('button').click();

console.log(JSON.stringify({{
  loopbackState,
  decisionsAfterEnter,
  afterDeny,
  nonLoopbackHasWarning: nonLoopbackText.includes('Allow only if you started it here.'),
  nonLoopbackHasThisDevice: nonLoopbackText.includes('(this device)'),
  afterAllow,
  refusals,
  backed,
}}));
process.exit(0);
"""
    out = _run_node(script)
    lb = out['loopbackState']
    assert lb['title'] == 'Allow Synthetic Helper to read your data?'
    assert lb['titleFocused'] is True
    assert lb['linkCount'] == 0
    assert 'from agent.example.test' in lb['bodyText']
    assert '127.0.0.1 (this device)' in lb['bodyText']
    assert 'This agent receives access on this device. Allow only if you started it here.' in lb['bodyText']
    assert 'Read only: your schedule and duties, colleagues as you see them, your requests, announcements, notifications and leave balances' in lb['bodyText']
    assert 'Clinical Unit' in lb['bodyText'] and 'Staff 01(test)' in lb['bodyText']
    assert lb['buttonLabels'] == ['Deny', 'Allow']
    assert lb['buttonTypes'] == ['button', 'button']
    assert lb['sameClass'] is True and lb['hasPrimary'] is False
    assert out['decisionsAfterEnter'] == 0
    assert out['afterDeny']['decisions'] == [{'id': 'cid-1', 'allow': False}]
    assert out['afterDeny']['navigated'] == ['http://127.0.0.1:32180/callback?error=access_denied']
    assert out['afterDeny']['storageAfterDeny'] is None
    assert out['nonLoopbackHasWarning'] is False
    assert out['nonLoopbackHasThisDevice'] is False
    assert out['afterAllow']['decisions'] == [{'id': 'cid-2', 'allow': True}]
    assert out['afterAllow']['navigated'] == ['https://reader.example.test/cb?code=xyz']
    assert out['refusals']['off'] == {
        'title': 'Agent access is off',
        'alertText': 'Agent access is off in this department.',
        'buttons': ['Back to the app'],
        'storageCleared': True,
    }
    assert out['refusals']['expired'] == {
        'title': 'This request has expired',
        'alertText': 'Start the connection again from the agent.',
        'buttons': ['Back to the app'],
        'storageCleared': True,
    }
    assert out['refusals']['invalid'] == {
        'title': 'This connection request is not valid',
        'alertText': 'Nothing was shared.',
        'buttons': ['Back to the app'],
        'storageCleared': True,
    }
    assert out['refusals']['account'] == {
        'title': 'This account cannot connect agents',
        'alertText': 'Nothing was shared.',
        'buttons': ['Back to the app'],
        'storageCleared': True,
    }
    assert out['backed'] == 1


def test_connected_agents_admin_and_person_states_revocation_and_errors(client_modules):
    mod_url = json.dumps((client_modules / 'agent_access.js').as_uri())
    api_url = json.dumps((client_modules / 'api.js').as_uri())
    script = AGENT_DOM + f"""
globalThis.CSS = {{escape: s => String(s)}};
globalThis.matchMedia = () => ({{matches: false, addEventListener() {{}}, removeEventListener() {{}}}});
const sentCommands = [];
globalThis.fetch = async (url, opts) => {{
  if (String(url).startsWith('/api/table-views')) {{
    return new Response(JSON.stringify({{views: [], defaults: {{}}}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  }}
  if (String(url) === '/api/commands') {{
    const body = JSON.parse(opts.body);
    sentCommands.push(body);
    return new Response(JSON.stringify({{id: body.target_id, revoked: true}}), {{
      status: 200, headers: {{'Content-Type': 'application/json'}},
    }});
  }}
  return new Response(JSON.stringify({{}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
}};
const mod = await import({mod_url});
const {{ApiError}} = await import({api_url});

let currentGrants = [
  {{
    id: 'g-1', revision: 3, person_id: 'p-1', display_name: 'Staff 01(test)',
    client_name: 'Desk Helper', client_host: 'helper.example.test',
    scopes: ['employee.read'], connected_at: '2026-12-10T08:00:00Z',
    last_used_at: '2026-12-15T10:00:00Z', can_revoke: true,
  }},
  {{
    id: 'g-2', revision: 1, person_id: 'p-2', display_name: 'Staff 02(test)',
    client_name: 'Schedule Bot', client_host: 'bot.example.test',
    scopes: ['employee.read'], connected_at: '2026-12-14T09:00:00Z',
    last_used_at: null, can_revoke: true,
  }},
];

// 1. Admin Connected agents: setting off with existing grants keeps list + Revoke + Department settings link.
const target = document.createElement('div');
document.body.append(target);
await mod.connectedAgentsPage(target, {{
  zone: 'UTC',
  read: async () => ({{enabled: false, grants: currentGrants}}),
}});
const adminHeaders = target.querySelectorAll('th').map(th => th.textContent.trim()).filter(Boolean);
const agentCells = target.querySelectorAll('.agent-cell');
const agentCellLinks = agentCells.reduce((acc, c) => acc + c.querySelectorAll('a').length, 0);
const deptLink = target.querySelectorAll('a').find(a => a.getAttribute('href') === '#configuration/department');
const adminText = target.textContent;
const countText = target.querySelector('.dt-count')?.textContent || '';

// Red same-button confirm: 1st click arms, Escape disarms, re-arm + 2nd click revokes with NO Undo.
const revokeBtn = target.querySelectorAll('button').find(b => b.getAttribute('aria-label') === 'Revoke Desk Helper for Staff 01(test)');
revokeBtn.click();
const armedLabel = revokeBtn.textContent.trim();
const armedAria = revokeBtn.getAttribute('aria-label') || '';
const armedClass = revokeBtn.classList.contains('armed');
revokeBtn.dispatchEvent(Object.assign(new Event('keydown', {{bubbles: true, cancelable: true}}), {{key: 'Escape'}}));
const disarmedLabel = revokeBtn.textContent.trim();
const cmdsAfterEscape = sentCommands.length;

currentGrants = [currentGrants[1]];
revokeBtn.click();
revokeBtn.click();
await until('the revoke was never said', () => document.body.querySelector('#toast-tray')?.textContent);
const revokeCmd = sentCommands.at(-1);
const toastTray = document.body.querySelector('#toast-tray');
const toastText = toastTray?.textContent || '';
const toastHasUndo = Boolean(toastTray?.querySelectorAll('button').some(b => b.textContent.includes('Undo')));

// 2. Admin read failure shows unavailableNote with Retry, never silent empty state.
const errTarget = document.createElement('div');
document.body.append(errTarget);
await mod.connectedAgentsPage(errTarget, {{
  zone: 'UTC',
  read: async () => {{ throw new ApiError('SERVER_ERROR', 'Service unavailable', 503); }},
}});
const adminReadErr = {{
  hasUnavailable: Boolean(errTarget.querySelector('.read-unavailable')),
  hasRetry: errTarget.querySelectorAll('button').some(b => b.textContent.includes('Retry')),
  hasEmptyCopy: errTarget.textContent.includes('No connected agents.'),
}};

// 3. Personal section states: off+empty -> hidden (null); on+empty -> "No connected agents." without toolbar;
//    off+grants -> notice + Revoke; read error -> unavailableNote.
const hiddenWhenOffEmpty = mod.personConnectedAgentsSection({{
  personId: 'p-1',
  outcome: {{status: 'empty', data: {{enabled: false, grants: []}}}},
  zone: 'UTC', retry: () => {{}}, onRevoked: () => {{}},
}});
const emptyWhenOn = mod.personConnectedAgentsSection({{
  personId: 'p-1',
  outcome: {{status: 'empty', data: {{enabled: true, grants: []}}}},
  zone: 'UTC', retry: () => {{}}, onRevoked: () => {{}},
}});
const offWithGrant = mod.personConnectedAgentsSection({{
  personId: 'p-1',
  outcome: {{status: 'loaded', data: {{enabled: false, grants: [currentGrants[0]]}}}},
  zone: 'UTC', retry: () => {{}}, onRevoked: () => {{}},
}});
const personReadErr = mod.personConnectedAgentsSection({{
  personId: 'p-1',
  outcome: {{status: 'unavailable', error: new ApiError('FORBIDDEN', 'Forbidden', 403)}},
  zone: 'UTC', retry: () => {{}}, onRevoked: () => {{}},
}});

console.log(JSON.stringify({{
  adminHeaders,
  agentCellLinks,
  hasDeptLink: Boolean(deptLink),
  hasOffNotice: adminText.includes('Agent access is off in this department.'),
  hasNotUsedYet: adminText.includes('Not used yet'),
  countText,
  armedLabel,
  armedAria,
  armedClass,
  disarmedLabel,
  cmdsAfterEscape,
  revokeCmd,
  toastText,
  toastHasUndo,
  adminReadErr,
  hiddenWhenOffEmpty: hiddenWhenOffEmpty === null,
  emptyWhenOnText: emptyWhenOn?.textContent || '',
  emptyWhenOnHasToolbar: Boolean(emptyWhenOn?.querySelector('.dt-toolbar')),
  offWithGrantHeaders: offWithGrant?.querySelectorAll('th').map(th => th.textContent.trim()).filter(Boolean) || [],
  offWithGrantHasNotice: offWithGrant?.textContent.includes('Agent access is off in this department.') || false,
  offWithGrantHasRevoke: offWithGrant?.querySelectorAll('button').some(b => b.textContent.includes('Revoke')) || false,
  offWithGrantHasGroupBtn: offWithGrant?.querySelector('.dt-toolbar')?.querySelectorAll('button').some(b => b.textContent.trim() === 'Group') || false,
  adminHasGroupBtn: Boolean(target.querySelector('.dt-toolbar')?.querySelectorAll('button').some(b => b.textContent.trim() === 'Group')),
  personReadErrHasUnavailable: Boolean(personReadErr?.querySelector('.read-unavailable')),
  personReadErrHasEmpty: personReadErr?.textContent.includes('No connected agents.') || false,
}}));
process.exit(0);
"""
    out = _run_node(script)
    assert out['adminHeaders'] == ['Person', 'Agent', 'Access', 'Connected', 'Last used', 'Actions']
    assert out['agentCellLinks'] == 0
    assert out['hasDeptLink'] is True
    assert out['hasOffNotice'] is True
    assert out['hasNotUsedYet'] is True
    assert out['countText'] == '2 connected agents · 2 people'
    assert out['armedLabel'] == 'Revoke access?'
    assert 'Desk Helper' in out['armedAria'] and 'Staff 01(test)' in out['armedAria']
    assert out['armedClass'] is True
    assert out['disarmedLabel'] == 'Revoke'
    assert out['cmdsAfterEscape'] == 0
    assert out['revokeCmd']['kind'] == 'agent_grant.revoke'
    assert out['revokeCmd']['target_id'] == 'g-1'
    assert out['revokeCmd']['expected_revision'] == 3
    assert out['revokeCmd']['payload']['reason']
    assert 'Desk Helper no longer has access.' in out['toastText']
    assert out['toastHasUndo'] is False
    assert out['adminReadErr'] == {'hasUnavailable': True, 'hasRetry': True, 'hasEmptyCopy': False}
    assert out['hiddenWhenOffEmpty'] is True
    assert 'No connected agents.' in out['emptyWhenOnText']
    assert out['emptyWhenOnHasToolbar'] is False
    assert out['offWithGrantHeaders'] == ['Agent', 'Access', 'Connected', 'Last used', 'Actions']
    assert out['offWithGrantHasNotice'] is True
    assert out['offWithGrantHasRevoke'] is True
    assert out['offWithGrantHasGroupBtn'] is False
    assert out['adminHasGroupBtn'] is True
    assert out['personReadErrHasUnavailable'] is True
    assert out['personReadErrHasEmpty'] is False
