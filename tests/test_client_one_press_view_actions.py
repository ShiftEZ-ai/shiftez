"""Reversible view-only filter, sort and group removals act on one press (never armed second-press confirmation) and
move keyboard focus cleanly to the next useful control rather than dropping focus to document.body or a hidden button.
Destructive actions keep their armed same-button confirmation untouched. Real compiled conditions.ts and table_view.ts
in Node."""
import json
from pathlib import Path
import subprocess

from .test_client_menu_keep import SELECTORS
from .test_client_toast_save import FAKE_DOM

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'apps/web/src'

# Guard against fake-DOM focus landing on a hidden or detached control (real browsers refuse focus there).
SHIM = FAKE_DOM + SELECTORS + r"""
for (const k of ['HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLFormElement', 'HTMLFieldSetElement']) {
  globalThis[k] ??= class { checkValidity() { return true; } };
}
const rawFocus = N.prototype.focus;
N.prototype.focus = function() {
  if (!this.isConnected || this.hidden || this.closest('[hidden]')) return;
  rawFocus.call(this);
};
const rawRemove = N.prototype.remove;
N.prototype.remove = function() {
  if (this.contains(document.activeElement)) document.activeElement = document.body;
  rawRemove.call(this);
};
"""


def _run_node(script: str) -> dict:
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_delete_filter_acts_on_one_press_and_moves_focus(client_modules):
    script = SHIM + f"""
await import({json.dumps((client_modules / 'dom.js').as_uri())});
const {{conditionBuilder}} = await import({json.dumps((client_modules / 'conditions.js').as_uri())});
const tag = {{key: 'tags', label: 'Tag', choices: [{{value: 'Alpha', label: 'Alpha'}}, {{value: 'Beta', label: 'Beta'}}]}};
const initial = {{match: 'all', conditions: [
  {{field: 'tags', op: 'any', values: ['Alpha']}},
  {{field: 'tags', op: 'any', values: ['Beta']}},
]}};

// 1. Default builder (!startEmpty): Delete filter acts on first press, resets to one blank rule, focuses Filter on.
const b1 = conditionBuilder([tag], initial);
body.append(b1.root);
let changes1 = 0;
b1.root.addEventListener('change', () => changes1++);
const del1 = b1.root.querySelector('.cond-delete');
del1.focus();
del1.click();
const active1 = document.activeElement;
const firstRowSelect = b1.root.querySelector('.cond-line select');
const out = {{
  defaultBuilder: {{
    hadArmedClass: del1.classList.contains('armed'),
    readAfterOnePress: b1.read(),
    rowCount: b1.root.querySelectorAll('.cond-row').length,
    changes: changes1,
    focusedFirstField: active1 === firstRowSelect && active1 !== document.body,
    focusedTag: active1?.tagName,
    focusedName: active1?.getAttribute?.('name'),
  }},
}};

// 2. startEmpty builder: Delete filter clears every rule on one press and moves focus to + Add filter rule.
const b2 = conditionBuilder([tag], initial, {{startEmpty: true}});
body.append(b2.root);
let changes2 = 0;
b2.root.addEventListener('change', () => changes2++);
const del2 = b2.root.querySelector('.cond-delete');
del2.focus();
del2.click();
const active2 = document.activeElement;
const adder2 = b2.root.querySelector('.cond-add');
out.startEmptyBuilder = {{
  hadArmedClass: del2.classList.contains('armed'),
  readAfterOnePress: b2.read(),
  rowCount: b2.root.querySelectorAll('.cond-row').length,
  deleteButtonGone: !b2.root.querySelector('.cond-delete'),
  changes: changes2,
  focusedAdder: active2 === adder2 && active2 !== document.body,
}};
console.log(JSON.stringify(out));
process.exit(0);
"""
    got = _run_node(script)
    assert got['defaultBuilder'] == {
        'hadArmedClass': False,
        'readAfterOnePress': None,
        'rowCount': 1,
        'changes': 1,
        'focusedFirstField': True,
        'focusedTag': 'SELECT',
        'focusedName': 'Filter on',
    }
    assert got['startEmptyBuilder'] == {
        'hadArmedClass': False,
        'readAfterOnePress': None,
        'rowCount': 0,
        'deleteButtonGone': True,
        'changes': 1,
        'focusedAdder': True,
    }


def test_removing_filter_rules_and_groups_moves_focus_cleanly(client_modules):
    script = SHIM + f"""
await import({json.dumps((client_modules / 'dom.js').as_uri())});
const {{conditionBuilder}} = await import({json.dumps((client_modules / 'conditions.js').as_uri())});
const tag = {{key: 'tags', label: 'Tag', choices: ['A', 'B', 'C'].map(v => ({{value: v, label: v}}))}};
const topRows = root => root.querySelector('.cond-list').children;
const ownMenu = row => [...row.children].find(c => c.classList.contains('cond-menu-cell')).querySelector('.cond-row-menu');
const pickAction = async (menuBtn, label) => {{
  menuBtn.focus();
  menuBtn.click();
  await frames();
  const menu = body.querySelector('[role=menu]');
  const item = [...menu.querySelectorAll('[role=menuitem]')].find(x => x.textContent.trim() === label);
  item.click();
  await frames();
}};

// Tree: [row A, group([row B]), row C]
const b = conditionBuilder([tag], {{
  match: 'all',
  conditions: [
    {{field: 'tags', op: 'any', values: ['A']}},
    {{match: 'any', conditions: [{{field: 'tags', op: 'any', values: ['B']}}]}},
    {{field: 'tags', op: 'any', values: ['C']}},
  ],
}});
body.append(b.root);
let changeCount = 0;
b.root.addEventListener('change', () => changeCount++);

// 1. Remove first row (index 0): focus moves to the group row's own menu button (now index 0), not an inner row's menu.
await pickAction(ownMenu(topRows(b.root)[0]), 'Remove');
const afterFirst = {{
  topCount: topRows(b.root).length,
  focusedGroupMenu: document.activeElement === ownMenu(topRows(b.root)[0]),
  focusedLabel: document.activeElement?.getAttribute?.('aria-label'),
  notBody: document.activeElement !== document.body,
}};

// 2. Remove the only rule inside the group: empty group disappears, change fires once, focus moves to remaining row C's menu.
changeCount = 0;
const innerRow = topRows(b.root)[0].querySelector('.cond-group .cond-list').children[0];
await pickAction(ownMenu(innerRow), 'Remove');
const afterGroupEmpty = {{
  topCount: topRows(b.root).length,
  groupGone: !b.root.querySelector('.cond-group'),
  changes: changeCount,
  focusedRemainingRowMenu: document.activeElement === ownMenu(topRows(b.root)[0]),
  notBody: document.activeElement !== document.body,
}};

// 3. Remove the last remaining top-level rule: focus moves to + Add filter rule (never document.body).
await pickAction(ownMenu(topRows(b.root)[0]), 'Remove');
const afterLast = {{
  topCount: topRows(b.root).length,
  focusedAdder: document.activeElement === b.root.querySelector('.cond-add'),
  notBody: document.activeElement !== document.body,
}};

console.log(JSON.stringify({{afterFirst, afterGroupEmpty, afterLast}}));
process.exit(0);
"""
    got = _run_node(script)
    assert got['afterFirst'] == {
        'topCount': 2,
        'focusedGroupMenu': True,
        'focusedLabel': 'Group actions',
        'notBody': True,
    }
    assert got['afterGroupEmpty'] == {
        'topCount': 1,
        'groupGone': True,
        'changes': 1,
        'focusedRemainingRowMenu': True,
        'notBody': True,
    }
    assert got['afterLast'] == {
        'topCount': 0,
        'focusedAdder': True,
        'notBody': True,
    }


def test_delete_sort_and_remove_grouping_act_on_one_press_and_focus_visible_control(client_modules):
    script = SHIM + f"""
const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const tv = await import({json.dumps((client_modules / 'table_view.js').as_uri())});

let sortKeys = [['name', 'asc'], ['rank', 'desc']];
let groupKeys = ['rank', 'clinic'];
let groupOrder = [];
const options = [{{key: 'name', label: 'Name'}}, {{key: 'rank', label: 'Rank'}}, {{key: 'clinic', label: 'Clinic'}}];

const bar = tv.collectionToolbar({{
  sort: {{
    options,
    value: () => sortKeys[0] || null,
    set: v => {{ sortKeys = v ? [v] : []; }},
    then: {{
      value: () => sortKeys.slice(1),
      set: next => {{ sortKeys = next; }},
    }},
  }},
  group: {{
    options,
    value: () => groupKeys[0] || '',
    set: k => {{ groupKeys = k ? [k] : []; }},
    then: {{
      value: () => groupKeys[1] || '',
      set: k => {{ groupKeys = [groupKeys[0], k].filter(Boolean); }},
    }},
    order: {{
      value: () => groupOrder,
      set: o => {{ groupOrder = o; }},
    }},
    levels: (k, o) => {{ groupKeys = k; groupOrder = o; }},
  }},
}});
body.append(bar.root);

// 1. Open Sort popover, click Delete sort once -> clears immediately without armed state and focuses first Sort by option.
const sortBtn = [...bar.root.querySelectorAll('button')].find(b => b.textContent.includes('Sort'));
sortBtn.click();
await frames();
const sortPop = body.querySelector('.dt-pop');
const delSort = [...sortPop.querySelectorAll('button')].find(b => b.textContent.trim() === 'Delete sort');
delSort.focus();
delSort.click();
const sortActive = document.activeElement;
const sortFirstStart = sortPop.querySelector('[role=menuitemradio]');
const sortResult = {{
  hadArmedClass: delSort.classList.contains('armed'),
  clearedOnOnePress: sortKeys.length === 0,
  focusedVisibleStartOption: sortActive === sortFirstStart && sortActive !== document.body && !sortActive.closest('[hidden]'),
  focusedText: sortActive?.textContent,
}};

// Re-add one sort key, then remove it via its × button -> focuses visible first Sort by option.
sortFirstStart.click();
const removeSortBtn = [...sortPop.querySelectorAll('button')].find(b => (b.getAttribute('aria-label') || '').startsWith('Remove sort '));
removeSortBtn.focus();
removeSortBtn.click();
const afterRemoveLastSort = {{
  cleared: sortKeys.length === 0,
  focusedVisibleStartOption: document.activeElement === sortPop.querySelector('[role=menuitemradio]') && document.activeElement !== document.body,
}};
dom.closePopover();

// 2. Open Group popover, click Remove grouping -> clears on one press and focuses visible first Group by option.
const groupBtn = [...bar.root.querySelectorAll('button')].find(b => b.textContent.includes('Group'));
groupBtn.click();
await frames();
const groupPop = body.querySelector('.dt-pop');
const delGroup = [...groupPop.querySelectorAll('button')].find(b => b.textContent.trim() === 'Remove grouping');
delGroup.focus();
delGroup.click();
const groupActive = document.activeElement;
const groupFirstStart = groupPop.querySelector('[role=menuitemradio]');
const groupResult = {{
  clearedOnOnePress: groupKeys.length === 0,
  focusedVisibleStartOption: groupActive === groupFirstStart && groupActive !== document.body && !groupActive.closest('[hidden]'),
  focusedText: groupActive?.textContent,
}};
dom.closePopover();

console.log(JSON.stringify({{sortResult, afterRemoveLastSort, groupResult}}));
process.exit(0);
"""
    got = _run_node(script)
    assert got['sortResult'] == {
        'hadArmedClass': False,
        'clearedOnOnePress': True,
        'focusedVisibleStartOption': True,
        'focusedText': 'Name',
    }
    assert got['afterRemoveLastSort'] == {
        'cleared': True,
        'focusedVisibleStartOption': True,
    }
    assert got['groupResult'] == {
        'clearedOnOnePress': True,
        'focusedVisibleStartOption': True,
        'focusedText': 'Name',
    }


def test_view_only_filter_and_sort_builders_do_not_arm_while_destructive_actions_stay_armed():
    """Reversible filter/sort controls in conditions.ts and table_view.ts never call armed(), while irreversible /
    destructive server actions keep their armed same-button confirmation."""
    for name in ('conditions.ts', 'table_view.ts'):
        text = (SRC / name).read_text(encoding='utf-8')
        assert 'armed(' not in text, f'{name} must not wrap reversible view-only controls in armed()'
    # Spot-check that destructive server-mutating / data-losing actions keep armed() intact.
    assert "armed(withIcon(button('Close session'" in (SRC / 'published_changes.ts').read_text(encoding='utf-8')
    assert "armed(button('Remove'" in (SRC / 'notifications.ts').read_text(encoding='utf-8')
    assert "armed(button('Sign out'" in (SRC / 'person_profile.ts').read_text(encoding='utf-8')
    assert "armed(button('Discard',discard" in (SRC / 'dom.ts').read_text(encoding='utf-8')
