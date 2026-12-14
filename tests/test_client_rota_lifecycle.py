"""Archived and active draft lifecycle menu items follow server allowed_actions only."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


def _run_node(client_modules, body, payload=None):
    script = (
        FORM_DOM
        + "globalThis.innerWidth=1440;globalThis.innerHeight=900;"
        + "globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});"
        + "const _baseMatch=N.prototype.matches;"
        + "N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();return /^h[1-6]$/.test(p)?this.tagName===p.toUpperCase():_baseMatch.call(this,p);});};\n"
        + f"const mod = await import({json.dumps((client_modules / 'rota_lifecycle.js').as_uri())});\n"
        + body
    )
    args = ['node', '--input-type=module', '-e', script]
    if payload is not None:
        args.append(json.dumps(payload))
    out = subprocess.run(args, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_archived_draft_lifecycle_menu_items_follow_allowed_actions(client_modules):
    cases = {
        'archived_baseline': {
            'id': 'w-baseline',
            'name': 'Archived baseline draft',
            'status': 'draft',
            'archived_at': '2026-10-05T08:00:00Z',
            'baseline': {'id': 'b-1'},
            'allowed_actions': ['workspace.restore'],
        },
        'archived_legacy': {
            'id': 'w-legacy',
            'name': 'Archived legacy draft',
            'status': 'draft',
            'archived_at': '2026-10-05T08:00:00Z',
            'baseline': None,
            'allowed_actions': ['workspace.restore', 'workspace.delete_draft'],
        },
        'archived_legacy_refused': {
            'id': 'w-refused',
            'name': 'Archived referenced draft',
            'status': 'draft',
            'archived_at': '2026-10-05T08:00:00Z',
            'baseline': None,
            'allowed_actions': ['workspace.restore'],
        },
        'active_baseline': {
            'id': 'w-active',
            'name': 'Active baseline draft',
            'status': 'draft',
            'archived_at': None,
            'baseline': {'id': 'b-2'},
            'allowed_actions': ['workspace.archive', 'workspace.delete_draft'],
        },
        'active_published': {
            'id': 'w-pub',
            'name': 'Published rota',
            'status': 'published',
            'archived_at': None,
            'allowed_actions': ['workspace.archive'],
        },
        'read_only': {
            'id': 'w-ro',
            'name': 'Read only archived',
            'status': 'draft',
            'archived_at': '2026-10-05T08:00:00Z',
            'allowed_actions': [],
        },
    }
    body = r"""
const cases = JSON.parse(process.argv[1]);
const makeItem = (label, glyph, run) => {
  const node = document.createElement('button');
  node.textContent = label;
  node.dataset.glyph = glyph;
  node._run = run;
  return node;
};
const describe = (w, omit = []) => mod.lifecycleItems(w, makeItem, () => {}, false, omit).map(n => ({
  label: n.textContent,
  glyph: n.dataset.glyph,
  danger: n.classList.contains('danger'),
}));
const result = {};
for (const [k, w] of Object.entries(cases)) {
  result[k] = {
    actions: mod.lifecycleActions(w),
    primary: mod.lifecycleOf(w),
    items: describe(w),
    menuWithoutRestore: describe(w, w.archived_at ? ['workspace.restore'] : []),
  };
}
console.log(JSON.stringify(result));
process.exit(0);
"""
    got = _run_node(client_modules, body, cases)

    assert got['archived_baseline'] == {
        'actions': ['workspace.restore'],
        'primary': 'workspace.restore',
        'items': [{'label': 'Restore…', 'glyph': 'reset', 'danger': False}],
        'menuWithoutRestore': [],
    }
    assert got['archived_legacy'] == {
        'actions': ['workspace.restore', 'workspace.delete_draft'],
        'primary': 'workspace.restore',
        'items': [
            {'label': 'Restore…', 'glyph': 'reset', 'danger': False},
            {'label': 'Delete draft…', 'glyph': 'trash', 'danger': True},
        ],
        'menuWithoutRestore': [{'label': 'Delete draft…', 'glyph': 'trash', 'danger': True}],
    }
    assert got['archived_legacy_refused'] == {
        'actions': ['workspace.restore'],
        'primary': 'workspace.restore',
        'items': [{'label': 'Restore…', 'glyph': 'reset', 'danger': False}],
        'menuWithoutRestore': [],
    }
    assert got['active_baseline'] == {
        'actions': ['workspace.delete_draft'],
        'primary': 'workspace.delete_draft',
        'items': [{'label': 'Delete draft…', 'glyph': 'trash', 'danger': True}],
        'menuWithoutRestore': [{'label': 'Delete draft…', 'glyph': 'trash', 'danger': True}],
    }
    assert got['active_published'] == {
        'actions': ['workspace.archive'],
        'primary': 'workspace.archive',
        'items': [{'label': 'Archive…', 'glyph': 'inbox', 'danger': True}],
        'menuWithoutRestore': [{'label': 'Archive…', 'glyph': 'inbox', 'danger': True}],
    }
    assert got['read_only'] == {
        'actions': [],
        'primary': None,
        'items': [],
        'menuWithoutRestore': [],
    }


def test_archived_rotas_panel_offers_delete_only_when_server_allows_it(client_modules):
    rows = [
        {
            'id': 'w-baseline',
            'name': 'Baseline archived draft',
            'status': 'draft',
            'revision': 2,
            'starts_on': '2026-10-04',
            'ends_on': '2026-10-11',
            'archived_at': '2026-10-05T08:00:00Z',
            'archived_by': 'me-1',
            'archive_reason': 'Superseded',
            'archive_state': {'status': 'draft'},
            'allowed_actions': ['workspace.restore'],
        },
        {
            'id': 'w-legacy',
            'name': 'Legacy archived draft',
            'status': 'draft',
            'revision': 2,
            'starts_on': '2026-10-11',
            'ends_on': '2026-10-18',
            'archived_at': '2026-10-05T08:05:00Z',
            'archived_by': 'me-1',
            'archive_reason': 'Unused',
            'archive_state': {'status': 'draft'},
            'allowed_actions': ['workspace.restore', 'workspace.delete_draft'],
        },
    ]
    body = r"""
const rows = JSON.parse(process.argv[1]);
globalThis.fetch = async () => json({ workspaces: rows, total: rows.length, has_more: false });
await mod.archivedRotas('me-1', () => {});
const items = document.querySelectorAll('.discarded-row').map(row => ({
  name: row.querySelector('strong')?.textContent,
  buttons: row.querySelectorAll('button').map(b => ({
    text: b.textContent,
    ariaLabel: b.getAttribute('aria-label'),
    danger: b.classList.contains('danger'),
  })),
}));
const legacyDelete = document.querySelectorAll('.discarded-row')[1].querySelectorAll('button')[1];
legacyDelete.click();
const dialog = [...document.querySelectorAll('dialog')].at(-1);
console.log(JSON.stringify({
  items,
  dialogTitle: dialog?.querySelector('h2')?.textContent || null,
  irreversibleWarning: dialog?.textContent?.includes('This can’t be undone.') || false,
  failures,
}));
process.exit(0);
"""
    got = _run_node(client_modules, body, rows)
    assert got['failures'] == []
    assert got['dialogTitle'] == 'Delete draft · Legacy archived draft'
    assert got['irreversibleWarning'] is True
    assert got['items'] == [
        {
            'name': 'Baseline archived draft',
            'buttons': [
                {'text': 'Restore', 'ariaLabel': 'Restore Baseline archived draft', 'danger': False},
            ],
        },
        {
            'name': 'Legacy archived draft',
            'buttons': [
                {'text': 'Restore', 'ariaLabel': 'Restore Legacy archived draft', 'danger': False},
                {'text': 'Delete draft…', 'ariaLabel': 'Delete draft Legacy archived draft', 'danger': True},
            ],
        },
    ]
