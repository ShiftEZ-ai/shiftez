"""Compiled-client regression tests for Wave 3 locale & bidi isolation in unlocked surfaces:
- Runtime locale formatting (no hardcoded 'en-GB' / 'en') in money.ts, billing.ts, inbox_alerts.ts,
  notifications.ts, ai_provider.ts, branding_settings.ts, autoschedule_settings.ts, sheet.ts, home.ts, drafts.ts.
- Bidi <bdi> isolation (with zero raw FSI/PDI marks leaking into textContent or document.title) in
  agent_access.ts, drafts.ts (toasts, confirmAction titles, mergePanel subtitle), and home.ts (greeting + department).
"""
import json
import os
import re
import subprocess
from pathlib import Path

from tests.test_client_agent_access import AGENT_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
BIDI_MARKS_RE = re.compile(r'[\u2066-\u2069]')

UNLOCKED_LOCALE_FILES = (
    'ai_provider.ts',
    'autoschedule_settings.ts',
    'billing.ts',
    'branding_settings.ts',
    'drafts.ts',
    'inbox_alerts.ts',
    'money.ts',
    'notifications.ts',
    'sheet.ts',
)


def _run_node(script: str, locale: str = 'en_GB.UTF-8') -> dict:
    env = {**os.environ, 'LC_ALL': locale}
    done = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=30,
        env=env,
    )
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_unlocked_surfaces_do_not_hardcode_english_locales():
    """Guard against re-introducing hardcoded 'en' / 'en-GB' into the Wave 3 locale surfaces."""
    leaks = []
    pattern = re.compile(r"(?:toLocaleString|Intl\.(?:Number|DateTime|List)Format)\(\s*'(?:en|en-GB)'")
    for name in UNLOCKED_LOCALE_FILES:
        text = (SRC / name).read_text(encoding='utf-8')
        for m in pattern.finditer(text):
            line = text.count('\n', 0, m.start()) + 1
            leaks.append(f'{name}:{line}: {m.group(0)}')
    assert not leaks, 'Hardcoded English locale found:\n' + '\n'.join(leaks)


def test_money_billing_and_inbox_unread_follow_runtime_locale(client_modules):
    money_url = json.dumps((client_modules / 'money.js').as_uri())
    billing_url = json.dumps((client_modules / 'billing.js').as_uri())
    inbox_url = json.dumps((client_modules / 'inbox_alerts.js').as_uri())
    script = AGENT_DOM + f"""
const {{money}} = await import({money_url});
const {{priceWords, billingPage}} = await import({billing_url});
const {{unreadCount}} = await import({inbox_url});
const plan = {{id: 'p1', revision: 1, name: 'Standard', description: '', currency: 'SAR', interval: 'month',
  price_minor: 125000, person_price_minor: 1550, trial_days: 14, available: true,
  limits: {{people: 2500, departments: 1200}}}};
globalThis.fetch = async url => {{
  const s = String(url);
  if (s.endsWith('/api/billing')) return new Response(JSON.stringify({{
    status: 'active', today: '2026-12-29', trial_available: false, auto_schedule_runs: 1200,
    subscription: {{id: 's1', revision: 1, plan_id: 'p1', terms: plan, period_starts_on: '2026-12-01', period_ends_on: '2027-01-01'}},
    usage: {{people: {{used: 1250, limit: 2500}}, departments: {{used: 1000, limit: 1200}}}},
    plans: [plan],
  }}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  return new Response(JSON.stringify({{currency: 'SAR', balance_minor: 0, today: '2026-12-29',
    organisation_name: 'Synthetic Org', invoices: [], payments: []}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
}};
const host = document.createElement('div');
document.body.append(host);
await billingPage(host, () => true);
const uses = host.querySelectorAll('.plan-use').map(n => n.textContent);
console.log(JSON.stringify({{
  money: money(125000, 'SAR'),
  price: priceWords(plan),
  unread: unreadCount(1250),
  uses,
}}));
process.exit(0);
"""
    gb = _run_node(script, locale='en_GB.UTF-8')
    de = _run_node(script, locale='de_DE.UTF-8')

    assert '1,250.00' in gb['money'] and 'SAR' in gb['money']
    assert '1.250,00' in de['money'] and 'SAR' in de['money']
    assert '1,250.00' in gb['price'] and '15.50' in gb['price']
    assert '1.250,00' in de['price'] and '15,50' in de['price']
    assert gb['unread'] == {'text': '99+', 'label': '1,250 unread'}
    assert de['unread'] == {'text': '99+', 'label': '1.250 unread'}
    assert any('1,250 of 2,500' in u for u in gb['uses'])
    assert any('1.250 of 2.500' in u for u in de['uses'])
    assert any('1,200' in u for u in gb['uses'])
    assert any('1.200' in u for u in de['uses'])


def test_agent_consent_and_collection_isolate_bidi_values_without_leaking_marks(client_modules):
    mod_url = json.dumps((client_modules / 'agent_access.js').as_uri())
    script = AGENT_DOM + f"""
globalThis.fetch = async url => {{
  const s = String(url);
  if (s.includes('/api/admin/agents')) return new Response(JSON.stringify({{
    enabled: true,
    grants: [{{
      id: 'g1', client_name: 'مساعد (1)', client_host: 'agent.example.test',
      person_name: 'د. سنبلة', person_id: 'p1', created_at: '2026-12-01T10:00:00Z',
      last_used_at: '2026-12-20T12:00:00Z', expires_at: '2027-01-01T00:00:00Z',
      scopes: ['employee.read'],
    }}],
  }}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  return new Response(JSON.stringify({{deployment: 'test'}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
}};
const mod = await import({mod_url});
const storage = {{
  m: new Map(),
  getItem(k) {{ return this.m.has(k) ? this.m.get(k) : null; }},
  setItem(k, v) {{ this.m.set(String(k), String(v)); }},
  removeItem(k) {{ this.m.delete(String(k)); }},
}};
const consentRoot = document.createElement('div');
document.body.append(consentRoot);
await mod.agentConsentPage(consentRoot, {{kind: 'consent', consentId: 'cid-bidi'}}, {{
  deployment: 'test',
  storage,
  readConsent: async () => ({{
    client_name: 'مساعد (1)',
    client_host: 'agent.example.test',
    redirect_host: '127.0.0.1',
    redirect_loopback: true,
    scopes: ['employee.read'],
    department_name: 'عيادة ب · 3',
    display_name: 'د. سنبلة',
  }}),
}});
const h1 = consentRoot.querySelector('h1');
const h1Bdi = h1.querySelectorAll('bdi').map(n => n.textContent);
const ddBdi = consentRoot.querySelectorAll('dd').map(dd => ({{
  text: dd.textContent,
  bdi: dd.querySelectorAll('bdi').map(n => ({{cls: n.className, text: n.textContent}})),
}}));

const listRoot = mod.renderAgentGrantsCollection({{
  mode: 'admin',
  id: 'agent-bidi-test',
  zone: 'UTC',
  revokeReason: 'Test revoke',
  onRevoked: () => {{}},
  grants: [{{
    id: 'g1', revision: 1, client_name: 'مساعد (1)', client_host: 'agent.example.test',
    display_name: 'د. سنبلة', person_id: 'p1', connected_at: '2026-12-01T10:00:00Z',
    last_used_at: '2026-12-20T12:00:00Z', scopes: ['employee.read'], can_revoke: true,
  }}],
}});
document.body.append(listRoot);
const cell = listRoot.querySelector('.agent-cell');
const cellBdi = cell ? cell.querySelectorAll('bdi').map(n => ({{cls: n.className, text: n.textContent}})) : [];

console.log(JSON.stringify({{
  docTitle: document.title,
  h1Text: h1.textContent,
  h1Bdi,
  ddBdi,
  consentText: consentRoot.textContent,
  cellBdi,
  listText: listRoot.textContent,
}}));
process.exit(0);
"""
    out = _run_node(script)
    assert out['h1Text'] == 'Allow مساعد (1) to read your data?'
    assert out['h1Bdi'] == ['مساعد (1)']
    assert not BIDI_MARKS_RE.search(out['docTitle'])
    assert not BIDI_MARKS_RE.search(out['consentText'])
    assert not BIDI_MARKS_RE.search(out['listText'])

    # Consent facts isolate agent name, host, redirect host, split department name, and user display name.
    all_dd_bdi = [item['text'] for dd in out['ddBdi'] for item in dd['bdi']]
    assert 'مساعد (1)' in all_dd_bdi
    assert 'agent.example.test' in all_dd_bdi
    assert '127.0.0.1' in all_dd_bdi
    assert 'عيادة ب' in all_dd_bdi and '3' in all_dd_bdi
    assert 'د. سنبلة' in all_dd_bdi
    assert any(item['cls'] == 'agent-name' and item['text'] == 'مساعد (1)' for dd in out['ddBdi'] for item in dd['bdi'])

    # Admin connected-agents table cell wraps client name and host in <bdi>.
    assert out['cellBdi'] == [
        {'cls': 'agent-name', 'text': 'مساعد (1)'},
        {'cls': '', 'text': 'agent.example.test'},
    ]


def test_drafts_dialogs_panel_and_toasts_isolate_bidi_and_follow_locale(client_modules):
    drafts_url = json.dumps((client_modules / 'drafts.js').as_uri())
    script = AGENT_DOM + f"""
// Ensure dialog showModal/close exist in the lightweight test DOM.
if (!Node.prototype.showModal) Node.prototype.showModal = function() {{ this.open = true; this.setAttribute('open', ''); }};
if (!Node.prototype.close) Node.prototype.close = function() {{ this.open = false; }};
globalThis.fetch = async (url, init) => {{
  const s = String(url);
  if (s.includes('/api/commands')) {{
    const body = JSON.parse(String(init?.body || '{{}}'));
    if (body.kind === 'workspace.create') {{
      return new Response(JSON.stringify({{workspace: {{id: 'w-new', revision: 1, name: 'مسودة · draft 1'}}}}),
        {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
    }}
    return new Response(JSON.stringify({{job: {{id: 'j1', status: 'queued'}}}}),
      {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  }}
  return new Response(JSON.stringify({{}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
}};
const drafts = await import({drafts_url});

// 1. newPrivateDraft toast uses <bdi> without leaking FSI/PDI into textContent.
await drafts.newPrivateDraft({{id: 'w0', revision: 1, name: 'مسودة', starts_on: '2026-12-01', ends_on: '2026-12-31'}}, []);
const toast = document.body.querySelector('.toast');
const createToast = {{
  text: toast?.textContent || '',
  bdi: toast ? toast.querySelectorAll('bdi').map(n => n.textContent) : [],
}};

// 2. shareDraft dialog title isolates the draft name in <bdi> and formats audience list via runtime locale.
drafts.shareDraft({{id: 'w1', revision: 2, name: 'مسودة أ (1)'}}, () => {{}});
const dialogs1 = document.body.querySelectorAll('dialog');
const shareDlg = dialogs1[dialogs1.length - 1];
const shareH2 = shareDlg.querySelector('h2');
const shareIntro = shareDlg.querySelector('.span-2')?.textContent || '';
const shareState = {{
  h2Text: shareH2.textContent,
  h2Bdi: shareH2.querySelectorAll('bdi').map(n => n.textContent),
  intro: shareIntro,
}};

// 3. designateDraft dialog title isolates the draft name in <bdi> and handles omitted Row.name safely via labelOf.
drafts.designateDraft({{id: 'w2', revision: 3, name: 'مناوبة ب (2)'}}, () => {{}});
const dialogs2 = document.body.querySelectorAll('dialog');
const desigDlg = dialogs2[dialogs2.length - 1];
const desigH2 = desigDlg.querySelector('h2');
const desigState = {{
  h2Text: desigH2.textContent,
  h2Bdi: desigH2.querySelectorAll('bdi').map(n => n.textContent),
}};

// 4. mergePanel subtitle isolates both draft and rota names in <bdi>.
const shell = document.createElement('div');
shell.className = 'shell';
document.body.append(shell);
const oldQs = document.querySelector;
document.querySelector = sel => sel === '.shell' ? shell : oldQs.call(document, sel);
void drafts.mergePanel(
  {{id: 'w1', revision: 2, name: 'مسودة أ (1)'}},
  {{rota: {{id: 'r1', revision: 4, name: 'جدول ديسمبر'}}, time: s => s, day: s => s, ring: () => {{}}, done: () => {{}}, person: id => id}},
);
await new Promise(r => setTimeout(r, 10));
const sideSub = shell.querySelector('.side-head small');
const mergeSub = {{
  text: sideSub?.textContent || '',
  bdi: sideSub ? sideSub.querySelectorAll('bdi').map(n => n.textContent) : [],
}};

console.log(JSON.stringify({{createToast, shareState, desigState, mergeSub}}));
process.exit(0);
"""
    gb = _run_node(script, locale='en_GB.UTF-8')
    us = _run_node(script, locale='en_US.UTF-8')

    assert gb['createToast']['text'].startswith('مسودة · draft 1 created. Only you can see it.')
    assert gb['createToast']['bdi'] == ['مسودة · draft 1']
    assert not BIDI_MARKS_RE.search(gb['createToast']['text'])

    assert gb['shareState']['h2Text'] == 'Share مسودة أ (1)'
    assert gb['shareState']['h2Bdi'] == ['مسودة أ (1)']
    assert not BIDI_MARKS_RE.search(gb['shareState']['h2Text'])
    # CAPABILITIES['planning.read'] has >2 roles, so en-GB omits the Oxford comma while en-US includes it.
    assert gb['shareState']['intro'] != us['shareState']['intro']
    assert ', and ' in us['shareState']['intro'] and ', and ' not in gb['shareState']['intro']

    assert gb['desigState']['h2Text'] == 'Make مناوبة ب (2) the rota'
    assert gb['desigState']['h2Bdi'] == ['مناوبة ب (2)']
    assert not BIDI_MARKS_RE.search(gb['desigState']['h2Text'])

    assert gb['mergeSub']['text'] == 'مسودة أ (1) → جدول ديسمبر'
    assert gb['mergeSub']['bdi'] == ['مسودة أ (1)', 'جدول ديسمبر']
    assert not BIDI_MARKS_RE.search(gb['mergeSub']['text'])


def test_home_greeting_isolates_bidi_names_and_formats_date_in_runtime_locale(client_modules):
    home_url = json.dumps((client_modules / 'home.js').as_uri())
    script = AGENT_DOM + f"""
// Fix Date to a deterministic UTC instant so en-GB vs de-DE weekday/month names are unambiguous.
const FIXED = Date.parse('2026-12-29T09:00:00Z');
const RealDate = Date;
globalThis.Date = class extends RealDate {{
  constructor(...args) {{ super(...(args.length ? args : [FIXED])); }}
  static now() {{ return FIXED; }}
}};
globalThis.fetch = async () => new Response(JSON.stringify({{
  today: '2026-12-29', shifts: [], people: {{}}, locations: {{}}, services: {{}},
  findings: [], coverage: [], notifications: [], workspaces: [], requests: [],
}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});

const topbar = document.createElement('div');
topbar.className = 'topbar';
const pageTitle = document.createElement('div');
pageTitle.className = 'page-title';
pageTitle.append(document.createElement('h1'));
topbar.append(pageTitle);
document.body.append(topbar);

const oldQs = document.querySelector;
document.querySelector = sel => sel === '.topbar .page-title' ? pageTitle : oldQs.call(document, sel);

const {{homePage}} = await import({home_url});
const target = document.createElement('div');
document.body.append(target);
const homeCtx = {{
  me: {{
    identity_id: 'u1', display_name: 'سنبلة علي', roles: ['employee'], person_id: 'p1',
    staff_swap_access: false, can_edit_organisation_settings: false, features: [],
    organisation: {{id: 'o1', revision: 1, name: 'Org', timezone: 'UTC', week_start: 1}},
    department: {{id: 'd1', revision: 1, name: 'عيادة ب · 3'}},
    environment: 'test', deployment: 'test', production_qualified: false,
    version: '0.2.0', release: '0.2.0', catalogue_version: 2,
  }},
  permits: () => false,
  navigate: () => {{}},
  open: () => {{}},
}};
await homePage(homeCtx, target, {{allowed: () => false, phone: false}});
const h1 = pageTitle.querySelector('h1');
const sub = pageTitle.querySelector('.page-sub');
console.log(JSON.stringify({{
  h1Text: h1.textContent,
  h1Bdi: h1.querySelectorAll('bdi').map(n => n.textContent),
  subText: sub?.textContent || '',
  subBdi: sub ? sub.querySelectorAll('bdi').map(n => n.textContent) : [],
}}));
process.exit(0);
"""
    gb = _run_node(script, locale='en_GB.UTF-8')
    de = _run_node(script, locale='de_DE.UTF-8')

    assert gb['h1Text'] == 'Good morning, سنبلة'
    assert gb['h1Bdi'] == ['سنبلة']
    assert not BIDI_MARKS_RE.search(gb['h1Text'])
    assert 'Tuesday' in gb['subText'] and 'December' in gb['subText']
    assert 'Dienstag' in de['subText'] and 'Dezember' in de['subText']
    assert gb['subBdi'] == ['عيادة ب · 3', 'عيادة ب', '3']
    assert de['subBdi'] == ['عيادة ب · 3', 'عيادة ب', '3']
    assert not BIDI_MARKS_RE.search(gb['subText'])
