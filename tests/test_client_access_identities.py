"""Compiled client tests for active-first sign-in identity ordering and non-redundant sign-in details."""
import json
import subprocess
from pathlib import Path

from .test_client_toast_save import FAKE_DOM

ACCESS_SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src' / 'access_page.ts'

NODE_DOM = FAKE_DOM + """
Object.defineProperty(N.prototype, 'placeholder', {
  get() { return this.attrs.placeholder || ''; },
  set(v) { this.attrs.placeholder = String(v); },
});
Object.defineProperty(N.prototype, 'childElementCount', {
  get() { return this.kids.filter(k => k instanceof N && k.tagName !== '#TEXT').length; },
});
N.prototype.focus = N.prototype.focus || function() {};
N.prototype.getBoundingClientRect = N.prototype.getBoundingClientRect || function() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; };
N.prototype.scrollIntoView = N.prototype.scrollIntoView || function() {};
document.createDocumentFragment = () => new N('fragment');
globalThis.CSS = { escape: s => String(s) };
globalThis.requestAnimationFrame = fn => { fn(0); return 1; };
globalThis.cancelAnimationFrame = () => {};
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
for (const k of ['HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLFormElement', 'HTMLFieldSetElement'])
  globalThis[k] ??= class { checkValidity() { return true; } };
"""


def _run_node(script):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_order_sign_in_identities_puts_active_first_without_mutating_input(client_modules):
    script = NODE_DOM + f"""
const accountsMod = await import({json.dumps((client_modules / 'accounts.js').as_uri())});
const identities = [
  {{ id: 'id-dis-a', display_name: 'Aaron Disabled', disabled: true }},
  {{ id: 'id-none', display_name: 'Bella NoInvite', disabled: false }},
  {{ id: 'id-exp', display_name: 'Clara Expired', disabled: false }},
  {{ id: 'id-inv', display_name: 'Devon Invited', disabled: false }},
  {{ id: 'id-act-z', display_name: 'Zara Active', disabled: false }},
  {{ id: 'id-act-a', display_name: 'Alex Active', disabled: false }},
  {{ id: 'id-dis-inv', display_name: 'Eli DisabledInvite', disabled: true }},
  {{ id: 'id-dup-2', display_name: 'Onboard Staff', disabled: false }},
  {{ id: 'id-dup-1', display_name: 'Onboard Staff', disabled: false }},
];
const accounts = {{
  'id-none': {{ username: 'bella', email: 'bella@example.test', accepted_at: null, invite_open: false, invite_expires_at: null }},
  'id-exp': {{ username: 'clara', email: 'clara@example.test', accepted_at: null, invite_open: false, invite_expires_at: '2026-01-01T00:00:00Z' }},
  'id-inv': {{ username: 'devon', email: 'devon@example.test', accepted_at: null, invite_open: true, invite_expires_at: '2026-12-30T00:00:00Z' }},
  'id-act-z': {{ username: 'zara', email: 'zara@example.test', accepted_at: '2026-01-01T00:00:00Z' }},
  'id-dis-inv': {{ username: 'eli', email: 'eli@example.test', accepted_at: null, invite_open: true, invite_expires_at: '2026-12-30T00:00:00Z' }},
  'id-dup-2': {{ username: 'onboard.staff2', email: 'onboard.staff2@example.test', accepted_at: '2026-01-01T00:00:00Z' }},
  'id-dup-1': {{ username: 'onboard.staff1', email: 'onboard.staff1@example.test', accepted_at: '2026-01-01T00:00:00Z' }},
}};
const snapshotBefore = identities.map(i => i.id);
const adminOrdered = accountsMod.orderSignInIdentities(identities, accounts).map(i => i.id);
const operatorOrdered = accountsMod.orderSignInIdentities([
  {{ id: 'd1', display_name: 'Alpha Disabled', disabled: true }},
  {{ id: 'e2', display_name: 'Zed Enabled', disabled: false }},
  {{ id: 'e1', display_name: 'Amy Enabled', disabled: false }},
], {{}}).map(i => i.id);
console.log(JSON.stringify({{
  snapshotAfter: identities.map(i => i.id),
  snapshotBefore,
  adminOrdered,
  operatorOrdered,
}}));
"""
    got = _run_node(script)
    assert got['snapshotAfter'] == got['snapshotBefore']
    assert got['adminOrdered'] == [
        'id-act-a',
        'id-dup-1',
        'id-dup-2',
        'id-act-z',
        'id-inv',
        'id-exp',
        'id-none',
        'id-dis-a',
        'id-dis-inv',
    ]
    assert got['operatorOrdered'] == ['e1', 'e2', 'd1']


def test_sign_in_display_and_cell_omit_repeated_adjacent_identities(client_modules):
    script = NODE_DOM + f"""
const accountsMod = await import({json.dumps((client_modules / 'accounts.js').as_uri())});
const cases = [
  ['long', {{ display_name: 'Staff' }}, {{ username: 's'.repeat(60), email: 's'.repeat(60) + '@example.test' }}],
  ['distinct', {{ display_name: 'Dr Alex Morgan', issuer: 'local-development' }}, {{ username: 'alex.morgan', email: 'alex.morgan@example.test' }}],
  ['same_user_email', {{ display_name: 'Dr Alex Morgan', issuer: 'local-development' }}, {{ username: 'alex@example.test', email: 'alex@example.test' }}],
  ['same_user_email_case', {{ display_name: 'Dr Alex Morgan', issuer: 'local-development' }}, {{ username: 'Alex@Example.test', email: 'alex@example.test' }}],
  ['missing_email', {{ display_name: 'Dr Alex Morgan', issuer: 'local-development' }}, {{ username: 'alex.morgan', email: '' }}],
  ['null_email', {{ display_name: 'Dr Alex Morgan', issuer: 'local-development' }}, {{ username: 'alex.morgan', email: null }}],
  ['missing_username', {{ display_name: 'Dr Alex Morgan', issuer: 'local-development' }}, {{ username: '', email: 'alex@example.test' }}],
  ['name_equals_username', {{ display_name: 'alex.morgan', issuer: 'local-development' }}, {{ username: 'alex.morgan', email: 'alex.morgan@example.test' }}],
  ['name_equals_username_case', {{ display_name: 'Alex.Morgan', issuer: 'local-development' }}, {{ username: 'alex.morgan', email: 'alex.morgan@example.test' }}],
  ['name_equals_email', {{ display_name: 'alex@example.test', issuer: 'local-development' }}, {{ username: 'alex.morgan', email: 'alex@example.test' }}],
  ['name_equals_both', {{ display_name: 'alex@example.test', issuer: 'local-development' }}, {{ username: 'alex@example.test', email: 'alex@example.test' }}],
  ['name_equals_only_username', {{ display_name: 'alex.morgan', issuer: 'local-development' }}, {{ username: 'alex.morgan', email: '' }}],
  ['institutional', {{ display_name: 'Dr Alex Morgan', issuer: 'https://idp.example.test' }}, undefined],
  ['institutional_missing', {{ display_name: 'Dr Alex Morgan', issuer: '' }}, undefined],
  ['institutional_same_as_name', {{ display_name: 'https://idp.example.test', issuer: 'https://idp.example.test' }}, undefined],
];
const out = {{}};
for (const [name, identity, account] of cases) {{
  const cell = accountsMod.signInCell(identity, account);
  out[name] = {{
    display: accountsMod.signInDisplay(identity, account),
    cellText: cell.textContent,
    cellClass: (cell.children[0] || cell).className,
    clipped: cell.matches('.dt-clip.truncate') && !cell.hasAttribute('title'),
    hasInlineStyle: 'style' in cell.attrs || cell.children.some(c => c && c.attrs && 'style' in c.attrs),
    searchText: accountsMod.signInDetailsText(identity, account),
    personText: accountsMod.signInPersonText(identity, account),
  }};
}}
console.log(JSON.stringify(out));
"""
    got = _run_node(script)

    assert got['long']['cellText'] == 's' * 60 + ' · ' + 's' * 60 + '@example.test'
    assert got['distinct']['cellText'] == 'alex.morgan · alex.morgan@example.test'
    assert got['distinct']['searchText'] == 'alex.morgan alex.morgan@example.test'
    assert got['distinct']['personText'] == 'Dr Alex Morgan alex.morgan'

    assert got['same_user_email']['cellText'] == 'alex@example.test'
    assert got['same_user_email']['searchText'] == 'alex@example.test'

    assert got['same_user_email_case']['cellText'] == 'Alex@Example.test'
    assert got['same_user_email_case']['searchText'] == 'Alex@Example.test'

    assert got['missing_email']['cellText'] == 'alex.morgan'
    assert got['null_email']['cellText'] == 'alex.morgan'
    assert got['missing_username']['cellText'] == 'alex@example.test'

    assert got['name_equals_username']['cellText'] == 'alex.morgan@example.test'
    assert got['name_equals_username']['personText'] == 'alex.morgan'
    assert got['name_equals_username']['searchText'] == 'alex.morgan alex.morgan@example.test'

    assert got['name_equals_username_case']['cellText'] == 'alex.morgan@example.test'
    assert got['name_equals_username_case']['personText'] == 'Alex.Morgan'

    assert got['name_equals_email']['cellText'] == 'alex.morgan'
    assert got['name_equals_email']['personText'] == 'alex@example.test alex.morgan'

    assert got['name_equals_both']['cellText'] == 'Sign-in name'
    assert got['name_equals_both']['cellClass'] == 'muted'
    assert got['name_equals_both']['personText'] == 'alex@example.test'
    assert got['name_equals_both']['searchText'] == 'alex@example.test'

    assert got['name_equals_only_username']['cellText'] == 'Sign-in name'
    assert got['name_equals_only_username']['personText'] == 'alex.morgan'

    assert got['institutional']['cellText'] == 'https://idp.example.test'
    assert got['institutional']['cellClass'] == 'mono muted'
    assert got['institutional_missing']['cellText'] == '—'
    assert got['institutional_same_as_name']['cellText'] == '—'

    for name, item in got.items():
        assert item['clipped'], f'{name} must bound the entire value and use the shared overflow tooltip'
        assert not item['hasInlineStyle'], f'{name} must not set inline styles (CSP)'


def test_access_data_table_defaults_to_active_first_and_concise_cells(client_modules):
    script = NODE_DOM + f"""
const domMod = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const accountsMod = await import({json.dumps((client_modules / 'accounts.js').as_uri())});
const tableMod = await import({json.dumps((client_modules / 'table_view.js').as_uri())});

const identities = [
  {{ id: 'id-disabled', display_name: 'Aaron Disabled', disabled: true, issuer: 'local-development' }},
  {{ id: 'id-invited', display_name: 'Beth Invited', disabled: false, issuer: 'local-development' }},
  {{ id: 'id-active', display_name: 'cara@example.test', disabled: false, issuer: 'local-development' }},
  {{ id: 'id-active-2', display_name: 'Dr Dan Active', disabled: false, issuer: 'local-development' }},
];
const accounts = {{
  'id-disabled': {{ username: 'aaron@example.test', email: 'aaron@example.test', accepted_at: '2026-01-01T00:00:00Z' }},
  'id-invited': {{ username: 'beth.invited', email: 'beth.invited@example.test', accepted_at: null, invite_open: true }},
  'id-active': {{ username: 'cara@example.test', email: 'cara@example.test', accepted_at: '2026-01-01T00:00:00Z' }},
  'id-active-2': {{ username: 'dan@example.test', email: 'dan@example.test', accepted_at: '2026-01-01T00:00:00Z' }},
}};
const state = i => {{
  const a = accounts[i.id];
  return i.disabled ? 'Disabled' : a && !a.accepted_at ? (a.invite_open ? 'Invited' : 'No active invitation') : 'Active';
}};
const ordered = accountsMod.orderSignInIdentities(identities, accounts);
const table = tableMod.dataTable({{
  id: 'access',
  noun: ['person', 'people'],
  rows: ordered,
  rowId: i => i.id,
  defaults: {{ sort: ['status', 'asc'] }},
  columns: [
    {{ key: 'name', label: 'Person', text: i => accountsMod.signInPersonText(i, accounts[i.id]), sort: i => String(i.display_name || ''), cell: i => domMod.el('strong', {{}}, i.display_name) }},
    {{ key: 'issuer', label: 'Signs in with', text: i => accountsMod.signInDetailsText(i, accounts[i.id]), facet: i => accounts[i.id] ? 'Sign-in name' : String(i.issuer || ''), cell: i => accountsMod.signInCell(i, accounts[i.id]) }},
    {{ key: 'status', label: 'Status', text: i => state(i), facet: i => state(i), ordered: ['Active', 'Invited', 'Invitation expired', 'No active invitation', 'Disabled'], sort: i => accountsMod.signInStatusRank(i, accounts[i.id]), cell: i => state(i) }},
  ],
}});
const rows = table.root.querySelectorAll('tbody tr').filter(r => r.dataset.row);
const rowSummary = rows.map(r => {{
  const cells = r.querySelectorAll('td');
  return {{
    id: r.dataset.row,
    person: cells[0].textContent,
    signsInWith: cells[1].textContent,
    status: cells[2].textContent,
  }};
}});
const statusHead = table.root.querySelectorAll('th').find(th => th.getAttribute('data-col') === 'status');
const sortTool = table.root.querySelectorAll('.dt-tool').find(b => b.textContent.includes('Sort'));
tableMod.openTableState('access', {{ sort: ['status', 'desc'] }});
const reversedTable = tableMod.dataTable({{
  id: 'access',
  noun: ['person', 'people'],
  rows: ordered,
  rowId: i => i.id,
  defaults: {{ sort: ['status', 'asc'] }},
  columns: [
    {{ key: 'name', label: 'Person', text: i => accountsMod.signInPersonText(i, accounts[i.id]), sort: i => String(i.display_name || ''), cell: i => domMod.el('strong', {{}}, i.display_name) }},
    {{ key: 'issuer', label: 'Signs in with', text: i => accountsMod.signInDetailsText(i, accounts[i.id]), facet: i => accounts[i.id] ? 'Sign-in name' : String(i.issuer || ''), cell: i => accountsMod.signInCell(i, accounts[i.id]) }},
    {{ key: 'status', label: 'Status', text: i => state(i), facet: i => state(i), ordered: ['Active', 'Invited', 'Invitation expired', 'No active invitation', 'Disabled'], sort: i => accountsMod.signInStatusRank(i, accounts[i.id]), cell: i => state(i) }},
  ],
}});
const reversedIds = reversedTable.root.querySelectorAll('tr').filter(r => r.dataset.row).map(r => r.dataset.row);
const reversedStatusHead = reversedTable.root.querySelectorAll('th').find(th => th.getAttribute('data-col') === 'status');
const reversedSortTool = reversedTable.root.querySelectorAll('.dt-tool').find(b => b.textContent.includes('Sort'));
console.log(JSON.stringify({{
  rowSummary,
  statusAriaSort: statusHead ? statusHead.getAttribute('aria-sort') : null,
  sortToolOn: sortTool ? sortTool.classList.contains('on') : null,
  reversedIds,
  reversedAriaSort: reversedStatusHead ? reversedStatusHead.getAttribute('aria-sort') : null,
  reversedSortToolOn: reversedSortTool ? reversedSortTool.classList.contains('on') : null,
}}));
"""
    got = _run_node(script)
    assert [r['id'] for r in got['rowSummary']] == ['id-active', 'id-active-2', 'id-invited', 'id-disabled']
    assert got['rowSummary'][0] == {'id': 'id-active', 'person': 'cara@example.test', 'signsInWith': 'Sign-in name', 'status': 'Active'}
    assert got['rowSummary'][1] == {'id': 'id-active-2', 'person': 'Dr Dan Active', 'signsInWith': 'dan@example.test', 'status': 'Active'}
    assert got['rowSummary'][2] == {'id': 'id-invited', 'person': 'Beth Invited', 'signsInWith': 'beth.invited · beth.invited@example.test', 'status': 'Invited'}
    assert got['rowSummary'][3] == {'id': 'id-disabled', 'person': 'Aaron Disabled', 'signsInWith': 'aaron@example.test', 'status': 'Disabled'}
    assert got['statusAriaSort'] == 'ascending'
    assert got['sortToolOn'] is False
    assert got['reversedIds'] == ['id-disabled', 'id-invited', 'id-active', 'id-active-2']
    assert got['reversedAriaSort'] == 'descending'
    assert got['reversedSortToolOn'] is True


def test_access_page_wires_active_first_ordering_and_concise_sign_in_cells():
    source = ACCESS_SRC.read_text(encoding='utf-8')
    start = source.index('const orderedIdentities=')
    block = source[start:source.index('  function history(){', start)]
    assert 'orderSignInIdentities(identities,accounts)' in block
    assert "defaults:{sort:['status','asc']}" in block
    assert 'text:i=>signInPersonText(i,accounts[i.id])' in block
    assert 'text:(i:Row)=>signInDetailsText(i,accounts[i.id])' in block
    assert 'cell:(i:Row)=>signInCell(i,accounts[i.id])' in block
    assert 'sort:i=>signInStatusRank(i,accounts[i.id])' in block
    assert '...(admin?[{key:\'issuer\'' in block
    assert '...(admin?[{key:\'last\'' in block
