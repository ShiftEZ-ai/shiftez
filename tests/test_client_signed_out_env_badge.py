"""Signed-out cards share one environment badge helper (dom.ts signedOutCard / deploymentBadge).

Verified in Node from the compiled client (no browser):
- Test / non-production deployments render the exact same environment badge on sign-in, invite,
  password-reset, invalid/expired link, department-picker, and recovery-result cards.
- Production deployments render the matching production badge (keyed on deployment, not environment).
- Missing/empty deployment config or a failing /auth/config read omits the badge without blocking
  or breaking invite/reset flows, and slow /auth/config replies attach later without duplicating.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from .test_client_set_password import SET_PASSWORD_DOM

ROOT = Path(__file__).resolve().parents[1]
WEB_SRC = ROOT / 'apps/web/src'


def _cut(source: str, pattern: str) -> str:
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times in compiled app.js'
    return found[0]


def _run_node(client_modules: Path, script_body: str):
    script = (
        SET_PASSWORD_DOM
        + r"""
const inspectBadge = root => {
  const card = root.querySelector('.login-form');
  if (!card) return {hasCard: false};
  const badges = card.querySelectorAll('.env-badge');
  const first = badges[0] || null;
  const svg = first ? first.querySelector('svg') : null;
  const sr = first ? first.querySelector('.sr-only') : null;
  return {
    hasCard: true,
    heading: card.all().find(n => n.tagName === 'H1')?.textContent || '',
    count: badges.length,
    isFirstChild: first ? card.children[0] === first : false,
    badge: first ? {
      cls: first.className,
      role: first.getAttribute('role'),
      ariaLabel: first.getAttribute('aria-label'),
      tip: first.getAttribute('data-tip'),
      tabIndexAttr: first.getAttribute('tabindex'),
      icon: svg ? svg.getAttribute('data-icon') : null,
      iconHidden: svg ? svg.getAttribute('aria-hidden') : null,
      srText: sr ? sr.textContent : null,
    } : null,
  };
};
"""
        + script_body
        .replace('ACCOUNTS_URL', json.dumps((client_modules / 'accounts.js').as_uri()))
        .replace('API_URL', json.dumps((client_modules / 'api.js').as_uri()))
        .replace('DOM_URL', json.dumps((client_modules / 'dom.js').as_uri()))
        .replace('LOADING_URL', json.dumps((client_modules / 'loading.js').as_uri()))
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=30,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize(
    'deployment,environment,expected_badge',
    [
        (
            'dev',
            'production',
            {
                'cls': 'env-badge status-icon',
                'role': 'img',
                'ariaLabel': 'Test environment: test accounts only',
                'tip': 'Test environment: test accounts only',
                'tabIndexAttr': None,
                'icon': 'flask',
                'iconHidden': 'true',
                'srText': 'Test environment',
            },
        ),
        (
            'test',
            'test',
            {
                'cls': 'env-badge status-icon',
                'role': 'img',
                'ariaLabel': 'Test environment: test accounts only',
                'tip': 'Test environment: test accounts only',
                'tabIndexAttr': None,
                'icon': 'flask',
                'iconHidden': 'true',
                'srText': 'Test environment',
            },
        ),
        (
            'production',
            'test',
            {
                'cls': 'env-badge status-icon production',
                'role': 'img',
                'ariaLabel': 'Production: real rotas and people',
                'tip': 'Production: real rotas and people',
                'tabIndexAttr': None,
                'icon': 'shield',
                'iconHidden': 'true',
                'srText': 'Production',
            },
        ),
        ('', 'test', None),
    ],
)
def test_all_signed_out_cards_render_consistent_environment_badge(
    client_modules, deployment, environment, expected_badge
):
    app_source = (client_modules / 'sign_in.js').read_text(encoding='utf-8')
    show_login_js = _cut(app_source, r'\n(?:export )?(async function showLogin\(.*?\n\})\n')
    choose_dept_js = _cut(app_source, r'\n(async function chooseDepartment\(.*?\n\})\n')
    recovery_result_js = _cut(app_source, r'\n(function showProviderRecoveryResult\(.*?\n\})\n')
    wrong_origin_js = _cut(app_source, r'\n(function wrongOrigin\(.*?\n\})\n')

    got = _run_node(
        client_modules,
        f"""
const api = await import(API_URL);
const dom = await import(DOM_URL);
const loading = await import(LOADING_URL);
const {{accountLinkPage}} = await import(ACCOUNTS_URL);
const {{ApiError, get, identify, login, oidcDepartments, oidcChoose, oidcCancel, sessionKey}} = api;
const {{el, field, check, select, button, iconButton, note, avatar, announce, readFailed, signedOutCard, deploymentBadge}} = dom;
const {{busy, working}} = loading;

globalThis.HTMLAnchorElement = class extends Node {{}};
globalThis.location = {{
  href: 'https://rota.test/',
  origin: 'https://rota.test',
  host: 'rota.test',
  pathname: '/',
  search: '',
  hash: '',
  assign() {{}},
  replace() {{}},
}};

const root = document.createElement('div');
document.body.append(root);

let me = null;
const signupPolicy = async () => null;
let signinChoice = '';
const takeSigninError = () => '', takePasswordSet = () => false;
const SIGNED_OUT = {{ORGANISATION_PAUSED: 'paused'}};
const forgetSession = () => {{}};
const documentTitle = () => {{}};
const brand = () => ({{short_name: 'Test'}});
const rememberedAccount = () => null;
const forgetAccount = () => {{}};
const signingInAs = () => {{}};
const stopSigninRecovery = () => {{}};
const resuming = () => false;
const boot = async () => {{}};
const bootFailure = () => {{ throw new Error('unexpected bootFailure'); }};
const writeAddress = () => {{}};
const showResumeDialog = () => {{ throw new Error('unexpected showResumeDialog'); }};
const providerRecoveryLink = () => '/';
const providerRecoveryChannel = () => ({{close() {{}}}});
const resumeAs = async () => {{}};
const host = {{stopResuming() {{}}, deployment: () => null}};

let configCalls = 0;
globalThis.fetch = async (path) => {{
  const endpoint = String(path).split('?')[0];
  if (endpoint === '/auth/config') {{
    configCalls++;
    return json({{
      password_login: true,
      institutional_login: false,
      environment: {json.dumps(environment)},
      deployment: {json.dumps(deployment)},
    }});
  }}
  if (endpoint === '/api/account-links/invite-token') {{
    return json({{
      purpose: 'invite',
      display_name: 'Fictional Staff Member',
      username: 'staff.member.example',
      expires_at: '2026-12-20T12:00:00Z',
    }});
  }}
  if (endpoint === '/api/account-links/reset-token') {{
    return json({{
      purpose: 'reset',
      display_name: 'Fictional Staff Member',
      username: 'staff.member.example',
      expires_at: '2026-12-20T12:00:00Z',
    }});
  }}
  if (endpoint === '/api/account-links/expired-token') {{
    return new Response(
      JSON.stringify({{error: {{code: 'LINK_INVALID', message: 'This link has expired or was already used.'}}}}),
      {{status: 404, headers: {{'Content-Type': 'application/json'}}}},
    );
  }}
  if (endpoint === '/auth/oidc/departments') {{
    return json({{departments: [{{id: 'dept-1', name: 'Dept One'}}]}});
  }}
  throw new Error('Unexpected fetch: ' + path);
}};
"""
        + wrong_origin_js
        + '\n'
        + choose_dept_js
        + '\n'
        + recovery_result_js
        + '\n'
        + show_login_js
        + r"""
await showLogin();
await settle();
const signIn = inspectBadge(root);

await accountLinkPage(root, 'invite-token');
await settle();
const invite = inspectBadge(root);

await accountLinkPage(root, 'reset-token');
await settle();
const reset = inspectBadge(root);

await accountLinkPage(root, 'expired-token');
await settle();
const expired = inspectBadge(root);

const beforePassedDept = configCalls;
await chooseDepartment('cont-1', '/auth/start', undefined, """
        + json.dumps(deployment)
        + r""");
await settle();
const deptPassed = inspectBadge(root);
const passedDeptConfigCalls = configCalls - beforePassedDept;

await chooseDepartment('cont-1', '/auth/start');
await settle();
const deptFetched = inspectBadge(root);

showProviderRecoveryResult('Signed in.');
await settle();
const recovery = inspectBadge(root);

const footerNode = deploymentBadge("""
        + json.dumps(deployment)
        + r""", 'Release 0.1.2');
const footerTip = footerNode ? footerNode.getAttribute('data-tip') : null;

console.log(JSON.stringify({
  signIn,
  invite,
  reset,
  expired,
  deptPassed,
  passedDeptConfigCalls,
  deptFetched,
  recovery,
  footerTip,
}));
process.exit(0);
""",
    )

    expected_count = 0 if expected_badge is None else 1
    expected_headings = {
        'signIn': 'Sign in',
        'invite': 'Welcome, Fictional Staff Member',
        'reset': 'Choose a new password',
        'expired': 'This link cannot be used',
        'deptPassed': 'Choose a department',
        'deptFetched': 'Choose a department',
        'recovery': 'Sign in',
    }
    for name, heading in expected_headings.items():
        card = got[name]
        assert card['hasCard'] is True, name
        assert card['heading'] == heading, (name, card)
        assert card['count'] == expected_count, (name, card)
        assert card['isFirstChild'] is (expected_badge is not None), (name, card)
        assert card['badge'] == expected_badge, (name, card)

    assert got['passedDeptConfigCalls'] == 0
    if expected_badge is None:
        assert got['footerTip'] is None
    else:
        assert got['footerTip'] == expected_badge['tip'] + ' · Release 0.1.2'


def test_account_link_page_does_not_block_or_fail_when_auth_config_is_slow_or_unavailable(client_modules):
    got = _run_node(
        client_modules,
        r"""
const {accountLinkPage} = await import(ACCOUNTS_URL);
const root = document.createElement('div');
document.body.append(root);

// 1. Slow /auth/config resolves after /api/account-links: form renders immediately, badge arrives later once.
let releaseConfig;
globalThis.fetch = async (path) => {
  const endpoint = String(path).split('?')[0];
  if (endpoint === '/auth/config') {
    await new Promise(resolve => { releaseConfig = resolve; });
    return json({deployment: 'dev', environment: 'production'});
  }
  return json({
    purpose: 'invite',
    display_name: 'Fictional Staff Member',
    username: 'staff.member.example',
    expires_at: '2026-12-20T12:00:00Z',
  });
};

await accountLinkPage(root, 'slow-config-token');
const beforeConfig = {
  hasForm: Boolean(root.querySelector('form')),
  badge: inspectBadge(root),
};
releaseConfig();
await settle();
const afterConfig = inspectBadge(root);

// 2. Failing /auth/config (network error): invite page still loads cleanly with no badge.
globalThis.fetch = async (path) => {
  const endpoint = String(path).split('?')[0];
  if (endpoint === '/auth/config') throw new TypeError('Synthetic config outage');
  return json({
    purpose: 'reset',
    display_name: 'Fictional Staff Member',
    username: 'staff.member.example',
    expires_at: '2026-12-20T12:00:00Z',
  });
};

await accountLinkPage(root, 'offline-config-token');
await settle();
const onNetworkFailure = {
  hasForm: Boolean(root.querySelector('form')),
  badge: inspectBadge(root),
};

// 3. HTTP 503 from /auth/config on an expired link: expired message renders cleanly with no badge.
globalThis.fetch = async (path) => {
  const endpoint = String(path).split('?')[0];
  if (endpoint === '/auth/config') {
    return new Response('unavailable', {status: 503});
  }
  return new Response(
    JSON.stringify({error: {code: 'LINK_INVALID', message: 'This link has expired.'}}),
    {status: 404, headers: {'Content-Type': 'application/json'}},
  );
};

await accountLinkPage(root, 'error-config-token');
await settle();
const onHttpFailure = inspectBadge(root);

console.log(JSON.stringify({beforeConfig, afterConfig, onNetworkFailure, onHttpFailure}));
process.exit(0);
""",
    )

    assert got['beforeConfig']['hasForm'] is True
    assert got['beforeConfig']['badge']['count'] == 0
    assert got['afterConfig']['count'] == 1
    assert got['afterConfig']['isFirstChild'] is True
    assert got['afterConfig']['badge']['icon'] == 'flask'
    assert got['afterConfig']['badge']['ariaLabel'] == 'Test environment: test accounts only'

    assert got['onNetworkFailure']['hasForm'] is True
    assert got['onNetworkFailure']['badge']['heading'] == 'Choose a new password'
    assert got['onNetworkFailure']['badge']['count'] == 0

    assert got['onHttpFailure']['heading'] == 'This link cannot be used'
    assert got['onHttpFailure']['count'] == 0


def test_signed_out_cards_use_single_source_helper():
    login_card_builders = []
    for path in sorted(WEB_SRC.glob('*.ts')):
        if path.name in {'generated.ts', 'dom.ts'}:
            continue
        text = path.read_text(encoding='utf-8')
        if re.search(r"""class:\s*['"]login-form['"]""", text):
            login_card_builders.append(path.name)
    assert login_card_builders == [], (
        f'Build every signed-out card through dom.ts signedOutCard(), not inline .login-form: {login_card_builders}'
    )
    assert 'signedOutCard(' in (WEB_SRC / 'accounts.ts').read_text(encoding='utf-8')
    assert 'signedOutCard(' in (WEB_SRC / 'sign_in.ts').read_text(encoding='utf-8')
