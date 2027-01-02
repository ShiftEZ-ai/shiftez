"""Focused client coverage for the billing parity surface."""
import json
import subprocess

import pytest

from tests.test_client_agent_access import AGENT_DOM


def _run_node(script: str) -> dict:
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize('limits,edit_growth', [
    ({'people': 12, 'departments': 3, 'solver_jobs': 7, 'ai_jobs': 11, 'api_jobs': 101}, False),
    ({'people': None, 'solver_jobs': None, 'ai_jobs': None, 'api_jobs': None}, False),
    ({'departments': 4, 'api_jobs': 19, 'future_limit': 27}, False),
    ({'people': 12, 'departments': 3}, False),
    ({'people': 12, 'departments': 3, 'solver_jobs': 7, 'ai_jobs': None, 'api_jobs': 101}, True),
])
def test_plan_save_changes_only_edited_limits(client_modules, limits, edit_growth):
    plan = {'name': 'Synthetic', 'description': 'Original', 'currency': 'KWD', 'interval': 'year',
            'price_minor': 12345, 'person_price_minor': 123, 'trial_days': 7, 'available': True, 'limits': limits}
    script = AGENT_DOM + f"""
const {{plansPage}} = await import({json.dumps((client_modules / 'billing.js').as_uri())});
const plan = {{...{json.dumps(plan)}, id:'synthetic', revision:4}};
const editGrowth = {json.dumps(edit_growth)};
""" + r"""
const sent = Promise.withResolvers();
globalThis.fetch = async (url, init) => {
  if (url.endsWith('/api/commands')) {
    sent.resolve(JSON.parse(init.body));
    return json({previous:plan, record:{...plan, revision:5}});
  }
  return json(url.endsWith('/api/billing/plans') ? {plans:[plan]} : {settings:null});
};
await plansPage(document.body, () => true);
document.querySelectorAll('button').find(b => b.getAttribute('aria-label') === 'Edit Synthetic').click();
const form = document.querySelector('dialog').querySelector('form');
const input = name => form.querySelectorAll('input').find(i => i.getAttribute('name') === name);
input('Description').value = 'Revised';
if (editGrowth) {
  input('Most active people').value = '65';
  input('Most departments').value = '';
}
form.querySelector('textarea').value = '  Updated description  ';
form.dispatchEvent(new Event('submit', {cancelable:true}));
console.log(JSON.stringify(await sent.promise));
process.exit(0);
"""
    expected = {**limits, 'people': 65, 'departments': None} if edit_growth else limits
    assert _run_node(script) == {
        'kind': 'billing.plan.save', 'target_id': 'synthetic', 'expected_revision': 4,
        'payload': {**plan, 'description': 'Revised', 'limits': expected, 'reason': 'Updated description'},
    }


def test_billing_proration_and_lifecycle_recovery_controls(client_modules):
    module = json.dumps((client_modules / 'billing.js').as_uri())
    script = AGENT_DOM + f"""
const {{billingPage}} = await import({module});
const plan = {{id: 'new', revision: 1, name: 'Growth', description: '', currency: 'SAR', interval: 'month',
  price_minor: 10000, person_price_minor: 1000, trial_days: 0, available: true, limits: {{people: 100, departments: 20}}}};
const overview = {{status: 'active', today: '2026-12-16', auto_schedule_runs: 2, trial_available: false,
  proration_preview: {{plan_id: plan.id, amount_minor: 98765}},
  lifecycle_state: 'past_due', dunning: {{grace_ends_on: '2026-12-20', recovery_url: 'https://pay.example.test/recover'}},
  closure: {{can_close: true}},
  subscription: {{id: 'sub', revision: 2, plan_id: 'old', lifecycle_state: 'past_due', terms: plan,
    started_on: '2026-01-01', trial_ends_on: null, period_starts_on: '2026-12-01', period_ends_on: '2027-01-01', ends_on: null}},
  usage: {{people: {{used: 4, limit: 10}}, departments: {{used: 2, limit: 5}}}}, plans: [plan]}};
globalThis.fetch = async url => String(url).endsWith('/api/billing')
  ? new Response(JSON.stringify(overview), {{status: 200, headers: {{'Content-Type': 'application/json'}}}})
  : new Response(JSON.stringify({{currency: 'SAR', balance_minor: 5000, today: '2026-12-16', organisation_name: 'Synthetic',
      invoices: [{{id: 'i', number: 'SYN-1', issued_on: '2026-12-01', due_on: '2026-12-10', period_starts_on: '2026-12-01',
        period_ends_on: '2027-01-01', currency: 'SAR', lines: [], subtotal_minor: 5000, tax_name: 'VAT', taxes: [],
        tax_minor: 0, total_minor: 5000, seller: {{name: 'Seller'}}, buyer: {{name: 'Buyer'}}, paid_minor: 0, status: 'overdue'}}],
      payments: [], pay_online: 'test', checkout_open: false, portal_url: 'https://pay.example.test/portal'}}),
    {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
const host = document.createElement('div'); document.body.append(host);
await billingPage(host, () => true);
const buttons = host.querySelectorAll('button');
const usage = buttons.filter(b => b.textContent === 'Job usage').map(b => {{
  const panel = document.getElementById(b.getAttribute('aria-controls'));
  return {{expanded: b.getAttribute('aria-expanded'), hidden: panel.hidden, text: panel.textContent}};
}});
buttons.find(b => b.getAttribute('aria-label') === 'Choose Growth').click();
const link = name => host.querySelectorAll('a').find(a => a.textContent === name)?.getAttribute('href');
console.log(JSON.stringify({{dialog: document.querySelector('dialog').textContent, text: host.textContent, usage,
  portal: link('Billing portal'), recovery: link('Resolve payment'),
  close: buttons.some(b => b.textContent === 'Close organisation')}}));
"""
    result = _run_node(script)
    dialog = result['dialog']
    assert 'With 4 active people' in dialog and 'SAR 140.00 per full month before tax' in dialog
    assert 'unused days on your previous plan' in dialog and 'total may be a credit' in dialog
    assert '987.65' not in dialog and 'Proration preview' not in dialog
    assert 'Payment past due' in result['text']
    assert result['recovery'] == 'https://pay.example.test/recover'
    assert result['portal'] == 'https://pay.example.test/portal'
    assert result['close']
    assert result['usage'] == [{'expanded': 'false', 'hidden': True, 'text': ''}]


def test_plan_dialog_shows_only_plan_prices_and_applicable_terms(client_modules):
    module = json.dumps((client_modules / 'billing.js').as_uri())
    script = AGENT_DOM + f"const {{billingPage}} = await import({module});" + r"""
const plan = {id: 'new', revision: 1, name: 'Growth', currency: 'SAR', interval: 'month',
  price_minor: 10000, person_price_minor: 1000, trial_days: 14, available: true};
const current = {id: 'sub', revision: 2, plan_id: 'old', terms: {...plan, name: 'Larger', price_minor: 50000},
  started_on: '2026-12-01', period_starts_on: '2026-12-01', period_ends_on: '2027-01-01'};
const trial = {...current, period_starts_on: null, period_ends_on: null, trial_ends_on: '2026-12-22'};
async function openChoice(status, subscription, label = 'Choose Growth') {
  const overview = {today: '2026-12-16', status, subscription, plans: [plan], auto_schedule_runs: 2,
    trial_available: !subscription, usage: {people: {used: 4, limit: null}, departments: {used: 2, limit: null}}};
  globalThis.fetch = async url => json(url.endsWith('/api/billing') ? overview : {currency: null, invoices: []});
  const host = document.createElement('div');
  document.body.replaceChildren(host);
  await billingPage(host, () => true);
  host.querySelectorAll('button').find(b => b.getAttribute('aria-label') === label).click();
  const dialog = document.querySelector('dialog');
  return {text: dialog.textContent, values: dialog.querySelectorAll('dd').map(d => d.textContent)};
}
console.log(JSON.stringify({
  change: await openChoice('active', current),
  free: await openChoice('active', {...current, terms: {...plan, price_minor: 0, person_price_minor: 0}}),
  first: await openChoice('none', null),
  trial: await openChoice('none', null, 'Start a trial of Growth'),
  running: await openChoice('trial', trial, 'Start a trial of Growth'),
  convert: await openChoice('trial', trial)
}));
"""
    result = _run_node(script)
    for key in ('change', 'first', 'free', 'convert'):
        text = result[key]['text']
        assert 'SAR 140.00 per full month before tax' in text and 'Today' in text
        assert text.count('SAR') == 3  # Base, per person and full period only.
        assert 'remaining period' not in text
    assert 'total may be a credit' in result['change']['text']
    assert '14 days' in result['trial']['values']
    assert 'Until 22 Dec 2026' in result['running']['values']
    for key in ('trial', 'running'):
        assert 'Nothing is charged' in result[key]['text']
        assert 'Price after it, if you choose the plan' in result[key]['text']
    for key in ('first', 'trial', 'running', 'free', 'convert'):
        assert 'credit' not in result[key]['text'].lower()
