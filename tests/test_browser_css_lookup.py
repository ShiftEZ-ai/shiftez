"""The CSS rewrite must preserve both specificity and computed styles."""
import pytest

from .test_browser import browser  # noqa: F401
from .test_css_lookup import SHEETS, node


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
    assert not [pair for pair, weight in zip(pairs, weights, strict=True) if weight != 'ba']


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
