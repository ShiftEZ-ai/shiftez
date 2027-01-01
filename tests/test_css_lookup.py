"""The build writes every selector so that the browser can look it up (scripts/css_lookup.mjs), and never changes the look.

A rule whose last compound is only `:is(.a,.b)` is tried on every element of the page at every restyle: some 150 such rules
were a fifth of the time of a restyle of the Week grid."""
import json
from pathlib import Path
import subprocess

import pytest

from .test_browser import browser  # noqa: F401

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


@pytest.mark.browser
def test_the_apps_selectors_weigh_the_same_in_the_browser(browser):  # noqa: F811
    """`:is(S,*)` matches every element with the weight of S, so of two such rules the heavier or, if equal, the later wins."""
    pairs = node("""input.flatMap(css => {
      const pairs = []; rewrite(css, s => { const parts = lookedUp(s); if (parts.length > 1) pairs.push(...parts.map(p => [s, p])); return parts; });
      return pairs; })""", list(SHEETS.values()))
    pairs = [[s.split('::')[0] for s in pair] for pair in pairs]
    assert len(pairs) > 300
    page = browser.new_context().new_page()
    weights = page.evaluate("""pairs => {
      const sheet = new CSSStyleSheet(), rule = (s, name, value) => sheet.insertRule(`:is(${s},*){${name}:${value}}`, sheet.cssRules.length);
      document.adoptedStyleSheets = [sheet];
      pairs.forEach(([a, b], i) => { rule(a, `--x${i}`, 'a'); rule(b, `--x${i}`, 'b'); rule(b, `--y${i}`, 'b'); rule(a, `--y${i}`, 'a'); });
      const style = getComputedStyle(document.body);
      return pairs.map((_, i) => style.getPropertyValue(`--x${i}`) + style.getPropertyValue(`--y${i}`)); }""", pairs)
    page.context.close()
    assert not [pair for pair, weight in zip(pairs, weights) if weight != 'ba']


@pytest.mark.browser
def test_the_browser_gives_every_element_the_same_style(browser):  # noqa: F811
    """Each list has arguments of unequal weight, against rules that win or lose by that weight alone."""
    css = """:is(#i,.a,b){color:red}.a.x{color:blue}b.x{color:blue}
      :is(.s .a,u)::before{content:'1'}u.x::before{content:'2'}.a.x::before{content:'3'}
      :is(.s,p)>:is(.a,b,u):not(.y){top:1px}.s>.x{top:2px}p>u.x{top:3px}:is(p,.s)>:not(.y){left:1px}p>.x{left:2px}"""
    body = ''.join(f'<{outer} class="{on}"><{tag} class="{names}">.</{tag}></{outer}>' for outer in ('div', 'p')
                   for on in ('', 's') for tag in 'bui' for names in ('', 'a', 'x', 'a x', 'a x y'))
    page = browser.new_context().new_page()
    styles = []
    for sheet in (css, node('rewrite(input)', css)):
        page.set_content(f'<style>{sheet}</style>{body}')
        styles.append(page.evaluate("""() => [...document.querySelectorAll('body *')].map(e => [getComputedStyle(e).color,
          getComputedStyle(e).top, getComputedStyle(e).left, getComputedStyle(e, '::before').content].join())"""))
    page.context.close()
    assert styles[0] == styles[1] and len(set(styles[0])) > 8
