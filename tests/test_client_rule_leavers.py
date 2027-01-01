"""How a rule change says who leaves, or joins, a mandatory line (rule_leavers.leaversNode)."""
import json
import subprocess

from .test_client_rules_checkbox_reason import PREAMBLE

DRAW = r"""
const {leaversNode} = await import(new URL('rule_leavers.js', BASE).href);
const words = kind => ({has: id => id !== 'gone', number: id => `${kind} number of ${id}`, scope: id => 'who of ' + id, whole: id => 'all of ' + id, strength: level => 'strength ' + level});
const pressed = [], open = PRESS ? id => pressed.push(id) : undefined;
const node = leaversNode(FOUND, words('old'), {...words('new'), open});
const text = node ? node.textContent : null, buttons = node ? node.querySelectorAll('button') : [];
buttons.forEach(b => b.click());
console.log(JSON.stringify({text, pressed, notices: node ? node.querySelectorAll('.notice').map(n => n.className) : []}));process.exit(0);
"""


def draw(client_modules, found, press=False):
    script = PREAMBLE + f'const BASE = {json.dumps(client_modules.as_uri() + "/")}, FOUND = {json.dumps(found)}, PRESS = {json.dumps(press)};\n' + DRAW
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def row(after, people=2, now=(), out=(), line='seniors'):
    return {'line_id': line, 'number': 'max', 'after': after, 'people': people, 'person_ids': [f'p{n}' for n in range(people)], 'days': [],
            'now': [{'line_id': i, 'number': 'max', 'level': level} for i, level in now], 'left_out_of': [{'line_id': i, 'people': n} for i, n in out]}


def test_nobody_is_silent_and_unknown_never_reads_as_nobody(client_modules):
    assert draw(client_modules, {'complete': True, 'leave': [], 'join': []})['text'] is None
    for found in ({'complete': False, 'leave': [], 'join': []}, None):
        assert 'could not be worked out' in draw(client_modules, found)['text']


def test_left_with_nothing_stands_apart_from_left_with_a_wish(client_modules):
    said = draw(client_modules, {'complete': True, 'leave': [row('nothing'), row('wish', 1, [('other', 'high')])], 'join': []})
    assert [('error' in n, 'warning' in n) for n in said['notices']] == [(True, False), (False, True)]
    assert '2 people leave a mandatory line: old number of seniors' in said['text'] and 'then nothing' in said['text']
    assert '1 person leaves a mandatory line' in said['text'] and 'then only a wish: new number of other, strength high' in said['text']


def test_the_line_they_were_left_out_of_opens_with_one_press(client_modules):
    found = {'complete': True, 'leave': [row('nothing', 3, out=[('broad', 3), ('narrow', 1)])], 'join': []}
    said = draw(client_modules, found, press=True)
    assert 'Left out of: new number of broad (who of broad)' in said['text'] and '1 of them left out of: new number of narrow' in said['text']
    assert said['pressed'] == ['broad', 'narrow']
    assert 'Open this line' not in draw(client_modules, found)['text']  # in a dialog nothing leads away
