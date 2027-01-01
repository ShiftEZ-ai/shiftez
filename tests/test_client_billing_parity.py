"""Focused client coverage for the billing parity surface."""
import json
import subprocess

from tests.test_client_agent_access import AGENT_DOM


def _run_node(script: str) -> dict:
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_billing_proration_and_lifecycle_recovery_controls(client_modules):
    module = json.dumps((client_modules / 'billing.js').as_uri())
    script = AGENT_DOM + f"""
const {{billingPage, prorationEstimate}} = await import({module});
const plan = {{id: 'new', revision: 1, name: 'Growth', description: '', currency: 'SAR', interval: 'month',
  price_minor: 10000, person_price_minor: 1000, trial_days: 0, available: true, limits: {{people: 100, departments: 20}}}};
const overview = {{status: 'past_due', today: '2026-12-16', auto_schedule_runs: 2, trial_available: false,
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
const link = name => host.querySelectorAll('a').find(a => a.textContent === name)?.getAttribute('href');
console.log(JSON.stringify({{estimate: prorationEstimate(overview, plan), text: host.textContent, usage,
  portal: link('Billing portal'), recovery: link('Resolve payment'),
  close: buttons.some(b => b.textContent === 'Close organisation')}}));
"""
    result = _run_node(script)
    assert result['estimate'] == 7226
    assert 'Payment past due' in result['text']
    assert result['recovery'] == 'https://pay.example.test/recover'
    assert result['portal'] == 'https://pay.example.test/portal'
    assert result['close']
    assert result['usage'] == [{'expanded': 'false', 'hidden': True, 'text': ''}]
