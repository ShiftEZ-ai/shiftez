"""Search the native fields through their keyboard path, including the dated picker's cloned options."""
import json

from tests.test_client_picker_adoption import run_node


SEARCH = r"""
const open = field => {
  field.input.dispatchEvent(new Event('keydown', {key: 'ArrowDown', bubbles: true}));
  const search = field.wrap.querySelector('.picker-search');
  return query => {
    search.value = query;
    search.dispatchEvent(new Event('input', {bubbles: true}));
    return field.wrap.querySelectorAll('.picker-label').map(row => row.textContent);
  };
};
const leaks = field => field.wrap.querySelectorAll('option,.picker-row,.picker-label,.picker-hint')
  .some(node => /SN843|Lúmen|WestTag/i.test([node.textContent, ...node.attrs.values()].join(' ')));
const people = [
  {id:'b', display_name:'Twin', short_code:'BB', staff_number:'SN843', aliases:['Lúmen'], tags:['WestTag']},
  {id:'a', display_name:'Twin', short_code:'AA'},
  {id:'c', display_name:'Lumen', active:false},
];
const choices = peopleChoices({catalogues:{people}}, people, '2026-10-05');
"""


def test_native_select_searches_hidden_terms_after_disambiguation(client_modules):
    facts = json.dumps((client_modules / 'form_facts.js').as_uri())
    result = run_node(client_modules, f"const {{peopleChoices}} = await import({facts});" + SEARCH + r"""
const field = dom.select('Person', choices, 'a');
document.body.append(field.wrap);
const find = open(field);
const byAlias = find('lumen'), byNumber = find('sn843'), byTag = find('twin westtag');
const exposed = leaks(field);
field.wrap.querySelector('.picker-search').dispatchEvent(new Event('keydown', {key:'Enter', bubbles:true}));
console.log(JSON.stringify({byAlias, byNumber, byTag, exposed, picked:field.input.value}));
""")
    assert result == {'byAlias': ['Lumen · inactive', 'Twin · BB'], 'byNumber': ['Twin · BB'],
                      'byTag': ['Twin · BB'], 'exposed': False, 'picked': 'b'}


def test_cloned_people_options_search_only_the_current_unmasked_members(client_modules):
    facts = json.dumps((client_modules / 'form_facts.js').as_uri())
    scope = json.dumps((client_modules / 'people_picker.js').as_uri())
    result = run_node(client_modules, f"""
const {{peopleChoices}} = await import({facts});
const {{peoplePickerScope}} = await import({scope});
""" + SEARCH + r"""
// Clone only native option state, just as a browser fragment does.
class Fragment extends FakeElement {
  constructor() { super('fragment'); }
  cloneNode() {
    const copy = new Fragment();
    for (const o of this.children) copy.append(dom.el('option',
      {...Object.fromEntries(o.attrs), value:o.value, disabled:o.disabled}, o.textContent));
    return copy;
  }
}
document.createDocumentFragment = () => new Fragment();
Object.defineProperties(FakeSelectElement.prototype, {
  options: {get(){ return this.children; }},
  selectedOptions: {get(){ return this.children.filter(o => o.value === this.value); }},
});
FakeSelectElement.prototype.replaceChildren = function(...nodes) {
  FakeElement.prototype.replaceChildren.call(this, ...nodes.flatMap(n => n instanceof Fragment ? n.children : n));
};
globalThis.Option = class extends FakeOptionElement {
  constructor(label, value) { super(); this.textContent = label; this.value = value; }
};
const reads = [];
globalThis.fetch = async url => {
  const params = new URL(url, 'https://example.test').searchParams;
  reads.push(params.get('q'));
  if (params.has('q')) return new Response(JSON.stringify({
    people:[{id:'c', name:'Lumen', ambiguous:true}], has_more:false,
  }));
  const sharing = params.get('day') === '2026-10-05';
  const members = sharing ? people.slice(0, 2) : [people[1]];
  return new Response(JSON.stringify({
    people: members.map(p => ({id:p.id, name:p.display_name})),
    saved_people:{b:'Former'}, sharing, has_more:false,
  }));
};
const scope = peoplePickerScope('ws', () => choices);
const first = scope.picker('Participant', {value:'b', saved:{value:'b', label:'Former'}});
const second = scope.picker('Supervisor', {value:'a'});
document.body.append(first.wrap, second.wrap);
await scope.load('2026-10-05');
scope.requireReady('2026-10-05');
const find = open(first);
const matches = ['sn843','lumen','westtag','BB'].map(find), exposed = leaks(first);
first.closePicker();
const remote = await picker.lookupFor(first.input)('Lum');
const other = open(second)('westtag');
second.control(true);
second.input.replaceChildren(dom.el('option', {value:'b'}, 'Unavailable supervisor'));
const masked = open(second)('westtag');
second.control(false);
const restored = open(second)('westtag');
await scope.load('2026-10-06');
const next = open(first)('westtag'), saved = await picker.lookupFor(first.input)('Former');
console.log(JSON.stringify({matches, exposed, other, masked, restored, next, reads, saved:saved.choices, remote:remote.choices}));
""")
    assert result == {'matches': [['Twin · BB']] * 4, 'exposed': False, 'other': ['Twin · BB'],
                      'masked': [], 'restored': ['Twin · BB'], 'next': [], 'reads': [None, 'Lum', None],
                      'remote': [{'value': 'c', 'label': 'Lumen', 'disabled': True,
                                  'hint': 'Other department · More than one person has this name'}],
                      'saved': [{'value': 'b', 'label': 'Former', 'disabled': False, 'hint': 'Saved on this session'}]}
