"""Compiled client tests in Node for shared person-link display names across all five surfaces."""
import json
import re
import subprocess
from pathlib import Path

from .test_client_toast_save import FAKE_DOM


def _node(script):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def _cut(source, pattern):
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times'
    return found[0]


EXTRA_DOM = FAKE_DOM + """
document.createDocumentFragment = () => new N('fragment');
for (const k of ['HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLFormElement', 'HTMLFieldSetElement'])
  globalThis[k] ??= class { checkValidity() { return true; } };
"""


def test_person_ref_links_permitted_people_and_keeps_unlinked_plain(client_modules):
    script = EXTRA_DOM + f"""
const pl = await import({json.dumps((client_modules / 'person_label.js').as_uri())});
pl.useNames({{
  person: id => id === 'p1' ? {{ id: 'p1', revision: 1, display_name: 'Dr Keiko Al Cooper' }} : undefined,
  label: () => ({{ parts: ['short'] }}),
}});
const opened = [], navigated = [];
pl.onPersonOpen((id, label) => opened.push([id, label]));

const linked = pl.personRef('p1', 'Dr Keiko Al Cooper', p => navigated.push(p));
linked.click();
const fullLinked = pl.personRef('p1', 'Dr Keiko Al Cooper', p => navigated.push(p), {{ full: true, strong: true }});
const strongBtn = fullLinked.querySelectorAll('.person-link')[0];
strongBtn.click();
const unlinked = pl.personRef(null, 'The upgrade', p => navigated.push(p), {{ strong: true }});
const missing = pl.personRef(null, '', p => navigated.push(p), {{ missing: 'Someone' }});

console.log(JSON.stringify({{
  linkedClass: linked.className,
  linkedText: linked.textContent,
  linkedAria: linked.attrs['aria-label'],
  linkedTip: linked.dataset.tip,
  strongTag: fullLinked.tagName.toLowerCase(),
  strongText: strongBtn.textContent,
  unlinkedTag: unlinked.tagName.toLowerCase(),
  unlinkedLinks: unlinked.querySelectorAll('.person-link').length,
  unlinkedText: unlinked.textContent,
  missingText: missing.textContent,
  opened,
  navigated,
}}));
"""
    got = _node(script)
    assert 'person-link' in got['linkedClass']
    assert got['linkedText'] == 'Dr K. Al Cooper'
    assert got['linkedAria'] == 'Dr K. Al Cooper, Dr Keiko Al Cooper'
    assert got['linkedTip'] == 'Dr Keiko Al Cooper'
    assert got['strongTag'] == 'strong' and got['strongText'] == 'Dr Keiko Al Cooper'
    assert got['unlinkedTag'] == 'strong' and got['unlinkedLinks'] == 0 and got['unlinkedText'] == 'The upgrade'
    assert got['missingText'] == 'Someone'
    assert got['opened'] == [['p1', 'Dr Keiko Al Cooper'], ['p1', 'Dr Keiko Al Cooper']]
    assert got['navigated'] == []


def test_home_duty_chip_keeps_the_full_name_in_reading_order_and_opens_the_person(client_modules):
    source = (client_modules / 'home.js').read_text(encoding='utf-8')
    chip = _cut(source, r'\n(function personChip\(.*?\n\})\n')
    got = _node(EXTRA_DOM + f"""
const {{el}} = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const {{personRef, nameText, useNames, onPersonOpen}} = await import({json.dumps((client_modules / 'person_label.js').as_uri())});
{chip}
const opened=[];
onPersonOpen((id,name)=>opened.push([id,name]));
const draw=parts=>{{
  useNames({{label:()=>({{parts}})}});
  const link=personChip('p1','Staff 02(test)',{{}},{{}},'Duty',()=>{{}}).querySelector('.person-link');
  link.click();
  return [link.querySelector('bdi').textContent,link.querySelector('.sr-only')?.textContent,link.dataset.tip];
}};
console.log(JSON.stringify([draw(['short']),draw(['full']),opened]));
""")
    assert got == [
        ['S. 02(test)', ', Staff 02(test)', 'Staff 02(test) · Duty'],
        ['Staff 02(test)', None, 'Staff 02(test) · Duty'],
        [['p1', 'Staff 02(test)'], ['p1', 'Staff 02(test)']],
    ]


def test_home_needs_and_recent_changes_use_shared_person_links(client_modules):
    home_js = (client_modules / 'home.js').read_text(encoding='utf-8')
    recent_fn = _cut(home_js, r'\n(function recentChanges\(.*?\n\})\n')
    script = EXTRA_DOM + f"""
const home = await import({json.dumps((client_modules / 'home.js').as_uri())});
const pl = await import({json.dumps((client_modules / 'person_label.js').as_uri())});
const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const {{ el, button, badge, formatDate, formatTime }} = dom;
const {{ personRef }} = pl;
const link = (label, go, attrs = {{}}) => button(label, go, '', {{ class: 'link-button', ...attrs }});
{recent_fn}

const opened = [];
pl.onPersonOpen((id, label) => opened.push([id, label]));
const ctx = {{
  me: {{ organisation: {{ timezone: 'UTC' }}, person_id: 'p0', roles: ['coordinator', 'approver'] }},
  catalogues: {{ people: [{{ id: 'p1', display_name: 'Staff 01(test)' }}, {{ id: 'p2', display_name: 'Staff 02(test)' }}] }},
  navigate: () => {{}},
  setWorkspace: () => {{}},
  permits: () => true,
}};
const needs = home.needsOf(ctx, {{}}, {{
  attention: [
    {{ key: 'rules', count: 1, sample: [{{ name: 'Min rest', by: 'Staff 01(test)', by_person_id: 'p1' }}] }},
    {{ key: 'returned', count: 1, sample: [{{ rota_id: 'w1', rota_name: 'October', by: 'Staff 02(test)', by_person_id: 'p2', reason: 'Fix gap' }}] }},
    {{ key: 'requests', count: 1, sample: [{{ person: 'Staff 01(test)', person_id: 'p1', kind: 'leave', start: '2026-10-10T00:00:00Z', end: '2026-10-11T00:00:00Z' }}] }},
    {{ key: 'swaps_to_apply', count: 1, sample: [{{ proposer: 'Staff 01(test)', proposer_id: 'p1', recipient: 'Staff 02(test)', recipient_id: 'p2', start: '2026-10-12T08:00:00Z', end: '2026-10-12T12:00:00Z' }}] }},
    {{ key: 'scheduling_facts', count: 1, sample: [{{ id: 'f1', title: 'Workload cap', kind: 'workload', person_id: 'p1', person_name: 'Staff 01(test)', proposer_person_id: 'p2', proposer_name: 'Staff 02(test)', numbers: {{}}, weekdays: [] }}] }},
  ],
  rotas: 1,
  my_requests: [],
  recent_changes: [],
}});

const needLinks = {{}};
for (const row of needs) {{
  const box = el('div', {{}}, ...(row.renderContext ? row.renderContext() : [row.context]));
  const buttons = box.querySelectorAll('.person-link');
  for (const b of buttons) b.click();
  needLinks[row.key] = buttons.map(b => b.textContent);
}}

const hooks = {{ auditWords: () => ({{ chip: 'Rules', verb: 'proposed', what: 'a rule', colour: 'info' }}) }};
const recentNode = recentChanges([
  {{ action: 'policy.create', actor_display_name: 'Staff 01(test)', actor_person_id: 'p1', created_at: '2026-10-04T09:00:00Z', count: 1 }},
  {{ action: 'role.grant', actor_display_name: 'The upgrade', actor_person_id: null, created_at: '2026-10-04T08:00:00Z', count: 1 }},
], hooks, 'UTC', ctx);
const recentLinks = recentNode.querySelectorAll('.person-link');
recentLinks.forEach(b => b.click());

console.log(JSON.stringify({{
  needLinks,
  recentLinkTexts: recentLinks.map(b => b.textContent),
  recentText: recentNode.textContent,
  opened,
}}));
"""
    got = _node(script)
    assert got['needLinks'] == {
        'rules': ['Staff 01(test)'],
        'returned': ['Staff 02(test)'],
        'requests': ['Staff 01(test)'],
        'swaps_to_apply': ['Staff 01(test)', 'Staff 02(test)'],
        'scheduling_facts': ['Staff 01(test)', 'Staff 02(test)'],
    }
    assert got['recentLinkTexts'] == ['Staff 01(test)']
    assert 'The upgrade' in got['recentText']
    assert ['p1', 'Staff 01(test)'] in got['opened']
    assert ['p2', 'Staff 02(test)'] in got['opened']


def test_audit_feed_links_linked_actors_and_keeps_unlinked_plain(client_modules):
    app_js = (client_modules / 'app.js').read_text(encoding='utf-8')
    words = _cut(app_js, r'\n(const AUDIT_NOUN = .*?\nfunction auditWords\(.*?\n\})\n')
    feed = _cut(app_js, r'\n(function auditFeed\(.*?\n\})\n')
    script = EXTRA_DOM + f"""
const {{ AUDIT_ACTION_CATALOGUE }} = await import({json.dumps((client_modules / 'generated.js').as_uri())});
const {{ aOrAn, el, isolate, badge }} = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const pl = await import({json.dumps((client_modules / 'person_label.js').as_uri())});
const {{ personName, personRef }} = pl;
const opened = [];
pl.onPersonOpen((id, label) => opened.push([id, label]));
const zone = () => 'UTC', toLocal = v => v, formatTime = v => v.slice(11, 16);
const rovingList = () => {{}}, iconButton = () => el('button', {{}}), navigate = () => {{}};
const auditReference = () => '';
{words}
{feed}
const frag = auditFeed([
  {{ kind: 'policy', action: 'policy.activate', target_label: 'Rest limit v2', actor_id: 'i1',
     actor_display_name: 'Staff 01(test)', actor_person_id: 'p1', created_at: '2028-01-03T10:10:00Z', detail: {{}} }},
  {{ kind: 'role', action: 'role.grant', target_label: null, actor_id: 'i2',
     actor_display_name: 'The upgrade', actor_person_id: null, created_at: '2028-01-03T10:05:00Z', detail: {{ source: 'migration' }} }},
  {{ kind: 'account', action: 'account.invite_accepted', actor_id: 'i1', target_id: 'i1', target_label: 'Staff · Demo',
     actor_display_name: 'Staff 01(test)', actor_person_id: 'p1', created_at: '2028-01-03T10:00:00Z', detail: {{}} }},
]);
const rows = frag.children.filter(c => c.className === 'audit-row');
const firstLinks = rows[0].querySelectorAll('.person-link');
const secondLinks = rows[1].querySelectorAll('.person-link');
firstLinks.forEach(b => b.click());
console.log(JSON.stringify({{
  firstLinks: firstLinks.map(b => b.textContent),
  secondLinks: secondLinks.map(b => b.textContent),
  secondText: rows[1].children[2].textContent,
  accepted: rows[2].querySelector('.audit-text').textContent,
  acceptedLink: rows[2].querySelector('.person-link').textContent,
  opened,
}}));
"""
    got = _node(script)
    assert got['firstLinks'] == ['Staff 01(test)']
    assert got['secondLinks'] == []
    assert 'The upgrade' in got['secondText']
    assert got['accepted'] == 'Staff 01(test) accepted their invitation'
    assert got['acceptedLink'] == 'Staff 01(test)'
    assert got['opened'] == [['p1', 'Staff 01(test)']]


def test_feedback_and_requests_render_linked_display_names(client_modules):
    fb_src = (client_modules / 'feedback.js').read_text(encoding='utf-8')
    req_src = (client_modules / 'requests.js').read_text(encoding='utf-8')
    assert 'personRef' in fb_src, 'feedback.ts must render reporters through shared personRef/personLink'
    assert 'reporter_display_name' in fb_src, 'feedback.ts must prefer reporter_display_name over raw account name'
    assert 'personRef' in req_src, 'requests.ts must render history actors and proposers through shared personRef/personLink'
    assert 'actor_person_id' in req_src, 'requests.ts must link history actors via actor_person_id'
    assert 'proposer_person_id' in req_src, 'requests.ts must link scheduling fact proposers via proposer_person_id'

    # Verify compiled DOM rendering on both feedback.js and requests.js helpers.
    script = EXTRA_DOM + f"""
const fb = await import({json.dumps((client_modules / 'feedback.js').as_uri())});
const req = await import({json.dumps((client_modules / 'requests.js').as_uri())});
const pl = await import({json.dumps((client_modules / 'person_label.js').as_uri())});
const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const opened = [];
pl.onPersonOpen((id, label) => opened.push([id, label]));
const ctx = {{ me: {{ organisation: {{ timezone: 'UTC' }} }}, catalogues: {{}}, navigate: () => {{}} }};

const linked = fb.feedbackReporterNode({{ reporter_person_id: 'p1', reporter_display_name: 'Staff 01(test)', reporter_name: 'raw_staff_handle' }}, true);
linked.click();
const unlinked = fb.feedbackReporterNode({{ reporter_person_id: null, reporter_display_name: 'Admin · Demo', reporter_name: 'Admin · Demo' }}, true);

const factDetail = req.requestDetailNode({{
  source: 'scheduling_fact', kind: 'workload', proposer_person_id: 'p2', proposer_name: 'Staff 02(test)',
  numbers: {{}}, weekdays: [],
}}, 'UTC', ctx, true);
const factBox = dom.el('div', {{}}, ...(Array.isArray(factDetail) ? factDetail : [factDetail]));
const factLinks = factBox.querySelectorAll('.person-link');
factLinks.forEach(b => b.click());

const histLinked = req.requestHistoryActorNode({{ actor: 'Staff 01(test)', actor_person_id: 'p1' }}, ctx);
histLinked.click();
const histUnlinked = req.requestHistoryActorNode({{ actor: 'Approver · Demo', actor_person_id: null }}, ctx);

console.log(JSON.stringify({{
  linkedClass: linked.className,
  linkedText: linked.textContent,
  unlinkedLinks: unlinked.querySelectorAll('.person-link').length,
  unlinkedText: unlinked.textContent,
  factLinkTexts: factLinks.map(b => b.textContent),
  factText: factBox.textContent,
  histLinkedClass: histLinked.className,
  histLinkedText: histLinked.textContent,
  histUnlinkedLinks: histUnlinked.querySelectorAll('.person-link').length,
  histUnlinkedText: histUnlinked.textContent,
  opened,
}}));
"""
    got = _node(script)
    assert 'person-link' in got['linkedClass']
    assert got['linkedText'] == 'Staff 01(test)'
    assert got['unlinkedLinks'] == 0 and got['unlinkedText'] == 'Admin · Demo'
    assert got['factLinkTexts'] == ['Staff 02(test)']
    assert 'proposed by Staff 02(test)' in got['factText']
    assert 'person-link' in got['histLinkedClass'] and got['histLinkedText'] == 'Staff 01(test)'
    assert got['histUnlinkedLinks'] == 0 and got['histUnlinkedText'] == 'Approver · Demo'
    assert got['opened'] == [['p1', 'Staff 01(test)'], ['p2', 'Staff 02(test)'], ['p1', 'Staff 01(test)']]
