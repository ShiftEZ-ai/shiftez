"""Compiled-client unit tests for openRuleSource scheduling-fact revision mismatch and outcome handling."""
import json
import re
import subprocess

from .test_client_bidi import DOM_GLOBALS


def _cut(source: str, pattern: str) -> str:
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times in the compiled app.js'
    return found[0]


def _run_open_rule_source(client_modules, body: str):
    app_js = (client_modules / 'app.js').read_text(encoding='utf-8')
    helpers = '\n'.join((
        _cut(app_js, r'\n(let retiredRules = .*?)\nconst isNotFound = '),
        _cut(app_js, r'\n(const isNotFound = .*?;)\n'),
        _cut(app_js, r'\n(const canViewPersonFacts = .*?;)\n'),
        _cut(app_js, r'\n(function openFactSheet\(.*?\n\})\n'),
        _cut(app_js, r'\n(async function openRuleSource\(.*?\n\})\n'),
    ))
    api_uri = json.dumps((client_modules / 'api.js').as_uri())
    dom_uri = json.dumps((client_modules / 'dom.js').as_uri())
    routes_uri = json.dumps((client_modules / 'routes.js').as_uri())
    prelude = DOM_GLOBALS + r"""
N.prototype.addEventListener = function(type, fn) {
  this._listeners ??= new Map();
  this._listeners.set(type, [...(this._listeners.get(type) || []), fn]);
};
N.prototype.click = function() {
  for (const fn of this._listeners?.get('click') || []) fn({ preventDefault() {}, stopPropagation() {} });
};
const walkNodes = (root, pred, out = []) => {
  if (!root || typeof root !== 'object') return out;
  if (pred(root)) out.push(root);
  for (const child of root.childNodes || []) walkNodes(child, pred, out);
  return out;
};
""" + f"""
const {{ApiError, readOutcome, sessionChanged}} = await import({api_uri});
const {{el, button, note, refused, ROLE_REFUSED, couldntLoad, CAPABILITY, hasAccess}} = await import({dom_uri});
const {{routeHash}} = await import({routes_uri});

let me = {{ roles: ['coordinator'], person_id: null }};
const permits = (...keys) => Boolean(me && keys.some(key => hasAccess(me.roles, key)));
const requests = [], navigated = [], notifications = [], panels = [];
let catalogueCalls = 0, getHandler = async () => {{ throw new Error('unexpected get'); }};
const get = async (path) => {{ requests.push(path); return getHandler(path); }};
const navigate = (hash) => {{ navigated.push(hash); }};
const notify = (message, tone = 'info', action, error) => {{ notifications.push({{ message, tone, hasError: error !== undefined }}); }};
const dockPanel = (opts) => {{
  const body = el('div', {{ class: 'side-body' }});
  let closed = false;
  opts.build({{ body, close: () => {{ closed = true; }} }});
  const buttons = walkNodes(body, n => n.tagName === 'BUTTON');
  const notices = walkNodes(body, n => (n.className || '').includes('notice'));
  const inlineStyles = walkNodes(body, n => n.hasAttribute('style'));
  panels.push({{
    key: opts.key,
    className: opts.className,
    title: opts.title,
    sub: opts.sub,
    text: body.textContent,
    body,
    buttons,
    notices,
    inlineStyleCount: inlineStyles.length,
    isClosed: () => closed,
  }});
}};
let catalogue = [], refreshed = [];
const find = (_, id) => catalogue.find(p => p.id === id);
let catalogueDirty = 0;
const ensureCatalogues = async () => {{ catalogueCalls++; catalogue = refreshed; }};
const ruleCatalogueOn = () => true;
const catalogueEntryOf = () => undefined;
const labelOf = () => '';
const sheets = [], ruleSheet = (policy, title, options) => sheets.push({{policy, options}});
let records = [];
const conversions = async () => ({{records}});
const conversion = async id => ({{record: records.find(record => record.id === id)}});
const may = () => false;
const mayDecide = () => false;
const rulesCode = {{now: () => true}};
const ruleReview = () => {{}};
const refresh = async () => {{}};
const name = () => '';
const zone = () => 'UTC';
const ctx = () => ({{}});

const reset = (roles = ['coordinator'], personId = null) => {{
  me = roles ? {{ roles, person_id: personId }} : null;
  requests.length = 0;
  navigated.length = 0;
  notifications.length = 0;
  panels.length = 0;
  catalogueCalls = 0;
  catalogue = refreshed = [];
  sheets.length = 0;
  retiredRules = null;
  effectiveSources = {{}};
  retiredVisit++;
}};
""" + helpers + body
    done = subprocess.run(
        ['node', '--input-type=module', '-e', prelude],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=20,
    )
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
    return json.loads(done.stdout)


def test_person_specific_path_revision_mismatch_current_and_permissions(client_modules):
    got = _run_open_rule_source(client_modules, r"""
const fact = {
  id: 'fact-1',
  revision: 2,
  status: 'active',
  kind: 'workload',
  person_id: 'p1',
  reason: 'Synthetic updated workload limit',
  starts_on: '2026-10-01',
  ends_on: '2026-11-01',
};
getHandler = async (path) => {
  if (path === '/api/people/p1/scheduling-facts') return { active: [fact], proposed: [], history: [] };
  throw new Error('unexpected path ' + path);
};

// 1. Stale revision (rev 1 link -> rev 2 active) for permitted coordinator: warns before navigation.
reset(['coordinator']);
const staleOk = await openRuleSource('fact-1', { personId: 'p1', sourceKind: 'fact', revision: 1 });
const staleNavBeforeClick = [...navigated];
const stalePanel = panels[0];
const openBtn = stalePanel.buttons.find(b => b.textContent === 'Open revision 2');
openBtn.click();
const staleSummary = {
  ok: staleOk,
  requests: [...requests],
  navBeforeClick: staleNavBeforeClick,
  navAfterClick: [...navigated],
  closedAfterClick: stalePanel.isClosed(),
  panelKey: stalePanel.key,
  panelClass: stalePanel.className,
  panelSub: stalePanel.sub,
  panelText: stalePanel.text,
  noticeRole: stalePanel.notices[0]?.getAttribute('role'),
  noticeClass: stalePanel.notices[0]?.className,
  inlineStyleCount: stalePanel.inlineStyleCount,
  buttonLabels: stalePanel.buttons.map(b => b.textContent),
};

// 2. Stale revision for staff viewing own fact: explicit button is permitted.
reset(['staff'], 'p1');
const ownStaleOk = await openRuleSource('fact-1', { personId: 'p1', sourceKind: 'fact', revision: 1 });
const ownButtons = panels[0].buttons.map(b => b.textContent);

// 3. Stale revision for denied role (defense-in-depth if fact ever returned): no navigation button offered.
reset(['credentialer']);
const deniedStaleOk = await openRuleSource('fact-1', { personId: 'p1', sourceKind: 'fact', revision: 1 });
const deniedButtons = panels[0].buttons.map(b => b.textContent);

// 4. Current revision (rev 2 -> rev 2): navigates directly with no mismatch warning panel.
reset(['coordinator']);
const currentOk = await openRuleSource('fact-1', { personId: 'p1', sourceKind: 'fact', revision: 2 });
const currentSummary = { ok: currentOk, navigated: [...navigated], panelCount: panels.length };

// 5. No revision requested (null): preserves direct navigation.
reset(['coordinator']);
const noRevOk = await openRuleSource('fact-1', { personId: 'p1', sourceKind: 'fact', revision: null });
const noRevSummary = { ok: noRevOk, navigated: [...navigated], panelCount: panels.length };

console.log(JSON.stringify({ staleSummary, ownStaleOk, ownButtons, deniedStaleOk, deniedButtons, currentSummary, noRevSummary }));
""")

    stale = got['staleSummary']
    assert stale['ok'] is True
    assert stale['requests'] == ['/api/people/p1/scheduling-facts']
    assert stale['navBeforeClick'] == []
    assert stale['navAfterClick'] == ['people?open=p1&tab=facts&fact=fact-1']
    assert stale['closedAfterClick'] is True
    assert stale['panelKey'] == 'rule'
    assert stale['panelClass'] == 'rule-sheet'
    assert stale['panelSub'] == 'Revision 2 · active'
    assert 'This finding came from revision 1, while revision 2 is now active.' in stale['panelText']
    assert 'Synthetic updated workload limit' in stale['panelText']
    assert '2026-10-01 – 2026-11-01' in stale['panelText']
    assert 'Status: active' in stale['panelText']
    assert stale['noticeRole'] == 'status'
    assert 'warning' in stale['noticeClass']
    assert stale['inlineStyleCount'] == 0
    assert stale['buttonLabels'] == ['Open revision 2']

    assert got['ownStaleOk'] is True and got['ownButtons'] == ['Open revision 2']
    assert got['deniedStaleOk'] is True and got['deniedButtons'] == []
    assert got['currentSummary'] == {'ok': True, 'navigated': ['people?open=p1&tab=facts&fact=fact-1'], 'panelCount': 0}
    assert got['noRevSummary'] == {'ok': True, 'navigated': ['people?open=p1&tab=facts&fact=fact-1'], 'panelCount': 0}


def test_direct_lookup_path_revision_mismatch_and_department_level_fact(client_modules):
    got = _run_open_rule_source(client_modules, r"""
const personFact = {
  id: 'fact-2',
  revision: 2,
  status: 'active',
  kind: 'overtime_offer',
  person_id: 'p2',
  reason: 'Updated overtime offer rev 2',
  starts_on: '2026-10-05',
  ends_on: null,
};
const deptFact = {
  id: 'fact-dept',
  revision: 3,
  status: 'retired',
  kind: 'protected_time',
  person_id: null,
  reason: 'Protected academic block',
  starts_on: '2026-10-10',
  ends_on: '2026-10-12',
};
getHandler = async (path) => {
  if (path === '/api/scheduling-facts/fact-2') return { fact: personFact };
  if (path === '/api/scheduling-facts/fact-dept') return { fact: deptFact };
  throw new Error('unexpected path ' + path);
};

// 1. Direct path stale revision on person-linked fact: warns first, button navigates on click.
reset(['coordinator']);
const staleOk = await openRuleSource('fact-2', { sourceKind: 'fact', revision: 1 });
const navBefore = [...navigated];
panels[0].buttons.find(b => b.textContent === 'Open revision 2').click();
const directStale = {
  ok: staleOk,
  requests: [...requests],
  navBefore,
  navAfter: [...navigated],
  text: panels[0].text,
  noticeRole: panels[0].notices[0]?.getAttribute('role'),
  inlineStyleCount: panels[0].inlineStyleCount,
};

// 2. Direct path current revision on person-linked fact: navigates directly.
reset(['coordinator']);
const curOk = await openRuleSource('fact-2', { sourceKind: 'fact', revision: 2 });
const directCurrent = { ok: curOk, navigated: [...navigated], panelCount: panels.length };

// 3. Direct path current revision for denied role (defense-in-depth): refuses cleanly, never navigates.
reset(['staff'], 'p1');
const deniedCurOk = await openRuleSource('fact-2', { sourceKind: 'fact', revision: 2 });
const directDeniedCurrent = { ok: deniedCurOk, navigated: [...navigated], panelCount: panels.length, notifications: [...notifications] };

// 4. Direct path stale revision on department-level fact (no person_id): warns, no person-open button.
reset(['coordinator']);
const deptStaleOk = await openRuleSource('fact-dept', { sourceKind: 'fact', revision: 1 });
const deptStale = {
  ok: deptStaleOk,
  navigated: [...navigated],
  text: panels[0].text,
  buttons: panels[0].buttons.map(b => b.textContent),
  noticeRole: panels[0].notices[0]?.getAttribute('role'),
};

// 5. Direct path current revision on department-level fact: read-only sheet, no mismatch notice.
reset(['coordinator']);
const deptCurOk = await openRuleSource('fact-dept', { sourceKind: 'fact', revision: 3 });
const deptCurrent = {
  ok: deptCurOk,
  navigated: [...navigated],
  noticeCount: panels[0].notices.length,
  text: panels[0].text,
};

console.log(JSON.stringify({ directStale, directCurrent, directDeniedCurrent, deptStale, deptCurrent }));
""")

    assert got['directStale']['ok'] is True
    assert got['directStale']['requests'] == ['/api/scheduling-facts/fact-2']
    assert got['directStale']['navBefore'] == []
    assert got['directStale']['navAfter'] == ['people?open=p2&tab=facts&fact=fact-2']
    assert 'This finding came from revision 1, while revision 2 is now active.' in got['directStale']['text']
    assert 'Updated overtime offer rev 2' in got['directStale']['text']
    assert '2026-10-05 – Ongoing' in got['directStale']['text']
    assert got['directStale']['noticeRole'] == 'status'
    assert got['directStale']['inlineStyleCount'] == 0

    assert got['directCurrent'] == {'ok': True, 'navigated': ['people?open=p2&tab=facts&fact=fact-2'], 'panelCount': 0}
    assert got['directDeniedCurrent'] == {
        'ok': False,
        'navigated': [],
        'panelCount': 0,
        'notifications': [{'message': 'Not available for your role.', 'tone': 'error', 'hasError': False}],
    }
    assert got['deptStale']['ok'] is True
    assert got['deptStale']['navigated'] == []
    assert got['deptStale']['buttons'] == []
    assert got['deptStale']['noticeRole'] == 'status'
    assert 'This finding came from revision 1, while revision 3 is now retired.' in got['deptStale']['text']
    assert got['deptCurrent']['ok'] is True
    assert got['deptCurrent']['noticeCount'] == 0
    assert 'Protected academic block' in got['deptCurrent']['text']


def test_forbidden_unavailable_not_found_and_session_changed_across_both_paths(client_modules):
    got = _run_open_rule_source(client_modules, r"""
const runCase = async (opts, handler, roles = ['staff'], personId = 'p-self') => {
  reset(roles, personId);
  getHandler = handler;
  const ok = await openRuleSource('fact-x', opts);
  return {
    ok,
    requests: [...requests],
    navigated: [...navigated],
    panelCount: panels.length,
    notifications: [...notifications],
    catalogueCalls,
    retiredCalls: requests.filter(path => path.startsWith('/api/policies?')).length,
  };
};

// Path 1: 403 forbidden must stop immediately (no fallback to Path 2 or policies, no leak).
const p1Forbidden = await runCase(
  { personId: 'p-other', sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('FORBIDDEN', 'Your current role does not permit reading this person record', 403); },
);
const p1ForbiddenQuiet = await runCase(
  { personId: 'p-other', sourceKind: 'fact', revision: 1, quiet: true },
  async () => { throw new ApiError('FORBIDDEN', 'Forbidden', 403); },
);

// Path 1: 500 server error -> unavailable notice, no fallback to Path 2.
const p1ServerErr = await runCase(
  { personId: 'p-other', sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('SERVER_ERROR', 'The service had a problem. Try again in a moment.', 500); },
  ['coordinator'],
);

// Path 1: network error (status 0) -> unavailable notice, no fallback.
const p1NetworkErr = await runCase(
  { personId: 'p-other', sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('READ_UNAVAILABLE', 'Connection lost. The server could not be reached.', 0); },
  ['coordinator'],
);

// Path 2: 403 forbidden -> refusal without leaking or policy fallback.
const p2Forbidden = await runCase(
  { sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('FORBIDDEN', 'Forbidden', 403); },
);

// Path 2: 500 server error -> unavailable notice.
const p2ServerErr = await runCase(
  { sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('SERVER_ERROR', 'The service had a problem. Try again in a moment.', 500); },
  ['coordinator'],
);

// Path 2: 404 not found -> distinct warning without policy fallback.
const p2NotFound = await runCase(
  { sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('NOT_FOUND', 'Record not found', 404); },
  ['coordinator'],
);
const p2NotFoundQuiet = await runCase(
  { sourceKind: 'fact', revision: 1, quiet: true },
  async () => { throw new ApiError('NOT_FOUND', 'Record not found', 404); },
  ['coordinator'],
);

// Path 1 empty (200 without id) + Path 2 404 -> warning, no policy fallback.
const p1EmptyThenNotFound = await runCase(
  { personId: 'p1', sourceKind: 'fact', revision: 1 },
  async (path) => {
    if (path.startsWith('/api/people/')) return { active: [], proposed: [], history: [] };
    throw new ApiError('NOT_FOUND', 'Record not found', 404);
  },
  ['coordinator'],
);

// Session changed / page left -> silent false on both paths.
const p1SessionChanged = await runCase(
  { personId: 'p1', sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('SESSION_CHANGED', 'Changed', 0); },
  ['coordinator'],
);
const p2PageLeft = await runCase(
  { sourceKind: 'fact', revision: 1 },
  async () => { throw new ApiError('PAGE_LEFT', 'Left', 0); },
  ['coordinator'],
);

console.log(JSON.stringify({
  p1Forbidden, p1ForbiddenQuiet, p1ServerErr, p1NetworkErr,
  p2Forbidden, p2ServerErr, p2NotFound, p2NotFoundQuiet,
  p1EmptyThenNotFound, p1SessionChanged, p2PageLeft,
}));
""")

    assert got['p1Forbidden'] == {
        'ok': False,
        'requests': ['/api/people/p-other/scheduling-facts'],
        'navigated': [],
        'panelCount': 0,
        'notifications': [{'message': 'Not available for your role.', 'tone': 'error', 'hasError': False}],
        'catalogueCalls': 0,
        'retiredCalls': 0,
    }
    assert got['p1ForbiddenQuiet']['ok'] is False and got['p1ForbiddenQuiet']['notifications'] == []

    assert got['p1ServerErr']['ok'] is False
    assert got['p1ServerErr']['requests'] == ['/api/people/p-other/scheduling-facts']
    assert got['p1ServerErr']['notifications'][0]['tone'] == 'error'
    assert got['p1ServerErr']['notifications'][0]['message'].startswith('Couldn’t load this scheduling fact.')
    assert got['p1ServerErr']['catalogueCalls'] == 0 and got['p1ServerErr']['retiredCalls'] == 0

    assert got['p1NetworkErr']['ok'] is False
    assert got['p1NetworkErr']['requests'] == ['/api/people/p-other/scheduling-facts']
    assert got['p1NetworkErr']['notifications'][0]['tone'] == 'error'
    assert 'Connection lost.' in got['p1NetworkErr']['notifications'][0]['message']

    assert got['p2Forbidden'] == {
        'ok': False,
        'requests': ['/api/scheduling-facts/fact-x'],
        'navigated': [],
        'panelCount': 0,
        'notifications': [{'message': 'Not available for your role.', 'tone': 'error', 'hasError': False}],
        'catalogueCalls': 0,
        'retiredCalls': 0,
    }

    assert got['p2ServerErr']['ok'] is False
    assert got['p2ServerErr']['notifications'][0]['tone'] == 'error'
    assert got['p2ServerErr']['notifications'][0]['message'].startswith('Couldn’t load this scheduling fact.')

    assert got['p2NotFound'] == {
        'ok': False,
        'requests': ['/api/scheduling-facts/fact-x'],
        'navigated': [],
        'panelCount': 0,
        'notifications': [{'message': 'This scheduling fact is no longer available. Refresh to see its source.', 'tone': 'warning', 'hasError': False}],
        'catalogueCalls': 0,
        'retiredCalls': 0,
    }
    assert got['p2NotFoundQuiet']['ok'] is False and got['p2NotFoundQuiet']['notifications'] == []

    assert got['p1EmptyThenNotFound']['ok'] is False
    assert got['p1EmptyThenNotFound']['requests'] == ['/api/people/p1/scheduling-facts', '/api/scheduling-facts/fact-x']
    assert got['p1EmptyThenNotFound']['notifications'][0]['tone'] == 'warning'
    assert got['p1EmptyThenNotFound']['catalogueCalls'] == 0 and got['p1EmptyThenNotFound']['retiredCalls'] == 0

    assert got['p1SessionChanged']['ok'] is False and got['p1SessionChanged']['notifications'] == []
    assert got['p2PageLeft']['ok'] is False and got['p2PageLeft']['notifications'] == []


def test_retired_source_opens_original_with_destinations_without_completing_history(client_modules):
    _run_open_rule_source(client_modules, r"""
const {default: assert} = await import('node:assert/strict');
const path = '/api/policies?status=retired&effective=true';
const source = {id:'old', status:'retired', revision:4, approved_by:'reviewer', definition:{rule:{kind:'max_duties'}}};
const effective = {...source, status:'active', revision:3};
const other = {...source, id:'other'};
const destination = {kind:'policy', id:'live', line_id:'line'};
records = [{id:'conversion', status:'active', plan:{
  bindings:[{source_policy_id:source.id, destinations:[destination]}],
  targets:[{row:{id:'live'}, catalogue_id:'workload_limit'}], scheduling_facts:[]
}}];
const selected = {policies:[source], effective:{old:effective}};
const earlier = {policies:[other], effective:{other}, has_more:true};
getHandler = async () => selected;
assert.equal(await openRuleSource('old', {lineId:'line'}), true);
assert.deepEqual(requests, [path+'&policy_id=old']);
assert.equal(catalogueCalls, 1);
assert.deepEqual(sheets[0].policy, {...source, _conversion_id:'conversion',
  _destinations:[{...destination, catalogue_id:'workload_limit', fact:undefined}]});
assert.equal(sheets[0].options.lineId, 'line');
assert.equal(referencePolicy('old'), effective);
assert.equal(retiredRules, null);
getHandler = async url => url === path ? earlier : selected;
assert.deepEqual(await loadRetired(), [other, source]);
assert.deepEqual(requests.slice(1), [path, path+'&offset=1']);
assert.deepEqual(effectiveSources, {old:effective, other});
assert.equal(await openRuleSource('other'), true);
assert.equal(sheets[1].policy, other);
assert.equal(requests.length, 3);

// An older server ignores the filter. Even then, only an exact match opens.
reset();
getHandler = async url => url.includes('offset=') ? selected : earlier;
assert.equal(await openRuleSource('old'), true);
assert.deepEqual(requests, [path+'&policy_id=old', path+'&offset=1']);
assert.equal(sheets[0].policy.id, 'old');
assert.equal(retiredRules, null);
reset();
const dropped = new ApiError('READ_UNAVAILABLE', 'Dropped', 0);
getHandler = async url => {
  if (url.includes('offset=')) throw dropped;
  return {...selected, has_more:true};
};
await assert.rejects(openRuleSource('old'), e => e === dropped);
assert.deepEqual(sheets, []);
assert.deepEqual(effectiveSources, {});
assert.equal(retiredRules, null);
reset();
refreshed = [effective];
assert.equal(await openRuleSource('old', {sheet:true}), true);
assert.equal(sheets[0].policy, effective);
assert.deepEqual(requests, []);
console.log('{}');
""")


def test_retired_source_failure_retry_visit_and_fact_fallback(client_modules):
    _run_open_rule_source(client_modules, r"""
const {default: assert} = await import('node:assert/strict');
const source = {id:'old', status:'retired', definition:{rule:{}}};
const page = {policies:[source], effective:{old:source}};
for (const error of [new ApiError('FORBIDDEN','Denied',403), new ApiError('SESSION_CHANGED','Left',0),
                     new ApiError('READ_UNAVAILABLE','Dropped',0)]) {
  reset();
  getHandler = async () => { throw error; };
  await assert.rejects(openRuleSource('old'), e => e === error);
  assert.equal(requests.length, 1);
  assert.deepEqual(sheets, []);
  assert.equal(retiredRules, null);
  assert.deepEqual(effectiveSources, {});
}
getHandler = async () => page;
assert.equal(await openRuleSource('old'), true);
assert.equal(sheets[0].policy, source);
reset();
let start, release;
const started = new Promise(resolve => {start = resolve;});
getHandler = () => new Promise(resolve => {release = resolve; start();});
const opening = openRuleSource('old');
await started;
assert.deepEqual(sheets, []);
assert.deepEqual(effectiveSources, {});
const newer = {...source, revision:5};
getHandler = async () => ({policies:[newer], effective:{old:newer}});
await loadRetired();
release(page);
await opening;
assert.equal(sheets[0].policy, newer);
assert.equal(referencePolicy('old'), newer);
assert.deepEqual(retiredRules, [newer]);
reset();
getHandler = () => new Promise(resolve => {release = resolve;});
const pending = loadRetired('old');
assert.deepEqual(effectiveSources, {});
assert.equal(retiredRules, null);
retiredVisit++;
release(page);
await pending;
assert.deepEqual(effectiveSources, {});
assert.equal(retiredRules, null);

for (const missing of [true, false]) {
  reset();
  getHandler = async url => {
    if (url.startsWith('/api/policies?')) return {policies:[], effective:{}};
    if (missing) throw new ApiError('NOT_FOUND','Missing',404);
    return {fact:{id:'fact&1', kind:'overtime_offer', revision:1}};
  };
  assert.equal(await openRuleSource('fact&1'), !missing);
  assert.deepEqual(requests, ['/api/policies?status=retired&effective=true&policy_id=fact%261',
                              '/api/scheduling-facts/fact%261']);
  assert.deepEqual(sheets, []);
  assert.equal(panels.length, Number(!missing));
  assert.equal(notifications.length, Number(missing));
}
console.log('{}');
""")
