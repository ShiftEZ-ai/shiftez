"""A waiting change's "gives way" lines (rule_catalogue.ts `checkWords().gives`, issue #1047): one short line each, who
and number only, from the real compiled client in Node; drawn as plain information, never in the warning list."""
import json
import re
import subprocess
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'
ENTRY = {'id': 'duties_per_week', 'name': 'Duties per week', 'numbers': {'max': []}, 'levels': ['mandatory']}


def gives(client_modules, lines, overlap):
    script = (f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "const names={label:(f,v)=>v,tag:()=>undefined};"
              "console.log(JSON.stringify(m.checkWords(i.entry,()=>i.lines,names).gives(i.overlap)));")
    body = {'entry': ENTRY, 'lines': lines, 'overlap': overlap}
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(body)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def line(lid, most, who=None, **more):
    return {'id': lid, 'who': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [who]}]} if who else None,
            'where': None, 'numbers': {'max': {'value': most, 'level': 'mandatory'}}, **more}


def test_a_line_that_gives_way_reads_who_and_number_only(client_modules):
    lines = [line('a', 5), line('b', 6, 'Senior grade', weekdays=[0, 1, 2], ends_on='2027-03-31')]
    said = gives(client_modules, lines, {'line_id': 'a', 'winner_ids': ['b'], 'numbers': ['max'], 'people': 11})
    assert said == 'Everyone ≤ 5 gives way to Senior grade ≤ 6 for 11 people'


def test_two_lines_that_read_alike_are_said_in_full_to_tell_them_apart(client_modules):
    lines = [line('a', 5), line('b', 6, 'Senior grade', weekdays=[0, 1, 2]), line('c', 6, 'Senior grade', weekdays=[3, 4])]
    said = gives(client_modules, lines, {'line_id': 'a', 'winner_ids': ['b', 'c'], 'people': 1})
    assert said.startswith('Everyone ≤ 5 gives way to “Senior grade') and said.endswith('for 1 person')
    assert said.count('“') == 2


def test_the_waiting_change_draws_gives_way_lines_apart_from_its_warnings():
    text = (SRC / 'rule_catalogue.ts').read_text(encoding='utf-8')
    body = text[text.index('function proposalNote('):text.index('function proposalPanel(')]
    said = re.search(r"const said=c\?\[(.*?)\]:\[\];", body).group(1)
    assert 'overlaps' not in said  # the warnings and their count never include a line that gives way
    drawn = re.search(r"el\('ul',\{class:'rc-prop-gives'\}(.*?)\)\]:\[\]\)", body).group(1)
    assert 'gives.map' in drawn and "icon('alert')" not in drawn


NODE_DOM_STUB = r"""
class StubNode {
  constructor(tag = '#text', value = '') {
    this.tagName = tag === '#text' ? '#text' : String(tag).toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.value = value;
    this.childNodes = [];
    this.attributes = {};
    this.dataset = {};
    this.className = '';
    this.hidden = false;
    this.open = false;
    this.listeners = {};
    this.style = {setProperty(){}, removeProperty(){}};
  }
  append(...nodes) {
    for (const node of nodes.flat()) {
      if (node == null || node === false) continue;
      this.childNodes.push(typeof node === 'string' || typeof node === 'number' ? new StubNode('#text', String(node)) : node);
    }
  }
  prepend(...nodes) {
    const items = nodes.flat().filter(n => n != null && n !== false)
      .map(n => typeof n === 'string' || typeof n === 'number' ? new StubNode('#text', String(n)) : n);
    this.childNodes.unshift(...items);
  }
  replaceChildren(...nodes) { this.childNodes = []; this.append(...nodes); }
  setAttribute(key, value) {
    this.attributes[key] = String(value);
    if (key === 'class') this.className = String(value);
    if (key === 'hidden') this.hidden = true;
    if (key === 'open') this.open = true;
    if (key.startsWith('data-')) this.dataset[key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(value);
  }
  getAttribute(key) { return this.attributes[key] ?? null; }
  hasAttribute(key) { return key in this.attributes; }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter(x => x !== fn); }
  click() { for (const fn of this.listeners.click || []) fn({type: 'click', target: this}); }
  get textContent() { return this.nodeType === 3 ? this.value : this.childNodes.map(n => n.textContent ?? '').join(''); }
  set textContent(value) { this.childNodes = [new StubNode('#text', String(value))]; }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  findAll(pred) {
    const out = [];
    const walk = node => {
      for (const child of node.children) {
        if (pred(child)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  closest() { return null; }
  matches() { return false; }
}
globalThis.Node = StubNode;
globalThis.Element = StubNode;
globalThis.HTMLElement = StubNode;
globalThis.HTMLButtonElement = class extends StubNode {};
globalThis.HTMLAnchorElement = class extends StubNode {};
globalThis.window = globalThis;
globalThis.location = {hash: ''};
globalThis.history = {pushState(){}, replaceState(){}};
globalThis.matchMedia = () => ({matches: false, addEventListener(){}});
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.requestAnimationFrame = callback => setImmediate(callback);
globalThis.cancelAnimationFrame = () => {};
globalThis.MutationObserver = class {observe(){} disconnect(){}};
globalThis.getComputedStyle = () => ({getPropertyValue: () => ''});
globalThis.document = {
  body: new StubNode('body'),
  documentElement: new StubNode('html'),
  activeElement: null,
  createElement: tag => new StubNode(tag),
  createElementNS: (_ns, tag) => new StubNode(tag),
  createTextNode: value => new StubNode('#text', String(value)),
  addEventListener() {},
  removeEventListener() {},
  querySelector: () => null,
  querySelectorAll: () => [],
};
"""


def render_line_gives_way(client_modules, lines, line_id, overlaps, relation=None, click_scope='summary'):
    script = NODE_DOM_STUB + (
        f"const rc=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});"
        "const i=JSON.parse(process.argv[1]);"
        "const names={label:(_f,v)=>v,tag:()=>undefined};"
        "const opened=[];"
        "const node=rc.lineGivesWay(i.entry,()=>i.lines,names,i.line_id,i.overlaps,id=>opened.push(id),i.relation);"
        "if(!node){console.log(JSON.stringify(null));process.exit(0);}"
        "const hasClass=(el,cls)=>String(el.className||'').split(/\\s+/).includes(cls);"
        "const summary=node.findAll(n=>hasClass(n,'rc-gives-way-summary'))[0];"
        "const details=node.findAll(n=>n.tagName==='DETAILS')[0];"
        "const summaryToggle=details?details.findAll(n=>n.tagName==='SUMMARY')[0]:null;"
        "const meta=details?details.findAll(n=>hasClass(n,'rc-gives-way-meta')).map(n=>n.textContent):[];"
        "const listItems=details?details.findAll(n=>n.tagName==='LI').map(n=>n.textContent):[];"
        "const summaryLinks=summary?summary.findAll(n=>hasClass(n,'rc-line-link')):[];"
        "const detailLinks=details?details.findAll(n=>hasClass(n,'rc-line-link')):[];"
        "for(const btn of (i.click_scope==='details'?detailLinks:summaryLinks))btn.click();"
        "console.log(JSON.stringify({"
        "  rootClass:node.className,"
        "  summary:summary?summary.textContent:'',"
        "  summaryLinks:summaryLinks.map(b=>({id:b.dataset.lineId,text:b.textContent})),"
        "  detailsOpen:details?details.open:null,"
        "  toggleLabel:summaryToggle?summaryToggle.textContent:'',"
        "  meta,"
        "  listItems,"
        "  detailLinks:detailLinks.map(b=>({id:b.dataset.lineId,text:b.textContent})),"
        "  opened,"
        "}));"
    )
    body = {
        'entry': ENTRY, 'lines': lines, 'line_id': line_id,
        'overlaps': overlaps, 'relation': relation, 'click_scope': click_scope,
    }
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(body)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_line_panel_single_giving_way_line_is_one_short_sentence_with_link_and_details(client_modules):
    lines = [
        line('a', 5),
        line('b', 6, 'Senior grade', weekdays=[0, 1, 2], ends_on='2027-03-31'),
    ]
    overlap = {'line_id': 'a', 'winner_ids': ['b'], 'numbers': ['max'], 'people': 11}
    got = render_line_gives_way(client_modules, lines, 'a', [overlap])
    assert got['rootClass'] == 'rc-gives-way'
    assert got['summary'] == 'Gives way to Senior grade ≤ 6 for 11 people.'
    assert 'all clinics' not in got['summary'] and 'Mandatory' not in got['summary'] and '“' not in got['summary']
    assert got['summaryLinks'] == [{'id': 'b', 'text': 'Senior grade ≤ 6'}]
    assert got['opened'] == ['b']
    assert got['detailsOpen'] is False and got['toggleLabel'] == 'Details'
    assert got['meta'] == ['This line gives way on its max for 11 people today.']
    assert len(got['listItems']) == 1 and 'Senior grade at all clinics' in got['listItems'][0]


def test_line_panel_multiple_giving_way_lines_caps_inline_and_puts_all_links_in_details(client_modules):
    lines = [
        line('a', 5),
        line('b', 6, 'Senior grade'),
        line('c', 4, 'Junior grade'),
        line('d', 3, 'Specialist'),
        line('e', 2, 'Trainee'),
    ]
    overlap = {'line_id': 'a', 'winner_ids': ['b', 'c', 'd', 'e'], 'numbers': ['max'], 'people': 11}
    got = render_line_gives_way(client_modules, lines, 'a', [overlap], click_scope='details')
    assert got['summary'] == 'Gives way to Senior grade ≤ 6, Junior grade ≤ 4 and 2 more lines for 11 people.'
    assert 'all clinics' not in got['summary'] and 'Always' not in got['summary']
    assert got['summaryLinks'] == [{'id': 'b', 'text': 'Senior grade ≤ 6'}, {'id': 'c', 'text': 'Junior grade ≤ 4'}]
    assert [x['id'] for x in got['detailLinks']] == ['b', 'c', 'd', 'e']
    assert got['opened'] == ['b', 'c', 'd', 'e']
    assert got['meta'] == ['This line gives way on its max for 11 people today.']
    assert len(got['listItems']) == 4
    assert all('for 11 people' not in item for item in got['listItems'])


def test_line_panel_broader_lines_giving_way_skip_duplicate_relation_and_summarize_others(client_modules):
    lines = [
        line('a', 5),
        line('b', 6, 'Senior grade'),
        line('c', 3, 'Specialist'),
    ]
    overlaps = [
        {'line_id': 'a', 'winner_ids': ['b', 'c'], 'numbers': ['max'], 'people': 11},
        {'line_id': 'b', 'winner_ids': ['c'], 'numbers': ['max'], 'people': 2},
    ]
    # Single broader line already covered by an overriding relation renders nothing duplicate.
    single_overlap = [{'line_id': 'a', 'winner_ids': ['b'], 'numbers': ['max'], 'people': 5}]
    assert render_line_gives_way(
        client_modules, lines[:2], 'b', single_overlap,
        relation={'line_id': 'a', 'line_no': 1, 'overrides': True, 'both_apply': False},
    ) is None
    # With two broader lines and no overriding relation, both are named concisely with clickable links.
    got = render_line_gives_way(client_modules, lines, 'c', overlaps)
    assert got['summary'] == 'Everyone ≤ 5 and Senior grade ≤ 6 give way to this line.'
    assert got['summaryLinks'] == [{'id': 'a', 'text': 'Everyone ≤ 5'}, {'id': 'b', 'text': 'Senior grade ≤ 6'}]
    assert got['opened'] == ['a', 'b']
    assert len(got['listItems']) == 2
    assert 'across 2 specific lines' in got['listItems'][0]
    assert 'for 2 people today' in got['listItems'][1]


def test_line_panel_does_not_put_overlaps_in_header_warning_messages():
    text = (SRC / 'rule_catalogue.ts').read_text(encoding='utf-8')
    body = text[text.index('function lineEditor('):text.index('const INACTIVE_KINDS')]
    checked_block = re.search(r"checkedLine=\{key:JSON\.stringify\(w\),[\s\S]*?\};", body).group(0)
    assert 'overlaps' not in checked_block and '.over(' not in checked_block
    assert 'paintGivesWay(c.overlaps||[],rel)' in body
    assert 'lineGivesWay(' in body
