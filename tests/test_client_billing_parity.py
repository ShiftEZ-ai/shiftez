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
  closure: {{can_close: true}}, usage_summary: {{period: 'December 2026', headline: 'Growing steadily'}},
  usage_history: [{{date: '2026-12-01', people: 4, departments: 2}}],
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
host.querySelectorAll('button').find(b => b.getAttribute('aria-label') === 'Choose Growth').click();
const link = name => host.querySelectorAll('a').find(a => a.textContent === name)?.getAttribute('href');
console.log(JSON.stringify({{dialog: document.querySelector('dialog').textContent, text: host.textContent,
  portal: link('Billing portal'), recovery: link('Resolve payment'),
  history: host.textContent.includes('Usage history'), close: host.textContent.includes('Close organisation')}}));
"""
    result = _run_node(script)
    dialog = result['dialog']
    assert 'With 4 active people' in dialog and 'SAR 140.00 per full month before tax' in dialog
    assert 'unused days on your previous plan' in dialog and 'total may be a credit' in dialog
    assert '987.65' not in dialog and 'Proration preview' not in dialog
    assert 'Payment past due' in result['text']
    assert result['recovery'] == 'https://pay.example.test/recover'
    assert result['portal'] == 'https://pay.example.test/portal'
    assert result['history'] and result['close']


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


def _quote_case(client_modules, body):
    module = json.dumps((client_modules / 'billing.js').as_uri())
    script = AGENT_DOM + f"const moduleURL = {module};" + r"""
const {billingPage} = await import(moduleURL);
const api = await import(new URL('./api.js', moduleURL));
const plan = {id: 'new', revision: 7, name: 'Growth', currency: 'KWD', interval: 'year',
  price_minor: 10000, person_price_minor: 1000, trial_days: 14, available: true};
const row = {id: 'sub', revision: 2, plan_id: 'old', terms: {...plan, name: 'Larger', price_minor: 50000},
  started_on: '2026-12-01', period_starts_on: '2026-12-01', period_ends_on: '2027-01-01'};
const overview = {today: '2026-12-16', status: 'active', subscription: row, plans: [plan], auto_schedule_runs: 2,
  trial_available: false, usage: {people: {used: 4, limit: null}, departments: {used: 2, limit: null}},
  proration_preview: {amount_minor: 98765}};
const credit = {plan_id: 'new', plan_revision: 7, subscription_id: 'sub', subscription_revision: 2,
  quoted_at: '2026-12-16T01:32:30+03:00', period_starts_on: '2026-12-16', period_ends_on: '2027-12-16',
  currency: 'KWD', charges_minor: 14000, unused_credit_minor: 35000, tax_minor: -3150, amount_minor: -24150};
const charge = {...credit, unused_credit_minor: 0, tax_minor: 700, amount_minor: 14700};
const refusal = (status,code) => new Response(JSON.stringify({error:{code,message:'Refused'}}),
  {status,headers:{'Content-Type':'application/json'}});
const host = document.createElement('div'), reads = [], commands = [];
document.body.append(host);
let current = true, reply = () => json(credit), save = () => json({});
globalThis.fetch = async (url,options) => {
  if(url === '/api/billing')return json(overview);
  if(url === '/api/billing/account')return json({currency:null,invoices:[]});
  if(url === '/api/commands'){commands.push(JSON.parse(options.body));return save();}
  reads.push([url,options.method,options.cache]);
  return reply();
};
const open = (label='Choose Growth') => {
  host.querySelectorAll('button').find(b => b.getAttribute('aria-label') === label).click();
  return document.querySelector('dialog');
};
const press = d => d.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
const cancel = d => d.querySelectorAll('button').find(b => b.textContent === 'Cancel').click();
const enabled = d => d.isConnected && !d.querySelector('button.primary').disabled && !d.querySelector('button.primary').hidden;
const draw = async () => {host.replaceChildren();await billingPage(host,()=>current);};
const output = data => {console.log(JSON.stringify({reads,commands,failures,...data}));process.exit(0);};
await draw();
""" + body
    result = _run_node(script)
    assert result['failures'] == []
    return result


def test_signed_estimate_rechecked_before_one_original_consent_command(client_modules):
    result = _quote_case(client_modules, r"""
const dialog=open();
await settle();
const initial=dialog.textContent;
dialog.querySelector('textarea').value='Reviewed change';
reply=()=>json(charge);
press(dialog);await settle();
const updated=dialog.textContent, before=commands.length;
reply=()=>json({...charge,quoted_at:'2026-12-16T03:00:00Z'});
press(dialog);press(dialog);
await until('choose once',()=>commands.length>0||failures.length);
await settle();
output({initial,updated,before,closed:!dialog.isConnected});
""")
    assert result['reads'] == [[
        '/api/billing/plans/new/quote?plan_revision=7&subscription_id=sub&subscription_revision=2', 'GET', 'no-store'
    ]] * 3
    text = result['initial']
    assert 'KWD 14.000 per full year before tax' in text
    assert 'Estimated invoice credit-KWD 24.150' in text and 'Unused creditKWD 35.000' in text
    assert 'Tax-KWD 3.150' in text and 'ChargesKWD 14.000' in text
    assert '15 Dec 2026 22:32 UTC' in text and '16 Dec 2026 – 15 Dec 2027' in text
    assert 'excludes your existing balance' in text and '98.765' not in text
    assert result['before'] == 0 and 'estimate changed' in result['updated']
    assert 'Estimated invoice totalKWD 14.700' in result['updated'] and '-KWD' not in result['updated']
    assert result['closed'] and result['commands'] == [{
        'kind': 'billing.plan.choose', 'payload': {'trial': False, 'subscription_revision': 2, 'reason': 'Reviewed change'},
        'target_id': 'new', 'expected_revision': 7,
    }]


def test_missing_malformed_mismatched_or_denied_estimates_never_fall_back(client_modules):
    result = _quote_case(client_modules, r"""
const cases=[()=>refusal(409,'INVOICES_PENDING'),()=>refusal(409,'STALE_REVISION'),()=>refusal(403,'FORBIDDEN'),
  ()=>{throw new Error('offline')},()=>json(null),...[{plan_id:'other'},{subscription_id:'other'},{plan_revision:8},
    {subscription_revision:3},{currency:'USD'},{charges_minor:15000,amount_minor:-23150},{amount_minor:'-24150'},
    {unused_credit_minor:-35000,amount_minor:45850},
    {tax_minor:0.5},{quoted_at:'2026-12-16T01:32:30'},{period_ends_on:'2026-02-31'},{period_ends_on:'2026-12-16'},
    {period_starts_on:'2026-12-15'}].map(fields=>()=>json({...credit,...fields}))];
const errors=[];
for(reply of cases){
  const d=open();await settle();press(d);await settle();
  errors.push({text:d.textContent,enabled:enabled(d)});cancel(d);
}
output({errors});
""")
    assert not result['commands'] and len(result['reads']) == len(result['errors'])
    for error in result['errors']:
        assert not error['enabled'] and 'Estimated invoice' not in error['text']
        assert '98.765' not in error['text'] and error['text'].count('KWD') == 3
    assert 'Invoicing is still in progress' in result['errors'][0]['text']
    assert 'Refresh plans' in result['errors'][1]['text']
    assert 'Not available for your role.' in result['errors'][2]['text']
    assert 'Couldn’t verify' in result['errors'][3]['text']


def _assert_quote_rejected(result, reads):
    assert not result['commands'] and len(result['reads']) == reads
    assert not result['ready'] and 'Couldn’t verify' in result['text']
    assert 'Estimated invoice' not in result['text'] and result['text'].count('KWD') == 3
    assert '98.765' not in result['text']


def test_quote_cannot_turn_a_credit_into_a_charge_on_open(client_modules):
    result = _quote_case(client_modules, r"""
reply=()=>json({...credit,amount_minor:24150});
const dialog=open();await settle();
const text=dialog.textContent, ready=enabled(dialog);
press(dialog);await settle();
output({text,ready});
""")
    _assert_quote_rejected(result, reads=1)


def test_inconsistent_recheck_clears_prior_estimate_and_blocks_consent(client_modules):
    result = _quote_case(client_modules, r"""
const dialog=open();await settle();
const initial=dialog.textContent;
reply=()=>json({...credit,tax_minor:-3149});
press(dialog);await settle();
const text=dialog.textContent, ready=enabled(dialog);
press(dialog);await settle();
output({initial,text,ready});
""")
    assert 'Estimated invoice credit-KWD 24.150' in result['initial']
    _assert_quote_rejected(result, reads=2)


def test_free_plan_change_still_requires_a_verified_zero_quote(client_modules):
    result = _quote_case(client_modules, r"""
plan.price_minor=plan.person_price_minor=row.terms.price_minor=row.terms.person_price_minor=0;
await draw();
const zero={...credit,charges_minor:0,unused_credit_minor:0,tax_minor:0,amount_minor:0};
reply=()=>json(zero);
const first=open();await settle();
const initial=first.textContent;
reply=()=>refusal(409,'INVOICES_PENDING');
press(first);await settle();
const pending=first.textContent, blocked=!enabled(first)&&commands.length===0;
cancel(first);
reply=()=>json(zero);
const next=open();await settle();press(next);
await until('choose free plan',()=>commands.length>0||failures.length);
output({initial,pending,blocked});
""")
    assert 'Estimated invoice totalKWD 0.000' in result['initial']
    assert result['blocked'] and 'Invoicing is still in progress' in result['pending']
    assert 'Estimated invoice' not in result['pending']
    assert len(result['reads']) == 4 and all(read[1:] == ['GET', 'no-store'] for read in result['reads'])
    assert len(result['commands']) == 1 and result['commands'][0]['kind'] == 'billing.plan.choose'


def test_quote_scope_for_trials_first_purchase_and_ended_subscriptions(client_modules):
    result = _quote_case(client_modules, r"""
const visits=[];
for(const status of ['none','trial','trial_ended','ended','active']){
  overview.status=status;overview.trial_available=status==='none';
  overview.subscription=status==='none'?null:{...row,trial_ends_on:'2026-12-21'};
  await draw();
  if(status==='trial'||status==='none'){const d=open('Start a trial of Growth');await settle();cancel(d);}
  const d=open();await settle();visits.push([status,reads.length,enabled(d),d.textContent.includes('Estimated invoice')]);cancel(d);
}
output({visits});
""")
    assert result['visits'] == [
        ['none', 0, True, False], ['trial', 1, True, True], ['trial_ended', 2, True, True],
        ['ended', 3, True, True], ['active', 4, True, True],
    ]
    assert not result['commands']


def test_late_estimate_cannot_replace_a_reopened_choice_or_save_after_invalidation(client_modules):
    result = _quote_case(client_modules, r"""
const held=[];
reply=()=>new Promise(resolve=>held.push(resolve));
const first=open();press(first);cancel(first);
const next=open();await settle();
const waiting=!enabled(next);
held[1](json(charge));await settle();
held[0](json(credit));await settle();
const fresh=next.textContent;
press(next);await settle();
next.querySelector('textarea').value='Amended';
held[2](json(charge));await settle();
const noteChanged=next.textContent.includes('Your note changed');
press(next);await settle();
window.dispatchEvent(new CustomEvent('live-changes',{detail:[{scope:'people'}]}));
held[3](json(charge));await settle();
const cleared=!enabled(next)&&!next.textContent.includes('Estimated invoice');
api.leavePage();
await draw();
const left=open();api.leavePage();held[4](json(credit));await settle();
await draw();
const signedOut=open();api.clearSessionState();held[5](json(credit));await settle();
output({waiting,fresh,cleared,noteChanged,left:left.isConnected,signedOut:signedOut.isConnected});
""")
    assert result['waiting'] and 'KWD 14.700' in result['fresh'] and '24.150' not in result['fresh']
    assert result['noteChanged'] and result['cleared'] and not result['left'] and not result['signedOut']
    assert not result['commands'] and len(result['reads']) == 6


def test_final_refusal_drops_estimate_and_refresh_requires_new_choice(client_modules):
    result = _quote_case(client_modules, r"""
const denied=open();await settle();
reply=()=>refusal(403,'FORBIDDEN');
press(denied);await settle();
const blocked=!enabled(denied)&&!denied.textContent.includes('Estimated invoice')&&denied.textContent.includes('Not available for your role.');
cancel(denied);
reply=()=>json(credit);
save=()=>refusal(409,'STALE_REVISION');
const stale=open();await settle();press(stale);
await until('stale save',()=>stale.textContent.includes('Refresh plans')||failures.length);
press(stale);await settle();
const expired=!enabled(stale)&&!stale.textContent.includes('Estimated invoice');
overview.plans=[{...plan,revision:8}];overview.subscription={...row,revision:3};
stale.querySelectorAll('button').find(b=>b.textContent==='Refresh plans').click();
await settle();
reply=()=>json({...credit,plan_revision:8,subscription_revision:3,unused_credit_minor:14000,amount_minor:0,tax_minor:0});
const fresh=open();await settle();
output({blocked,expired,fresh:fresh.textContent});
""")
    assert result['blocked'] and result['expired']
    assert len(result['commands']) == 1 and result['commands'][0]['expected_revision'] == 7
    assert result['reads'][-1][0].endswith('plan_revision=8&subscription_id=sub&subscription_revision=3')
    assert 'Estimated invoice totalKWD 0.000' in result['fresh']
