"""The build writes every selector so that the browser can look it up (scripts/css_lookup.mjs), and never changes the look.

A rule whose last compound is only `:is(.a,.b)` is tried on every element of the page at every restyle: some 150 such rules
were a fifth of the time of a restyle of the Week grid."""
import json
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHEETS = {path.name: path.read_text(encoding='utf-8') for path in sorted((ROOT / 'apps/web/public/assets').glob('*.css'))}
RUN = """import {{lookedUp, rewrite}} from {module};
let text = ''; for await (const part of process.stdin) text += part;
const input = JSON.parse(text); console.log(JSON.stringify({body}));"""


def node(body, value):
    script = RUN.format(module=json.dumps((ROOT / 'scripts/css_lookup.mjs').as_uri()), body=body)
    done = subprocess.run(['node', '--input-type=module', '-e', script], input=json.dumps(value), capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_list_becomes_one_selector_per_argument_with_the_lists_specificity():
    wanted = {
        '.p>:is(.a,.b):hover': ['.p>:is(.a):hover', '.p>:is(.b):hover'],
        ':is(.a,b)::before': [':is(.a)::before', ':where(b):is(.a,b)::before'],
        ':where(input,select):focus': [':where(input):focus', ':where(select):focus'],
        # Classes are looked up better than a tag or an attribute's name.
        ':is(table,[role=grid]):is(.x,.y)': [':is(table,[role=grid]):is(.x)', ':is(table,[role=grid]):is(.y)'],
        # An argument that names nothing, but is as specific, stands by itself.
        ':is(.a,:hover)': [':is(.a)', ':is(:hover)'],
        # Nothing to look the subject up by: the ancestor's name lets the browser skip it.
        ':is(.a,.b) *': [':is(.a) *', ':is(.b) *'],
    }
    assert node('Object.fromEntries(input.map(s => [s, lookedUp(s)]))', list(wanted)) == wanted
    same = ['.a:is(.b,.c)', 'td:is(.b,.c)', '.a>*', '*', ':is(.a)', '.a :not(.b,.c)', '[data-x="),{"]:is(.b,.c)',
            # A less specific argument that names nothing to look up: the list stays whole, as the subject and as an ancestor.
            ':is(.a,*)', ':is(#x,:not(.b))', ':is(.a,*)>*', ':is(.a.b,.c,:hover) *']
    assert node('input.map(lookedUp)', same) == [[s] for s in same]


def test_only_the_selectors_of_style_rules_change():
    css = ('@layer a,b;/* :is(.a,.b){ */@media print{:is(.a,.b){content:":is(.a,.b){"}}'
           '@keyframes k{0%,50%{top:0}}@font-face{src:url("a,b")}.c:is(.a,.b),.d{color:red}')
    assert node('rewrite(input)', css) == css.replace('print{:is(.a,.b){', 'print{:is(.a),:is(.b){')


@pytest.mark.parametrize('sheet', SHEETS)
def test_no_list_the_browser_cannot_look_up_is_left(sheet):
    once, twice = node('[rewrite(input), rewrite(rewrite(input))]', SHEETS[sheet])
    assert once == twice
