"""A shared table's headings offer "Filter by" only for a column with values, without reading every row on each draw.

Runs the real compiled `dataTable` (table_view.js) in Node."""
import json
import subprocess

from tests.test_client_role_history_header import TABLE_DOM


def test_a_heading_finds_out_whether_it_has_values_without_reading_every_row(client_modules):
    script = TABLE_DOM + f"""
const {{dataTable}} = await import({json.dumps((client_modules / 'table_view.js').as_uri())});
""" + r"""
const rows = Array.from({length: 200}, (_, i) => ({id: 'r' + i, name: 'Fictional row ' + i, status: i % 2 ? 'Active' : 'Ended', left: i === 199}));
const reads = {status: 0, offered: 0, blank: 0, left_out: 0};
const facet = (key, value) => r => {reads[key]++; return value(r);};
const column = (key, label, value, more = {}) => ({key, label, cell: () => label, facet: facet(key, value), ...more});
const table = dataTable({id: 'filter-offer', noun: ['row', 'rows'], rows, rowId: r => r.id, where: r => !r.left, columns: [
  {key: 'name', label: 'Name', text: r => r.name, cell: r => r.name},
  column('status', 'Status', r => r.status),
  column('offered', 'Offered', () => '', {options: ['Yes', 'No']}),
  column('blank', 'Blank', () => []),
  column('left_out', 'Left out', r => r.left ? 'Only on a row the page keeps out' : ''),
]});
document.body.append(table.root);
const first = {...reads};
table.refresh();
const second = {...reads};

const offers = {};
for (const key of ['name', 'status', 'offered', 'blank', 'left_out']) {
  const heading = () => table.root.querySelector('thead').querySelectorAll('th').find(th => th.attrs['data-col'] === key).querySelector('.dt-sort');
  heading().click();
  offers[key] = document.body.querySelector('.popover').querySelectorAll('button').some(b => b.textContent.includes('Filter by'));
  heading().click();
}
console.log(JSON.stringify({first, second, offers}));
process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr
    got = json.loads(out.stdout)
    # One value answers it; values always offered need no row; only a column without any is read to its end.
    assert got['first'] == {'status': 1, 'offered': 0, 'blank': 199, 'left_out': 199}
    assert got['second'] == {'status': 2, 'offered': 0, 'blank': 398, 'left_out': 398}
    assert got['offers'] == {'name': False, 'status': True, 'offered': True, 'blank': False, 'left_out': False}
