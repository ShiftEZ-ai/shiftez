"""Period job limits are terms of the selected offer, independent of live usage."""
import json

import pytest

from tests.test_client_agent_access import AGENT_DOM
from tests.test_client_billing_parity import _run_node


def billing_script(client_modules):
    return AGENT_DOM + f"""
const {{billingPage, plansPage}} = await import({json.dumps((client_modules / 'billing.js').as_uri())});
const {{PLAN_COUNT_LIMITS, PLAN_QUOTA_LIMITS}} = await import({json.dumps((client_modules / 'generated.js').as_uri())});
""" + r"""
const plan = {id:'offer', revision:4, name:'Synthetic', description:'Test', currency:'SAR', interval:'month',
  price_minor:12000, person_price_minor:0, trial_days:14, available:true,
  limits:{people:80, solver_jobs:17, ai_jobs:null, future_limit:73}};
const buttonNamed = name => document.querySelectorAll('button').find(b => b.getAttribute('aria-label') === name);
"""


@pytest.mark.parametrize('create, edits, expected', [
    (False, {}, {'people': 80, 'solver_jobs': 17, 'ai_jobs': None, 'future_limit': 73}),
    (False, {'solver_jobs': '', 'ai_jobs': '19', 'api_jobs': '123'},
     {'people': 80, 'solver_jobs': None, 'ai_jobs': 19, 'api_jobs': 123, 'future_limit': 73}),
    (False, {'solver_jobs': '22'}, {'people': 80, 'solver_jobs': 22, 'ai_jobs': None, 'future_limit': 73}),
    (True, {'api_jobs': '61'}, {'people': None, 'departments': None, 'api_jobs': 61}),
])
def test_only_changed_period_quotas_are_written(client_modules, create, edits, expected):
    script = billing_script(client_modules) + f"""
const create = {json.dumps(create)}, edits = {json.dumps(edits)};
""" + r"""
const sent = Promise.withResolvers();
globalThis.fetch = async (url, init) => {
  if (url.endsWith('/api/commands')) {
    sent.resolve(JSON.parse(init.body));
    return json({record:plan});
  }
  return json(url.endsWith('/plans') ? {plans:[plan]} : {settings:null});
};
await plansPage(document.body, () => true);
if (create) document.querySelectorAll('button').find(b => b.textContent === 'Add plan').click();
else buttonNamed('Edit Synthetic').click();
const form = document.querySelector('dialog').querySelector('form');
const input = label => form.querySelectorAll('input').find(i => i.getAttribute('name') === label);
const controls = Object.fromEntries(Object.entries(PLAN_QUOTA_LIMITS).map(([key,label]) => {
  const field = input(label);
  const attributes = ['type','min','max','step','placeholder'].map(k => field.getAttribute(k));
  const initial = field.value;
  if (key in edits) field.value = edits[key];
  return [key, [initial, ...attributes]];
}));
input('Name').value = 'Revised';
if (create) form.querySelectorAll('select').find(s => s.getAttribute('name') === 'Currency').value = 'SAR';
form.querySelector('textarea').value = '  Change quotas  ';
form.dispatchEvent(new Event('submit', {cancelable:true}));
console.log(JSON.stringify({controls, bounds:PLAN_COUNT_LIMITS, command:await sent.promise}));
process.exit(0);
"""
    result = _run_node(script)
    bounds = result['bounds']
    attributes = ['number', str(bounds['min']), str(bounds['max']), '1', 'No limit']
    assert result['controls'] == {
        'solver_jobs': ['' if create else '17', *attributes], 'ai_jobs': ['', *attributes],
        'api_jobs': ['', *attributes],
    }
    command = result['command']
    assert command['kind'] == 'billing.plan.save'
    assert command.get('target_id') == (None if create else 'offer')
    assert command.get('expected_revision') == (None if create else 4)
    assert command['payload']['reason'] == 'Change quotas'
    assert command['payload']['limits'] == expected


@pytest.mark.parametrize('status', ['trial', 'active'])
def test_saved_terms_stay_separate_from_offers_and_confirmations(client_modules, status):
    script = billing_script(client_modules) + f"const status = {json.dumps(status)};" + r"""
const other = {...plan, id:'other', name:'Alternate', limits:{solver_jobs:55, ai_jobs:56, api_jobs:57}};
const unlimited = {...plan, id:'unlimited', name:'Unlimited', limits:{ai_jobs:null}};
const overview = {today:'2026-12-16', status, trial_available:false, auto_schedule_runs:99,
  usage:{people:{used:4, limit:50}, departments:{used:2, limit:5}}, plans:[plan,other,unlimited],
  subscription:{id:'saved', revision:3, plan_id:plan.id, trial_ends_on:'2026-12-29',
    period_starts_on:'2026-12-01', period_ends_on:'2027-01-01', ends_on:null,
    terms:{...plan, limits:{people:50, departments:5, solver_jobs:31, ai_jobs:32, api_jobs:33}}}};
globalThis.fetch = async url => json(url.endsWith('/billing') ? overview : {invoices:[],payments:[]});
await billingPage(document.body, () => true);
const values = root => Object.fromEntries(root.querySelectorAll('dt').map(dt =>
  [dt.textContent,dt.parentElement.querySelector('dd').textContent]));
const saved = values(document.querySelector('.rule-facts'));
const offers = document.querySelectorAll('td').filter(cell => cell.querySelector('.plan-name')).map(cell =>
  cell.querySelectorAll('.muted').map(n => n.textContent));
const changed = document.querySelectorAll('td').filter(cell => cell.textContent.includes('Quotas differ'))
  .map(cell => cell.querySelector('strong').textContent);
const usage = document.querySelectorAll('.plan-use').map(n => n.textContent);
buttonNamed(status === 'trial' ? 'Start a trial of Alternate' : 'Choose Alternate').click();
const confirm = values(document.querySelector('dialog'));
console.log(JSON.stringify({saved, offers, changed, usage, confirm, labels:PLAN_QUOTA_LIMITS}));
"""
    result = _run_node(script)
    labels = result['labels']
    assert [result['saved'][labels[k]] for k in ('solver_jobs', 'ai_jobs', 'api_jobs')] == ['31', '32', '33']
    assert [result['confirm'][labels[k]] for k in ('solver_jobs', 'ai_jobs', 'api_jobs')] == ['55', '56', '57']
    assert result['offers'] == [
        ['Test', f"{labels['solver_jobs']} 17", f"{labels['ai_jobs']} No limit", f"{labels['api_jobs']} No limit"],
        ['Test', f"{labels['solver_jobs']} 55", f"{labels['ai_jobs']} 56", f"{labels['api_jobs']} 57"],
        ['Test', 'Job quotas No limit'],
    ]
    assert result['changed'] == ['Synthetic']
    assert result['usage'] == ['Active people4 of 50', 'Departments2 of 5', 'Auto-schedule runs this month99']
