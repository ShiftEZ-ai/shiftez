"""A rule line's change in words (Propose, History): a changed who reads in full beside a number change, from the real
compiled rule_catalogue.ts in Node (logic only, no DOM)."""
import json
import subprocess



def words(client_modules, was, now, entry=None):
    script = (f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "const names={label:(f,v)=>v,tag:()=>undefined},e=i.entry;"
              "console.log(JSON.stringify(m.changeWords(e,{kind:i.was?'changed':'added',line:i.now,was:i.was},names)));")
    body = {'was': was, 'now': now, 'entry': entry or {'id': 'r', 'name': 'R'}}
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(body)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def line(people, most):
    return {'id': 'l1', 'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': people}]},
            'where': None, 'numbers': {'max': {'value': most, 'level': 'mandatory'}}}


def test_fifth_person_and_maximum_changed_together_show_the_person(client_modules):
    was, now = words(client_modules, line(list('ABCDE'), 5), line(list('ABCDF'), 6))
    assert 'E' in was and 'F' in now and 'more' not in was + now and was != now


def test_a_number_only_change_keeps_the_scope_short(client_modules):
    was, now = words(client_modules, line(list('ABCDE'), 5), line(list('ABCDE'), 6))
    more = json.loads(subprocess.run(['node', '--input-type=module', '-e', "const m=await import(" + json.dumps(
        (client_modules/'dom.js').as_uri()) + ");console.log(JSON.stringify(m.moreWords(1)));"],
        capture_output=True, text=True, check=True, timeout=15).stdout)
    # The scope stays short: four people, then the shared "and N more", never the fifth by name.
    assert was.startswith('A, B, C, D ' + more) and now.startswith('A, B, C, D ' + more) and was != now


def test_a_fair_share_supervision_line_names_its_measure_and_period(client_modules):
    entry = {'id': 'fair_share', 'name': 'Fair share', 'default_settings': {'balance_goal': {'metric': 'duties'}}}
    added = line(['Consultant'], 1) | {'numbers': {'apply': {'value': None, 'level': 'medium'}},
                                       'settings': {'balance_goal': {'metric': 'supervision', 'period': 'month'}}}
    was, now = words(client_modules, None, added, entry)
    assert was is None and 'applies to trainee sessions supervised over the calendar month' in now
    target = added | {'numbers': {'target': {'value': 1, 'level': 'high'}},
                      'settings': {'balance_goal': {'metric': 'duties', 'period': 'rolling', 'period_months': 1}}}
    _, now = words(client_modules, None, target, entry)
    assert '→ 1 duty over the last month · Advisory · high' in now


def test_saved_fair_share_never_borrows_the_new_rule_metric(client_modules):
    script = (
        f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});"
        f"const g=await import({json.dumps((client_modules/'generated_tables.js').as_uri())});"
        "const e=g.RULE_CATALOGUE_V2.find(x=>x.id==='fair_share');"
        "const target={id:'l1',numbers:{target:{value:2,level:'medium'}}};"
        "const apply={id:'l2',numbers:{apply:{value:null,level:'medium'}}};"
        "const saved=m.settingsOf({...e,rule:{definition:{rule:{lines:[target]}}}});"
        "const workload={balance_goal:{metric:'workload',aim:'workload_spread'}};"
        "const read=(line,s)=>[m.unitText(e,line,s),m.amountWords(e,line,undefined,s).text];"
        "console.log(JSON.stringify([read(target,saved),read(target,{balance_goal:{period:'month'}}),"
        "read(apply,workload),read(apply,{balance_goal:{metric:'hours',period:'rolling'}})]));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == [
        ['', 'Target 2'], ['', 'Target 2'],
        ['to workload over this rota', 'fair share applies to workload over this rota'],
        ['to hours', 'fair share applies to hours'],
    ]


def test_a_commitment_that_counts_overtime_only_says_so_beside_its_number(client_modules):
    script = (
        f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});"
        f"const g=await import({json.dumps((client_modules/'generated_tables.js').as_uri())});"
        "const e=g.RULE_CATALOGUE_V2.find(x=>x.id==='workload_limit'),only={block_quota:{overtime:'only'}},counted={block_quota:{overtime:'include'}};"
        "const line={id:'l1',numbers:{max:{value:4,level:'mandatory'}},measure:'duties',period:{kind:'calendar_month'}};"
        "console.log(JSON.stringify([m.unitText(e,line,{}),m.unitText(e,{...line,settings:only},{}),m.unitText(e,line,only),m.unitText(e,{...line,settings:counted},only)]));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == ['duties per calendar month', 'overtime duties per calendar month', 'overtime duties per calendar month', 'duties per calendar month']


def test_one_team_lead_across_concurrent_duties_says_so(client_modules):
    entry = {'id': 'team_leads', 'name': 'Team leads', 'unit': 'people', 'default_settings': {},
             'numbers': {'min': [{'kind': 'team_lead_requirement'}], 'max': [{'kind': 'team_lead_requirement'}]}}
    one = {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}}
    together = line(['UCC'], 1) | {'numbers': one, 'settings': {'team_lead_requirement': {'count_scope': 'concurrent_duties'}}}
    per_duty = together | {'settings': {'team_lead_requirement': {'count_scope': 'duty'}}}
    was, now = words(client_modules, per_duty, together, entry)
    assert '1 team lead across these duties together' in now and 'together' not in was


def test_supervision_allowed_ranks_label_and_combined_limit_summary(client_modules):
    script = (
        f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});"
        f"const g=await import({json.dumps((client_modules/'generated_tables.js').as_uri())});"
        "const by=id=>g.RULE_CATALOGUE_V2.find(e=>e.id===id);"
        "const sup=by('supervision'),fair=by('fair_share'),work=by('workload_limit');"
        "const maxOnly={id:'l1',numbers:{max:{value:2,level:'mandatory'}}};"
        "const ranksOnly={id:'l2',numbers:{apply:{value:null,level:'mandatory'}}};"
        "const both={id:'l3',numbers:{max:{value:2,level:'mandatory'},apply:{value:null,level:'mandatory'}}};"
        "const names={label:(_,v)=>v,tag:()=>undefined};"
        "console.log(JSON.stringify({"
        "labels:{sup:m.numberLabel(sup,'apply'),supLong:m.numberLabel(sup,'apply',true),"
        "fair:m.numberLabel(fair,'apply'),work:m.numberLabel(work,'apply')},"
        "amount:{maxOnly:m.amountWords(sup,maxOnly).text,ranksOnly:m.amountWords(sup,ranksOnly).text,both:m.amountWords(sup,both).text},"
        "numbers:{maxOnly:m.numbersText(maxOnly,undefined,m.appliesWord(sup)),"
        "ranksOnly:m.numbersText(ranksOnly,undefined,m.appliesWord(sup)),"
        "both:m.numbersText(both,undefined,m.appliesWord(sup))},"
        "change:m.changeWords(sup,{kind:'changed',line:both,was:maxOnly},names)"
        "}));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got['labels'] == {'sup': 'Only these ranks', 'supLong': 'Only these ranks', 'fair': 'Applies', 'work': 'No duties'}
    assert got['amount'] == {'maxOnly': 'Up to 2', 'ranksOnly': 'Only these ranks', 'both': 'Up to 2; only these ranks'}
    assert got['numbers'] == {
        'maxOnly': '≤ 2 · Mandatory',
        'ranksOnly': 'only these ranks · Mandatory',
        'both': '≤ 2; only these ranks · Mandatory',
    }
    assert '≤ 2 · Mandatory' in got['change'][0] and '≤ 2; only these ranks · Mandatory' in got['change'][1]


def test_catalogue_diff_uses_old_settings_for_old_lines_and_handles_settings_only_changes(client_modules):
    script = f"""
import assert from 'node:assert/strict';

class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.attrs = new Map();
    this.children = [];
    this.listeners = new Map();
    this.parentElement = null;
    this.style = {{}};
    this.dataset = {{}};
    this.classList = {{
      _set: new Set(),
      add: (...xs) => xs.forEach(x => this.classList._set.add(x)),
      contains: x => this.classList._set.has(x),
      toggle: (x, on) => (on ? this.classList._set.add(x) : this.classList._set.delete(x)),
    }};
  }}
  set className(v) {{ this.classList._set = new Set(String(v || '').split(/\\s+/).filter(Boolean)); }}
  get className() {{ return [...this.classList._set].join(' '); }}
  setAttribute(k, v) {{ this.attrs.set(k, String(v)); }}
  getAttribute(k) {{ return this.attrs.get(k) ?? null; }}
  hasAttribute(k) {{ return this.attrs.has(k); }}
  removeAttribute(k) {{ this.attrs.delete(k); }}
  addEventListener(k, fn) {{ this.listeners.set(k, [...(this.listeners.get(k) || []), fn]); }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (n && typeof n === 'object') n.parentElement = this;
      this.children.push(n);
    }}
  }}
  get textContent() {{
    return this.children.map(c => typeof c === 'string' ? c : (c && typeof c === 'object' ? c.textContent : '')).join('');
  }}
  set textContent(v) {{ this.children = v === '' || v == null ? [] : [String(v)]; }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] ?? null; }}
  querySelectorAll(sel) {{
    const out = [];
    const walk = n => {{
      if (!(n instanceof FakeNode)) return;
      if (sel.startsWith('.') && n.classList.contains(sel.slice(1))) out.push(n);
      for (const c of n.children) walk(c);
    }};
    walk(this);
    return out;
  }}
}}
globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.Element = FakeNode;
globalThis.document = {{
  body: new FakeNode('body'),
  createElement: tag => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: t => ({{ textContent: String(t) }}),
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {{}},
  removeEventListener() {{}},
}};
globalThis.location = {{ hash: '#rules' }};
globalThis.window = {{ addEventListener() {{}}, dispatchEvent() {{}}, setTimeout, clearTimeout }};

const m = await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});
const g = await import({json.dumps((client_modules / 'generated_tables.js').as_uri())});
const fair = g.RULE_CATALOGUE_V2.find(x => x.id === 'fair_share');
const ctx = {{ catalogues: {{}}, me: {{ organisation: {{ timezone: 'UTC' }} }} }};
const names = {{ label: (_f, v) => v, tag: () => undefined }};

// 1. Changed-unit case: old line values render in old unit (duties), new values in new unit (hours),
//    removed line renders in old unit (duties), and the changed setting is listed.
const oldLine = {{ id: 'l1', numbers: {{ target: {{ value: 2, level: 'medium' }} }} }};
const removedLine = {{ id: 'l2', numbers: {{ target: {{ value: 3, level: 'medium' }} }} }};
const newLine = {{ id: 'l1', numbers: {{ target: {{ value: 8, level: 'medium' }} }} }};
const priorUnit = {{ definition: {{ rule: {{ kind: 'catalogue', id: 'fair_share', lines: [oldLine, removedLine], settings: {{ balance_goal: {{ metric: 'duties' }} }} }} }} }};
const proposedUnit = {{ definition: {{ rule: {{ kind: 'catalogue', id: 'fair_share', lines: [newLine], settings: {{ balance_goal: {{ metric: 'hours' }} }} }} }} }};
const unitNodes = m.catalogueDiffNodes(ctx, fair, priorUnit, proposedUnit, names);
const unitText = unitNodes.map(n => n.textContent).join(' || ');
assert.match(unitText, /Duties/, unitText);
assert.match(unitText, /Hours/, unitText);
assert.match(unitText, /→ 2 duties [^→]*→ → 8 hours/, unitText);
assert.match(unitText, /→ 3 duties/, unitText);
assert.doesNotMatch(unitText, /2 hours/, unitText);
assert.doesNotMatch(unitText, /3 hours/, unitText);

// Modern layout changeTable also keeps old/removed lines in the old unit.
const entry = {{ ...fair, rule: priorUnit, proposed: proposedUnit }};
const changes = m.lineChanges([oldLine, removedLine], [newLine]);
const tableNode = m.changeTable(ctx, entry, changes, [], names, () => {{}}, {{ balance_goal: {{ metric: 'hours' }} }});
const tableText = tableNode.textContent;
assert.match(tableText, /was → 2 duties/, tableText);
assert.match(tableText, /3.*duties/, tableText);
assert.doesNotMatch(tableText, /was → 2 hours/, tableText);
assert.doesNotMatch(tableText, /3.*hours/, tableText);

// 2. Settings-only case: lines unchanged, only rule settings changed -> lists changed setting, never "No line changed".
const priorSettings = {{ definition: {{ rule: {{ kind: 'catalogue', id: 'fair_share', lines: [oldLine], settings: {{ balance_goal: {{ metric: 'duties', period: 'month' }} }} }} }} }};
const proposedSettings = {{ definition: {{ rule: {{ kind: 'catalogue', id: 'fair_share', lines: [oldLine], settings: {{ balance_goal: {{ metric: 'duties', period: 'quarter' }} }} }} }} }};
const settingsNodes = m.catalogueDiffNodes(ctx, fair, priorSettings, proposedSettings, names);
const settingsText = settingsNodes.map(n => n.textContent).join(' || ');
assert.match(settingsText, /month/i, settingsText);
assert.match(settingsText, /quarter/i, settingsText);
assert.doesNotMatch(settingsText, /No line changed/, settingsText);
"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
