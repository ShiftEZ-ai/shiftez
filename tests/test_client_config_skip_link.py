"""Compiled-client unit & contract tests for the Configuration section skip link (WCAG 2.2 SC 2.4.1 & 2.4.3).

Verifies that:
1. `configSectionLayout` places a visually-hidden-until-focused `.skip-link` before all Configuration menu items
   (all 22+ grouped sections), targeting `#config-section-content` (`tabindex="-1"`).
2. `focusSkipTarget` focuses `#config-section-content` (bypassing every `.config-nav` button) as well as `#main` for
   the global skip link, without mutating `location.hash`.
3. `app.ts` wires `renderCatalogue`, the global `a.skip-link` click handler, and `hashchange` through those shared
   helpers, and `app.css` styles `.skip-link` and `.config-pane[tabindex="-1"]` cleanly.
"""
import json
from pathlib import Path
import re
import subprocess

from tests.test_client_fix_gate_check import GATE_DOM

ROOT = Path(__file__).resolve().parents[1]
APP_TS = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
APP_CSS = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')

HARNESS_DOM = GATE_DOM + r"""
for (const k of ['HTMLInputElement', 'HTMLAnchorElement', 'HTMLDivElement', 'HTMLTableElement']) {
  if (!globalThis[k]) globalThis[k] = class extends N {};
}
N.prototype.focus = function () { document.activeElement = this; };
N.prototype.scrollIntoView = function () {};
N.prototype.getBoundingClientRect = () => ({left: 0, top: 0, right: 200, bottom: 40, width: 200, height: 40});
if (!document.createDocumentFragment) {
  document.createDocumentFragment = () => new N('#fragment');
}
document.getElementById = function (id) {
  const walk = node => {
    if (!node || typeof node !== 'object') return null;
    if (node.attrs && node.attrs.id === id) return node;
    for (const child of node.children || []) {
      const hit = walk(child);
      if (hit) return hit;
    }
    return null;
  };
  return walk(document.body);
};
globalThis.requestAnimationFrame = cb => { cb(0); return 0; };
globalThis.cancelAnimationFrame = () => {};
globalThis.matchMedia = window.matchMedia;
globalThis.location = {hash: '#configuration/department'};
"""


def _run_node(client_modules, body):
    ui_uri = json.dumps((client_modules / 'dom.js').as_uri())
    kinds_uri = json.dumps((client_modules / 'config_kinds.js').as_uri())
    script = (
        HARNESS_DOM
        + f"const ui = await import({ui_uri});\n"
        + f"const kinds = await import({kinds_uri});\n"
        + "const out = {};\n"
        + body
        + "\nconsole.log(JSON.stringify(out));process.exit(0);\n"
    )
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_config_section_layout_renders_skip_link_before_all_menu_items(client_modules):
    out = _run_node(
        client_modules,
        r"""
const main = ui.el('main', {id: 'main', tabindex: -1});
const navGroups = kinds.CONFIG_GROUPS.map(([groupLabel, list]) =>
  ui.el('div', {class: 'config-group'},
    ui.el('span', {class: 'config-group-label'}, groupLabel),
    ...list.map(k => ui.button(kinds.kindLabel(k), () => {}, 'secondary', {'data-section': k}))
  )
);
const built = ui.configSectionLayout({
  navLabel: 'Configuration sections',
  navItems: navGroups,
  sectionKind: 'department',
  sectionLabel: kinds.kindLabel('department'),
});
const input = ui.el('input', {type: 'text', 'aria-label': 'Department name'});
built.pane.append(ui.sectionHead('Department settings', ''), input);
main.append(built.skip, built.layout);
document.body.append(main);

// Walk DOM in document (Tab) order to collect focusable elements and the section target.
const order = [];
const walk = node => {
  if (!node || typeof node !== 'object') return;
  const tag = (node.tagName || '').toLowerCase();
  if (tag === 'a' || tag === 'button' || tag === 'input' || (node.attrs && node.attrs.id === ui.SECTION_CONTENT_ID)) {
    order.push({
      tag,
      cls: node.className || '',
      id: node.attrs?.id || null,
      href: node.attrs?.href || null,
      tabindex: node.attrs?.tabindex ?? null,
      section: node.attrs?.['data-section'] || null,
      text: node.textContent,
    });
  }
  for (const child of node.children || []) walk(child);
};
walk(main);

out.sectionContentId = ui.SECTION_CONTENT_ID;
out.skipHref = built.skip.getAttribute('href');
out.skipClass = built.skip.className;
out.skipText = built.skip.textContent;
out.paneId = built.pane.attrs.id;
out.paneKind = built.pane.attrs['data-kind'];
out.paneTabindex = built.pane.attrs.tabindex;
out.menuButtonCount = order.filter(item => item.section !== null).length;
out.firstItem = order[0];
out.secondItem = order[1];
out.paneIndex = order.findIndex(item => item.id === ui.SECTION_CONTENT_ID);
out.lastMenuIndex = order.reduce((acc, item, idx) => (item.section !== null ? idx : acc), -1);
out.inputIndex = order.findIndex(item => item.tag === 'input');
""",
    )
    assert out['menuButtonCount'] >= 22, out
    assert out['skipClass'] == 'skip-link'
    assert out['skipHref'] == f"#{out['sectionContentId']}"
    assert out['skipText'] == 'Skip to Department settings'
    assert out['paneId'] == out['sectionContentId']
    assert out['paneKind'] == 'department'
    assert str(out['paneTabindex']) == '-1'
    # Skip link comes immediately before the first Configuration menu item, and the target pane sits right after all
    # menu items and right before the section's form controls.
    assert out['firstItem']['href'] == f"#{out['sectionContentId']}"
    assert out['secondItem']['section'] == 'setup'
    assert out['paneIndex'] == out['lastMenuIndex'] + 1
    assert out['inputIndex'] > out['paneIndex']


def test_activating_skip_link_focuses_section_target_and_bypasses_menu(client_modules):
    out = _run_node(
        client_modules,
        r"""
const pageSkip = ui.skipLink('main', 'Skip to main content');
const main = ui.el('main', {id: 'main', tabindex: -1});
const navItems = kinds.CONFIG_GROUPS.flatMap(([, list]) =>
  list.map(k => ui.button(kinds.kindLabel(k), () => {}, 'secondary', {'data-section': k}))
);
const built = ui.configSectionLayout({
  navLabel: 'Configuration sections',
  navItems,
  sectionKind: 'locations',
  sectionLabel: kinds.kindLabel('locations'),
});
main.append(built.skip, built.layout);
document.body.append(pageSkip, main);

// Start focus on the page skip link, activate it -> focuses #main.
pageSkip.focus();
const mainTarget = ui.focusSkipTarget(pageSkip);
out.afterPageSkipId = document.activeElement?.attrs?.id || null;
out.mainTargetMatches = mainTarget === main;

// Activate the Configuration section skip link -> jumps past all menu items straight to #config-section-content.
built.skip.focus();
const sectionTarget = ui.focusSkipTarget(built.skip);
out.afterSectionSkipId = document.activeElement?.attrs?.id || null;
out.sectionTargetMatches = sectionTarget === built.pane;
out.hashUnchanged = location.hash;

// Missing or non-hash target is a safe no-op.
const missing = ui.skipLink('does-not-exist', 'Skip to missing');
out.missingResult = ui.focusSkipTarget(missing);
out.focusPreservedOnMissing = document.activeElement === built.pane;
""",
    )
    assert out['mainTargetMatches'] is True
    assert out['afterPageSkipId'] == 'main'
    assert out['sectionTargetMatches'] is True
    assert out['afterSectionSkipId'] == 'config-section-content'
    assert out['hashUnchanged'] == '#configuration/department'
    assert out['missingResult'] is None
    assert out['focusPreservedOnMissing'] is True


def test_app_wires_catalogue_skip_link_and_css_preserves_target_contract():
    assert 'configSectionLayout({' in APP_TS
    assert 'target.append(skip,layout);' in APP_TS
    assert 'focusSkipTarget(a);' in APP_TS
    assert 'location.hash===`#${SECTION_CONTENT_ID}`' in APP_TS
    assert '.skip-link{' in APP_CSS and '.skip-link:focus{top:10px}' in APP_CSS
    assert '#main[tabindex="-1"]:focus,.config-pane[tabindex="-1"]:focus{outline:none}' in APP_CSS
    assert re.search(r'\.config-pane\{[^}]*scroll-margin-top:calc\(', APP_CSS)
