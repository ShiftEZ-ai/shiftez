"""The Configuration menu is drawn anew with each page. What a person opened or folded in it stays that way."""
import json
import subprocess

from tests.test_client_settings_footer import FOOTER_DOM


def test_an_area_opened_or_folded_while_a_page_is_read_stays_so_in_the_menu_that_arrives(client_modules):
    script = FOOTER_DOM + f"""
const {{areaList, syncAreas}} = await import({json.dumps((client_modules / 'settings_nav.js').as_uri())});
const {{CONFIG_GROUPS}} = await import({json.dumps((client_modules / 'config_kinds.js').as_uri())});
""" + r"""
const kinds = CONFIG_GROUPS.flatMap(([, list]) => list);
const item = kind => { const b = document.createElement('button'); b.dataset.section = kind; return b; };
// The small document of these tests has no nextElementSibling: each area's head gets its own list.
const menu = () => {
  const groups = areaList(kinds, 'sign_in_sessions', item).filter(group => group.children[0].dataset.area);
  const heads = groups.map(group => {
    Object.defineProperty(group.children[0], 'nextElementSibling', {value: group.children[1]});
    return group.children[0];
  });
  return {querySelectorAll: () => heads, area: name => heads.find(head => head.dataset.area === name)};
};
const state = shown => {
  const head = shown.area('Places & services');
  return {open: !head.nextElementSibling.hidden, said: head.getAttribute('aria-expanded')};
};
const seen = {};
let shown = menu(), arriving = menu();
seen.first = state(shown);
shown.area('Places & services').click();
seen.pressed = state(shown);
seen.before = state(arriving);
syncAreas(arriving);
seen.opened = state(arriving);
seen.next = state(menu());

shown = arriving; arriving = menu();
shown.area('Places & services').click();
syncAreas(arriving);
seen.folded = state(arriving);
console.log(JSON.stringify(seen));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    seen = json.loads(run.stdout.strip().splitlines()[-1])
    is_open, is_folded = {'open': True, 'said': 'true'}, {'open': False, 'said': 'false'}
    assert seen == {'first': is_folded, 'pressed': is_open, 'before': is_folded, 'opened': is_open,
                    'next': is_open, 'folded': is_folded}
