"""Compiled-client tests for offline own upcoming duties (issue 2386):
1. Stores ONLY the signed-in person's own upcoming published duties (strips colleagues, contacts, notes, drafts, tokens).
2. Enforces configurable TTL expiry (TTL=0 disables and clears; past expires_at rejects and clears; tightening TTL clamps).
3. Purges stored copy on explicit sign-out, HTTP 401/403 access loss, session-expired, and account/tenant switch.
4. Renders read-only offline view with last-synced time on offline restart, clears on Remove saved copy, and retries cleanly.
"""
import json
import re
import subprocess
from pathlib import Path

from tests.test_client_app_fragments import cut
from tests.test_client_signin_offline import FORM_HARNESS

APP_TS = Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts'
SW_JS = Path(__file__).resolve().parents[1] / 'apps/web/public/assets/sw.js'

STORAGE_SHIM = r"""
const store = new Map();
let session = new Map();
Object.defineProperty(globalThis, 'sessionStorage', {configurable: true, value: {
  getItem: k => session.get(k) ?? null,
  setItem: (k, v) => session.set(k, String(v)),
  removeItem: k => session.delete(k),
}});
let now = Date.parse('2026-11-10T09:00:00Z');
Date.now = () => now;
let expire;
window.setTimeout = (fn, ms) => { expire = fn; return 1; };
window.clearTimeout = () => { expire = null; };
const account = identity => localStorage.setItem('rota.account', JSON.stringify({identity, name:'Staff', at:now}));
MockClassList.prototype.toggle = function(key, force = !this.contains(key)) {
  if (force) this.add(key); else this.remove(key);
  return force;
};
const match = MockNode.prototype._matchesOne;
MockNode.prototype._matchesOne = function(sel) {
  return sel === 'button' ? this.tagName === 'BUTTON' : match.call(this, sel);
};
const storageApi = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: k => { store.delete(k); },
  clear: () => { store.clear(); },
};
Object.defineProperty(globalThis, 'localStorage', {
  configurable: true,
  value: new Proxy(storageApi, {
    ownKeys: () => [...store.keys()],
    getOwnPropertyDescriptor: (_t, k) => (store.has(k) ? {enumerable: true, configurable: true, value: store.get(k)} : undefined),
  }),
});
"""


def _run_node(script):
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=20,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_save_keeps_only_own_upcoming_published_duties_and_strips_colleagues_and_private_fields(client_modules):
    mod_url = json.dumps((client_modules / 'offline_duties.js').as_uri())
    script = FORM_HARNESS + STORAGE_SHIM + f"""
const m = await import({mod_url});
const nowMs = Date.parse('2026-11-10T09:00:00Z');
const me = {{
  identity_id: 'id-staff-1',
  display_name: 'Staff 01 (test)',
  roles: ['staff'],
  person_id: 'person-1',
  staff_swap_access: true,
  organisation: {{id: 'org-1', revision: 1, name: 'Org (test)', timezone: 'Etc/GMT-2', week_start: 0}},
  department: {{id: 'dept-1', revision: 1, name: 'Department A (test)', offline_duties_ttl_hours: 12}},
  environment: 'test',
  deployment: 'test',
  production_qualified: false,
  version: '0.0.0',
  release: '0.0.0',
  catalogue_version: 2,
}};
const rows = [
  // Own upcoming published duty WITH sensitive/colleague fields attached
  {{
    id: 'duty-2',
    person_id: 'person-1',
    kind: 'duty',
    state: 'published',
    start: '2026-11-12T06:00:00Z',
    end: '2026-11-12T10:00:00Z',
    label: 'Morning clinic',
    location_name: 'Main wing',
    services: [{{id: 'svc-1', name: 'Clinic A'}}],
    team_lead: true,
    overtime: false,
    supervisor_person_id: 'person-2',
    trainee_ids: ['person-3'],
    pair_names: {{'person-2': 'Staff 02 (test)'}},
    colleague_phone: '+1-555-0100',
    colleague_email: 'colleague@example.test',
    own_report_status: 'pending',
    private_reason: 'Private health note',
    token: 'secret-token-value',
  }},
  // Earlier own upcoming duty (verifies chronological sorting)
  {{
    id: 'duty-1',
    person_id: 'person-1',
    kind: 'duty',
    state: 'published',
    start: '2026-11-11T06:00:00Z',
    end: '2026-11-11T10:00:00Z',
    label: 'Evening cover',
    location_name: 'Ward North',
    services: [],
    overtime: true,
  }},
  // Must be excluded: another person's duty
  {{
    id: 'duty-other',
    person_id: 'person-2',
    kind: 'duty',
    state: 'published',
    start: '2026-11-11T06:00:00Z',
    end: '2026-11-11T10:00:00Z',
    label: 'Colleague duty',
    location_name: 'Clinic B',
  }},
  // Must be excluded: draft/unpublished duty
  {{
    id: 'duty-draft',
    person_id: 'person-1',
    kind: 'duty',
    state: 'draft',
    start: '2026-11-13T06:00:00Z',
    end: '2026-11-13T10:00:00Z',
    label: 'Draft clinic',
  }},
  // Must be excluded: cancelled duty
  {{
    id: 'duty-cancelled',
    person_id: 'person-1',
    kind: 'duty',
    state: 'published',
    cancelled: true,
    start: '2026-11-14T06:00:00Z',
    end: '2026-11-14T10:00:00Z',
    label: 'Cancelled clinic',
  }},
  // Must be excluded: past duty
  {{
    id: 'duty-past',
    person_id: 'person-1',
    kind: 'duty',
    state: 'published',
    start: '2026-11-09T06:00:00Z',
    end: '2026-11-09T10:00:00Z',
    label: 'Past clinic',
  }},
  // Must be excluded: leave entry
  {{
    id: 'leave-1',
    person_id: 'person-1',
    kind: 'leave',
    start: '2026-11-15T00:00:00Z',
    end: '2026-11-16T00:00:00Z',
    label: 'Annual leave',
  }},
];
account(me.identity_id);
for (const [key,value] of Object.entries({{state:undefined, organisation_id:'org-2', department_id:'dept-2', identity_id:'id-2', closed:true}})) {{
  rows.push({{...rows[0], id:'excluded-'+key, [key]:value}});
}}
const saved = m.saveOfflineDuties(me, rows, nowMs);
const raw = localStorage.getItem(m.OFFLINE_DUTIES_KEY);
const readBack = m.readOfflineDuties(nowMs + 60_000);
console.log(JSON.stringify({{saved, raw, readBack}}));
"""
    got = _run_node(script)
    raw = got['raw']
    # Zero colleague names, contact details, private notes, drafts, or credentials in localStorage.
    for forbidden in ('Staff 02', 'person-2', 'person-3', '+1-555-0100', 'colleague@example.test',
                      'Private health note', 'secret-token-value', 'Draft clinic', 'Cancelled clinic',
                      'Past clinic', 'Annual leave', 'pair_names', 'supervisor_person_id', 'own_report_status'):
        assert forbidden not in raw, f'unexpected leak {forbidden!r} in {raw}'
    duties = got['readBack']['duties']
    assert [d['id'] for d in duties] == ['duty-1', 'duty-2']
    assert duties[0] == {
        'id': 'duty-1',
        'start': '2026-11-11T06:00:00Z',
        'end': '2026-11-11T10:00:00Z',
        'place': 'Ward North',
        'label': 'Evening cover',
        'overtime': True,
    }
    assert duties[1] == {
        'id': 'duty-2',
        'start': '2026-11-12T06:00:00Z',
        'end': '2026-11-12T10:00:00Z',
        'place': 'Clinic A · Main wing',
        'label': 'Morning clinic',
        'team_lead': True,
    }
    assert got['readBack']['synced_at'] == '2026-11-10T09:00:00.000Z'
    assert got['readBack']['expires_at'] == '2026-11-10T21:00:00.000Z'


def test_expiry_ttl_zero_shortening_and_account_switch_purge(client_modules):
    mod_url = json.dumps((client_modules / 'offline_duties.js').as_uri())
    mem_url = json.dumps((client_modules / 'account_memory.js').as_uri())
    script = FORM_HARNESS + STORAGE_SHIM + f"""
const m = await import({mod_url});
const mem = await import({mem_url});
const base = Date.parse('2026-11-10T09:00:00Z');
const mkMe = (extra = {{}}) => ({{
  identity_id: 'id-1',
  display_name: 'Staff 01 (test)',
  roles: ['staff'],
  person_id: 'person-1',
  staff_swap_access: true,
  organisation: {{id: 'org-1', revision: 1, name: 'Org (test)', timezone: 'UTC', week_start: 0}},
  department: {{id: 'dept-1', revision: 1, name: 'Dept A', offline_duties_ttl_hours: 6}},
  environment: 'test',
  deployment: 'test',
  production_qualified: false,
  version: '0.0.0',
  release: '0.0.0',
  catalogue_version: 2,
  ...extra,
}});
const duty = {{
  id: 'd1', person_id: 'person-1', kind: 'duty', state: 'published',
  start: '2026-11-11T08:00:00Z', end: '2026-11-11T12:00:00Z', label: 'Day', location_name: 'Clinic A',
}};

account('id-1');
// 1. Valid before TTL, rejected & removed past TTL.
m.saveOfflineDuties(mkMe(), [duty], base);
const beforeExpiry = m.readOfflineDuties(base + 5 * 3_600_000) !== null;
const afterExpiry = m.readOfflineDuties(base + 6 * 3_600_000);
const keyAfterExpiry = localStorage.getItem(m.OFFLINE_DUTIES_KEY);

// 2. TTL=0 disables saving and clears any existing copy.
m.saveOfflineDuties(mkMe(), [duty], base);
const savedWhenZero = m.saveOfflineDuties(mkMe({{department: {{id: 'dept-1', revision: 2, name: 'Dept A', offline_duties_ttl_hours: 0}}}}), [duty], base);
const keyAfterZero = localStorage.getItem(m.OFFLINE_DUTIES_KEY);

// 3. Tightening TTL via reconcileOfflineDuties clamps expires_at (or clears if already past new ceiling).
m.saveOfflineDuties(mkMe({{department: {{id: 'dept-1', revision: 1, name: 'Dept A', offline_duties_ttl_hours: 24}}}}), [duty], base);
m.reconcileOfflineDuties(mkMe({{department: {{id: 'dept-1', revision: 2, name: 'Dept A', offline_duties_ttl_hours: 2}}}}), base + 3_600_000);
const tightenedExpires = JSON.parse(localStorage.getItem(m.OFFLINE_DUTIES_KEY)).expires_at;
m.reconcileOfflineDuties(mkMe({{department: {{id: 'dept-1', revision: 3, name: 'Dept A', offline_duties_ttl_hours: 1}}}}), base + 3_600_000 + 1000);
const keyAfterTightenedExpiry = localStorage.getItem(m.OFFLINE_DUTIES_KEY);

// 4. Tenant/department mismatch via reconcileOfflineDuties clears immediately.
m.saveOfflineDuties(mkMe(), [duty], base);
m.reconcileOfflineDuties(mkMe({{department: {{id: 'dept-2', revision: 1, name: 'Dept B', offline_duties_ttl_hours: 24}}}}), base + 1000);
const keyAfterDeptSwitch = localStorage.getItem(m.OFFLINE_DUTIES_KEY);

// Invalidation when access is lost, the organisation changes, or the signed-in device no longer matches.
const purges = [];
for (const change of [{{person_id:null}}, {{organisation:{{id:'org-2'}}}}, {{department:{{id:'dept-1'}}}}]) {{
  m.saveOfflineDuties(mkMe(), [duty], base);
  m.reconcileOfflineDuties(mkMe(change), base);
  purges.push(localStorage.getItem(m.OFFLINE_DUTIES_KEY));
}}
m.saveOfflineDuties(mkMe(), [duty], base);
account('id-2');
purges.push(m.readOfflineDuties(base));
account('id-1');
m.saveOfflineDuties(mkMe(), [duty], base);
document.cookie = '';
purges.push(m.readOfflineDuties(base));
document.cookie = 'rota_csrf=synthetic';

// 5. Account switch via rememberAccount() / forgetDeviceMemory() clears the offline copy.
mem.rememberAccount('id-1', 'Staff 01 (test)', 'staff1');
m.saveOfflineDuties(mkMe(), [duty], base);
mem.rememberAccount('id-2', 'Staff 02 (test)', 'staff2');
const keyAfterAccountSwitch = localStorage.getItem(m.OFFLINE_DUTIES_KEY);

// 6. Malformed JSON is rejected and removed.
localStorage.setItem(m.OFFLINE_DUTIES_KEY, '{{broken');
const malformedRead = m.readOfflineDuties(base);
const keyAfterMalformed = localStorage.getItem(m.OFFLINE_DUTIES_KEY);

console.log(JSON.stringify({{
  beforeExpiry, afterExpiry, keyAfterExpiry,
  savedWhenZero, keyAfterZero,
  tightenedExpires, keyAfterTightenedExpiry,
  keyAfterDeptSwitch, keyAfterAccountSwitch, purges,
  malformedRead, keyAfterMalformed,
}}));
"""
    got = _run_node(script)
    assert got == {
        'beforeExpiry': True,
        'afterExpiry': None,
        'keyAfterExpiry': None,
        'savedWhenZero': None,
        'keyAfterZero': None,
        'tightenedExpires': '2026-11-10T11:00:00.000Z',
        'keyAfterTightenedExpiry': None,
        'purges': [None] * 5,
        'keyAfterDeptSwitch': None,
        'keyAfterAccountSwitch': None,
        'malformedRead': None,
        'keyAfterMalformed': None,
    }


def _storage_scenario(client_modules, scenario):
    mod_url = json.dumps((client_modules / 'offline_duties.js').as_uri())
    return _run_node(FORM_HARNESS + STORAGE_SHIM + f"const url = {mod_url};" + """
const m = await import(url);
const key = m.OFFLINE_DUTIES_KEY;
const me = {identity_id:'id', person_id:'p', organisation:{id:'org'},
            department:{id:'dept', offline_duties_ttl_hours:6}};
const disabled = {...me, department:{...me.department, offline_duties_ttl_hours:0}};
const duty = {id:'old', person_id:'p', kind:'duty', state:'published',
              start:'2026-11-10T10:00:00Z', end:'2026-11-10T12:00:00Z'};
account(me.identity_id);
const working = {...storageApi};
const deny = () => { throw new Error('storage denied'); };
async function saveInOtherTab(id) {
  const originalSession = session;
  session = new Map();
  const tab = await import(url + '?writer-' + id);
  const saved = tab.saveOfflineDuties(me, [{...duty, id}]);
  session = originalSession;
  return saved;
}
""" + scenario)


def test_failed_clear_blocks_stale_fallback_across_recovery_and_same_tab_reload(client_modules):
    got = _storage_scenario(client_modules, """
function disableDuringOutage() {
  m.saveOfflineDuties(me, [duty]);
  const before = m.offlineDutiesGeneration();
  Object.assign(storageApi, {getItem:deny, removeItem:deny, setItem:deny});
  m.reconcileOfflineDuties(disabled);
  Object.assign(storageApi, working);
  return [JSON.parse(store.get(key)).duties[0].id, m.offlineDutiesGeneration() > before, expire === null];
}
const blocked = disableDuringOutage();
const reload = await import(url + '?reload');
const readSession = sessionStorage.getItem;
sessionStorage.getItem = deny;
const unreadable = reload.readOfflineDuties();
sessionStorage.getItem = readSession;
const afterReload = reload.readOfflineDuties();
const purged = !store.has(key);

// No persistence at all. A failed replacement or a delayed event cannot unblock the old copy.
const writeSession = sessionStorage.setItem;
sessionStorage.setItem = deny;
disableDuringOutage();
storageApi.removeItem = storageApi.setItem = deny;
const failedSave = m.saveOfflineDuties(me, [{...duty, id:'failed'}]);
window.dispatchEvent(Object.assign(new Event('storage'), {key, newValue:store.get(key)}));
const whileReadOnly = m.readOfflineDuties();
Object.assign(storageApi, working);
sessionStorage.setItem = writeSession;
const recovered = m.readOfflineDuties();
const purgedOnRecovery = !store.has(key);

// Successful saves, including a newer sync from another tab, must still work.
disableDuringOutage();
m.saveOfflineDuties(me, [{...duty, id:'local'}]);
const local = (await import(url + '?fresh')).readOfflineDuties()?.duties[0].id;
// Readable storage identifies the copy that failed to clear, so a subsequent save is distinct.
storageApi.removeItem = storageApi.setItem = deny;
m.reconcileOfflineDuties(disabled);
Object.assign(storageApi, working);
now++;
await saveInOtherTab('other');
window.dispatchEvent(Object.assign(new Event('storage'), {key, newValue:store.get(key)}));
const remote = m.readOfflineDuties()?.duties[0].id;
storageApi.removeItem = deny;
m.clearOfflineDuties();
const erased = !store.get(key);
console.log(JSON.stringify({blocked, unreadable, afterReload, purged, failedSave, whileReadOnly, recovered,
                            purgedOnRecovery, local, remote, erased}));
""")
    assert got == {
        'blocked': ['old', True, True],
        'unreadable': None, 'afterReload': None, 'purged': True,
        'failedSave': None, 'whileReadOnly': None, 'recovered': None, 'purgedOnRecovery': True,
        'local': 'local', 'remote': 'other', 'erased': True,
    }


def test_unreadable_clear_blocks_unannounced_other_tab_save_live_and_after_reload(client_modules):
    got = _storage_scenario(client_modules, """
const results = {};
const switched = {...me, department:{...me.department, id:'other'}};
for (const [policy, current] of Object.entries({disabled, switched})) {
  for (const mode of ['live', 'reload']) {
    const name = policy + '-' + mode;
    const first = m.saveOfflineDuties(me, [duty]);
    const second = await saveInOtherTab(name);
    const event = Object.assign(new Event('storage'), {key, newValue:store.get(key)});
    Object.assign(storageApi, {getItem:deny, removeItem:deny, setItem:deny});
    m.reconcileOfflineDuties(current);
    Object.assign(storageApi, working);
    const marker = [...session.values()];
    // The other tab's change notification arrives only after the failed clear.
    window.dispatchEvent(event);
    const reader = mode === 'live' ? m : await import(url + '?' + name);
    results[name] = [first.snapshot_id !== second.snapshot_id, JSON.parse(store.get(key)).duties[0].id,
                     marker, reader.readOfflineDuties()?.duties[0].id, store.has(key)];
  }
}
console.log(JSON.stringify(results));
""")
    assert got == {
        name: [True, name, ['*'], None, False]
        for name in ('disabled-live', 'disabled-reload', 'switched-live', 'switched-reload')
    }


def test_failed_clear_survives_clock_rewind_and_accepts_independent_saves(client_modules):
    got = _storage_scenario(client_modules, """
const base = now;
const results = {};
for (const mode of ['live', 'reload', 'repeat', 'earlier', 'equal']) {
  now = base;
  m.saveOfflineDuties(me, [duty]);
  storageApi.removeItem = storageApi.setItem = deny;
  if (mode !== 'repeat') now -= 60_000;
  m.reconcileOfflineDuties(disabled);
  const reader = mode === 'live' ? m : await import(url + '?' + mode);
  if (mode === 'repeat') {
    now -= 60_000;
    reader.reconcileOfflineDuties(disabled);
  }
  Object.assign(storageApi, working);
  if (mode === 'earlier' || mode === 'equal') {
    if (mode === 'earlier') now -= 60_000;
    await saveInOtherTab(mode);
  }
  now = base + 1000;
  results[mode] = [reader.readOfflineDuties()?.duties[0].id, store.has(key)];
}
console.log(JSON.stringify(results));
""")
    assert got == {
        'live': [None, False], 'reload': [None, False], 'repeat': [None, False],
        'earlier': ['earlier', True], 'equal': ['equal', True],
    }


def test_reconcile_enforces_scope_and_ttl_when_session_marker_cannot_be_read(client_modules):
    got = _storage_scenario(client_modules, """
const results = {};
const readSession = sessionStorage.getItem;
for (const mode of ['switch', 'shorten', 'healthy', 'malformed', 'pending']) {
  session.clear();
  m.saveOfflineDuties(me, [duty]);
  const reader = await import(url + '?' + mode);
  if (mode === 'malformed') session.set(key + '.cleared-through', 'bad');
  if (mode === 'pending') {
    storageApi.removeItem = storageApi.setItem = deny;
    m.reconcileOfflineDuties(disabled);
    Object.assign(storageApi, working);
  }
  if (mode !== 'malformed') sessionStorage.getItem = deny;
  const department = {...me.department, offline_duties_ttl_hours:mode === 'healthy' ? 6 : 1};
  if (mode === 'switch' || mode === 'malformed') department.id = 'other';
  reader.reconcileOfflineDuties({...me, department});
  const during = reader.readOfflineDuties();
  sessionStorage.getItem = readSession;
  const early = reader.readOfflineDuties(now + 1000);
  const later = (await import(url + '?later-' + mode)).readOfflineDuties(now + 2 * 3_600_000);
  results[mode] = [during, early?.expires_at, later?.duties[0].id, store.has(key)];
}
console.log(JSON.stringify(results));
""")
    assert got == {
        'switch': [None, None, None, False],
        'shorten': [None, '2026-11-10T10:00:00.000Z', None, False],
        'healthy': [None, '2026-11-10T15:00:00.000Z', 'old', True],
        'malformed': [None, None, None, False],
        'pending': [None, None, None, False],
    }


def test_pending_clear_holds_no_account_data_and_never_blocks_the_next_accounts_own_save(client_modules):
    """The marker is the tab's and outlives a sign-out: it may hide a copy, but never shows one to another account."""
    got = _storage_scenario(client_modules, """
const next = {...me, identity_id:'id2', person_id:'p2', organisation:{id:'org2'},
              department:{...me.department, id:'dept2'}};
const nextDuty = {...duty, id:'next', person_id:'p2'};
const results = {};
for (const mode of ['identified', 'unreadable']) {
  account(me.identity_id);
  const saved = m.saveOfflineDuties(me, [duty]);
  Object.assign(storageApi, {removeItem:deny, setItem:deny, ...(mode === 'unreadable' ? {getItem:deny} : {})});
  m.clearOfflineDuties();
  Object.assign(storageApi, working);
  const marker = [...session.values()];
  const opaque = marker.length === 1 && marker[0] === (mode === 'identified' ? saved.snapshot_id : '*');
  account(next.identity_id);
  const leaked = (await import(url + '?next-' + mode)).readOfflineDuties();
  m.saveOfflineDuties(next, [nextDuty]);
  const own = (await import(url + '?own-' + mode)).readOfflineDuties()?.duties[0].id;
  results[mode] = [opaque, leaked, own, session.size];
}
console.log(JSON.stringify(results));
""")
    assert got == {mode: [True, None, 'next', 0] for mode in ('identified', 'unreadable')}


def test_pruning_does_not_create_a_replacement_and_unidentified_copies_fail_closed(client_modules):
    got = _storage_scenario(client_modules, """
const base = now;
const short = {...duty, id:'short', start:'2026-11-10T08:00:00Z', end:'2026-11-10T09:10:00Z'};
const saved = m.saveOfflineDuties(me, [short, duty]);
storageApi.removeItem = storageApi.setItem = deny;
m.reconcileOfflineDuties(disabled);
Object.assign(storageApi, working);
const originalSession = session;
session = new Map();
const tab = await import(url + '?prune');
const pruned = tab.readOfflineDuties(base + 600_000);
session = originalSession;
const marker = [...session.values()];
const reload = await import(url + '?after-prune');
const afterPrune = reload.readOfflineDuties(base + 600_000);

const legacy = {...saved};
delete legacy.snapshot_id;
localStorage.setItem(key, JSON.stringify(legacy));
const compatible = reload.readOfflineDuties()?.duties[0].id;
storageApi.removeItem = storageApi.setItem = deny;
reload.clearOfflineDuties();
Object.assign(storageApi, working);
const afterLegacy = (await import(url + '?legacy')).readOfflineDuties();

m.saveOfflineDuties(me, [duty]);
const unseen = await import(url + '?unseen');
Object.assign(storageApi, {getItem:deny, removeItem:deny, setItem:deny});
unseen.reconcileOfflineDuties({...me, department:{...me.department, id:'other'}});
Object.assign(storageApi, working);
const afterUnknown = (await import(url + '?recovered')).readOfflineDuties();
console.log(JSON.stringify({
  onlyId:!!saved.snapshot_id && marker.length === 1 && marker[0] === saved.snapshot_id,
  pruned:pruned.duties.map(d => d.id), sameId:pruned.snapshot_id === saved.snapshot_id,
  afterPrune, compatible, afterLegacy, afterUnknown, erased:!store.has(key),
}));
""")
    assert got == {
        'onlyId': True, 'pruned': ['old'], 'sameId': True, 'afterPrune': None,
        'compatible': 'short', 'afterLegacy': None, 'afterUnknown': None, 'erased': True,
    }


def test_offline_restart_screen_renders_duties_sync_time_clear_and_retry(client_modules):
    app_source = (client_modules / 'app.js').read_text(encoding='utf-8')
    boot_failure_js = cut(app_source, r'\n(function bootFailure\(.*?\n\})\n')
    api_url = json.dumps((client_modules / 'api.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    off_url = json.dumps((client_modules / 'offline_duties.js').as_uri())
    brand_url = json.dumps((client_modules / 'brand.js').as_uri())

    script = FORM_HARNESS + STORAGE_SHIM + f"""
const api = await import({api_url});
const dom = await import({dom_url});
const off = await import({off_url});
const {{ApiError}} = api;
const {{el, button, note, brandShort}} = dom;
const {{brandLogo}} = await import({brand_url});
const {{clearOfflineDuties, isOfflineReachFailure, offlineDutiesScreen, readOfflineDuties, saveOfflineDuties}} = off;

const titles = [];
const documentTitle = t => titles.push(t);
const signedOutSince = () => false;
const signOut = () => {{}};

{boot_failure_js}

const nowMs = Date.parse('2026-11-10T09:15:00Z');
const me = {{
  identity_id: 'id-1',
  display_name: 'Staff 01 (test)',
  roles: ['staff'],
  person_id: 'person-1',
  staff_swap_access: true,
  organisation: {{id: 'org-1', revision: 1, name: 'Org (test)', timezone: 'UTC', week_start: 0}},
  department: {{id: 'dept-1', revision: 1, name: 'Department A (test)', offline_duties_ttl_hours: 24}},
  environment: 'test',
  deployment: 'test',
  production_qualified: false,
  version: '0.0.0',
  release: '0.0.0',
  catalogue_version: 2,
}};
account(me.identity_id);
const future1Start = new Date(Date.now() + 2 * 3_600_000).toISOString();
const future1End = new Date(Date.now() + 6 * 3_600_000).toISOString();
const future2Start = new Date(Date.now() + 26 * 3_600_000).toISOString();
const future2End = new Date(Date.now() + 30 * 3_600_000).toISOString();
const duties = [
  {{id: 'u1', person_id: 'person-1', kind: 'duty', state: 'published', start: future1Start, end: future1End, label: 'Morning', location_name: 'Clinic A', team_lead: true}},
  {{id: 'u2', person_id: 'person-1', kind: 'duty', state: 'published', start: future2Start, end: future2End, label: 'Afternoon', location_name: 'Clinic B'}},
];
saveOfflineDuties(me, duties);

let retries = 0;
const retry = () => {{ retries++; }};
const offlineErr = new ApiError('READ_UNAVAILABLE', 'Connection lost. The server could not be reached.', 0);

// 1. Offline restart renders the saved own duties with Last synced banner and Retry connection button.
bootFailure(offlineErr, retry, true);
const renderedOffline = {{
  isOfflineView: root.children[0]?.getAttribute('data-offline-duties') === '1',
  text: root.textContent,
  title: titles.at(-1),
  focusedText: document.activeElement?.textContent,
}};

// 2. Clicking Retry connection invokes retry().
const buttons = root.querySelectorAll('button');
const retryBtn = buttons.find(b => b.textContent === 'Retry connection');
const clearBtn = buttons.find(b => b.textContent === 'Remove saved copy');
await retryBtn.dispatch('click');
const retriesAfterClick = retries;

// 3. Clicking Remove saved copy wipes localStorage and falls back to the standard start-up failure screen.
await clearBtn.dispatch('click');
const afterClear = {{
  stored: localStorage.getItem(off.OFFLINE_DUTIES_KEY),
  isOfflineView: root.children[0]?.getAttribute('data-offline-duties') === '1',
  text: root.textContent,
}};

// 4. HTTP 401/403 is NEVER treated as an offline reach failure.
const reachChecks = {{
  networkOffline: isOfflineReachFailure(offlineErr),
  http401: isOfflineReachFailure(new ApiError('NOT_SIGNED_IN', 'Sign in', 401)),
  http403: isOfflineReachFailure(new ApiError('FORBIDDEN', 'Forbidden', 403)),
  http500: isOfflineReachFailure(new ApiError('SERVER_ERROR', 'Error', 500)),
}};

// 5. Deterministic formatSyncedAt check for same-day vs prior-day.
const sameDay = off.formatSyncedAt('2026-11-10T07:30:00Z', 'UTC', nowMs);
const otherDay = off.formatSyncedAt('2026-11-09T21:45:00Z', 'UTC', nowMs);

// Storage refused the department's clear. A later failed connection must not restore the copy.
saveOfflineDuties(me, duties);
const working = {{...storageApi}};
storageApi.removeItem = storageApi.setItem = () => {{ throw new Error('read only'); }};
off.reconcileOfflineDuties({{...me, department:{{...me.department, offline_duties_ttl_hours:0}}}});
Object.assign(storageApi, working);
bootFailure(offlineErr, retry, true);
const stayedCleared = root.textContent.includes('can’t be reached') && !root.textContent.includes('Clinic A');

// A tab already showing the offline copy must forget it at expiry and on removal from another tab.
saveOfflineDuties(me, duties);
bootFailure(offlineErr, retry, true);
localStorage.removeItem(off.OFFLINE_DUTIES_KEY);
window.dispatchEvent(Object.assign(new Event('storage'), {{key:off.OFFLINE_DUTIES_KEY}}));
const removed = !root.textContent.includes('Clinic A');
saveOfflineDuties(me, duties);
bootFailure(offlineErr, retry, true);
now += 24 * 3_600_000;
expire();
const expired = !root.textContent.includes('Clinic A') && localStorage.getItem(off.OFFLINE_DUTIES_KEY) === null;
console.log(JSON.stringify({{renderedOffline, retriesAfterClick, afterClear, reachChecks, sameDay, otherDay, stayedCleared, removed, expired}}));
"""
    got = _run_node(script)
    assert got['stayedCleared']
    assert got['removed'] and got['expired']
    assert got['renderedOffline']['isOfflineView'] is True
    assert 'My upcoming duties' in got['renderedOffline']['text']
    assert 'Offline · Last synced ' in got['renderedOffline']['text']
    assert 'Clinic A' in got['renderedOffline']['text']
    assert 'Clinic B' in got['renderedOffline']['text']
    assert 'Offer swap' not in got['renderedOffline']['text']
    assert got['renderedOffline']['title'] == 'Offline duties'
    assert got['renderedOffline']['focusedText'] == 'Retry connection'
    assert got['retriesAfterClick'] == 1
    assert got['afterClear']['stored'] is None
    assert got['afterClear']['isOfflineView'] is False
    assert 'can’t be reached' in got['afterClear']['text']
    assert got['reachChecks'] == {'networkOffline': True, 'http401': False, 'http403': False, 'http500': False}
    assert got['sameDay'] == 'today at 07:30'
    assert got['otherDay'] == 'Mon 9 Nov at 21:45'


def test_app_wires_purge_on_sign_out_access_loss_and_keeps_service_worker_api_network_only():
    src = APP_TS.read_text(encoding='utf-8')
    # signOut purges offline duties before calling logout()
    sign_out_body = re.search(r"async function signOut\(tellTabs=true,why=''\)\{(.*?)\n\}\n", src, re.S).group(1)
    assert -1 < sign_out_body.index('clearOfflineDuties()') < sign_out_body.index('logout()')
    # boot() purges offline duties on 401/403 before showing login
    boot_body = re.search(r'async function boot\(card\?:HTMLElement\|null,shown\?:HTMLElement\|null\)\{(.*?)\n\}\n', src, re.S).group(1)
    refused = boot_body.split('if(e instanceof ApiError&&[401,403].includes(e.status)){', 1)[1]
    assert refused.startswith('clearOfflineDuties();') and 'await showLogin(' in refused.split('}', 1)[0]
    # session-expired listener purges offline duties
    assert "window.addEventListener('session-expired',()=>{clearOfflineDuties();" in src
    # applyDisplay reconciles stored copy against active account, department, and TTL
    assert 'reconcileOfflineDuties(me);' in src
    # Service worker never caches /api responses
    sw = SW_JS.read_text(encoding='utf-8')
    assert '/api, /auth' in sw and '!FILES.includes(url.pathname)' in sw
