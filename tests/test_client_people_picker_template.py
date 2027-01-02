"""An empty session can load several dated lists before it needs a participant field."""

from tests.test_client_autoschedule_live import CLICKS, FAKE_DOM, node
from tests.test_client_instant_ux_speed import FRAGMENT_DOM
from tests.test_client_people_picker import NOTE_DOM, SELECT_DOM


def test_empty_session_builds_one_people_template_on_first_use(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + FRAGMENT_DOM + r"""
const reads = [], templates = [];
document.createDocumentFragment = () => {
  const fragment = new Frag();
  templates.push(fragment);
  return fragment;
};
globalThis.fetch = async url => {
  const day = new URLSearchParams(url.split('?')[1]).get('day');
  reads.push(day);
  const ids = day === '2026-10-06' ? ['b', 'a'] : ['c'];
  return Response.json({people:ids.map(id => ({id, name:'Person ' + id})), sharing:false, has_more:false});
};
const scope = m.peoplePickerScope('workspace');
await scope.load('2026-10-05');
await scope.load('2026-10-06');
scope.requireReady('2026-10-06');
const empty = templates.length;
const add = () => scope.picker('Participant');
const values = field => field.input.options.map(o => o.value);
const first = add(), initial = values(first);
first.dispose();
const second = add(), again = values(second);
second.dispose();
await scope.load('2026-10-07');
const beforeAdd = templates.length;
const last = add();
console.log(JSON.stringify({reads, empty, initial, again, beforeAdd, last:values(last), selected:last.input.value,
  templates:templates.map(t => t.children.map(o => o.value))}));
process.exit(0);
""")
    assert result == {
        'reads': ['2026-10-05', '2026-10-06', '2026-10-07'],
        'empty': 0, 'initial': ['', 'a', 'b'], 'again': ['', 'a', 'b'], 'beforeAdd': 1,
        'last': ['c'], 'selected': 'c', 'templates': [['a', 'b'], ['c']],
    }
