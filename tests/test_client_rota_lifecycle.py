"""Archived and active draft lifecycle menu items follow server allowed_actions only."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


def _run_node(client_modules, body, payload=None):
    script = (
        FORM_DOM
        + "globalThis.innerWidth=1440;globalThis.innerHeight=900;"
        + "globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});"
        + "document.getElementById=id=>document.querySelector('#'+id);"
        + "const _baseMatch=N.prototype.matches;"
        + "N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();"
        + "if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();"
        + "const eq=[...p.matchAll(/\\[([\\w-]+)=['\"]?([^'\"\\]]+)['\"]?\\]/g)];"
        + "if(eq.length){const stripped=p.replace(/\\[([\\w-]+)=['\"]?([^'\"\\]]+)['\"]?\\]/g,'[$1]');"
        + "return _baseMatch.call(this,stripped)&&eq.every(([,k,v])=>this.getAttribute(k)===v);}"
        + "return _baseMatch.call(this,p);});};\n"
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
        'active_baseline_list': {
            'id': 'w-active-list',
            'name': 'Active baseline list draft',
            'status': 'draft',
            'archived_at': None,
            'has_baseline': True,
            'allowed_actions': ['workspace.archive', 'workspace.delete_draft'],
        },
        'active_legacy': {
            'id': 'w-active-legacy',
            'name': 'Active legacy draft',
            'status': 'draft',
            'archived_at': None,
            'baseline': None,
            'has_baseline': False,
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
        'items': [{'label': 'Archive…', 'glyph': 'inbox', 'danger': True}],
        'menuWithoutRestore': [{'label': 'Archive…', 'glyph': 'inbox', 'danger': True}],
    }
    assert got['active_baseline_list'] == {
        'actions': ['workspace.delete_draft'],
        'primary': 'workspace.delete_draft',
        'items': [{'label': 'Archive…', 'glyph': 'inbox', 'danger': True}],
        'menuWithoutRestore': [{'label': 'Archive…', 'glyph': 'inbox', 'danger': True}],
    }
    assert got['active_legacy'] == {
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


def test_lifecycle_presentation_dialog_and_notifications_match_operation(client_modules):
    payload = {
        'baseline_detail': {
            'id': 'w-base',
            'name': 'Baseline draft',
            'status': 'draft',
            'revision': 3,
            'archived_at': None,
            'baseline': {'id': 'b-1'},
            'allowed_actions': ['workspace.archive', 'workspace.delete_draft'],
        },
        'baseline_integrated': {
            'id': 'w-int',
            'name': 'Integrated draft',
            'status': 'draft',
            'purpose': 'integrated',
            'revision': 2,
            'archived_at': None,
            'has_baseline': True,
            'allowed_actions': ['workspace.archive', 'workspace.delete_draft'],
        },
        'legacy_draft': {
            'id': 'w-leg',
            'name': 'Legacy draft',
            'status': 'draft',
            'revision': 1,
            'archived_at': None,
            'baseline': None,
            'has_baseline': False,
            'allowed_actions': ['workspace.archive', 'workspace.delete_draft'],
        },
    }
    body = r"""
const data = JSON.parse(process.argv[1]);
const live = document.createElement('div');
live.id = 'toasts';
document.body.append(live);
const makeItem = (label, glyph, run) => {
  const node = document.createElement('button');
  node.textContent = label;
  node.dataset.glyph = glyph;
  node._run = run;
  return node;
};
const latestToast = () => {
  const nodes = [...document.querySelectorAll('.toast')];
  const node = nodes.at(-1);
  if (!node) return null;
  const undoBtn = node.querySelectorAll('button').find(b => b.textContent === 'Undo');
  const retryBtn = node.querySelectorAll('button').find(b => b.textContent === 'Retry');
  return {
    text: node.querySelector('span')?.textContent || node.textContent,
    hasUndo: Boolean(undoBtn),
    hasRetry: Boolean(retryBtn),
    undoBtn,
  };
};
const clearDialogs = () => { for (const d of [...document.querySelectorAll('dialog')]) d.remove(); };
const clearToasts = () => { for (const t of [...document.querySelectorAll('.toast')]) t.remove(); };

const presentations = {
  baseline_delete: mod.lifecyclePresentation(data.baseline_detail, 'workspace.delete_draft'),
  baseline_list_delete: mod.lifecyclePresentation(data.baseline_integrated, 'workspace.delete_draft'),
  legacy_delete: mod.lifecyclePresentation(data.legacy_draft, 'workspace.delete_draft'),
  archive: mod.lifecyclePresentation(data.legacy_draft, 'workspace.archive'),
  restore: mod.lifecyclePresentation(data.baseline_detail, 'workspace.restore'),
};

const runDialog = async (w, respond) => {
  clearDialogs();
  clearToasts();
  const sent = [];
  globalThis.fetch = async (url, init) => {
    const bodyText = init?.body ? String(init.body) : '';
    const parsed = bodyText ? JSON.parse(bodyText) : null;
    sent.push({ url: String(url), method: init?.method || 'GET', body: parsed });
    return respond(String(url), parsed, sent.length);
  };
  const [item] = mod.lifecycleItems(w, makeItem, () => {});
  item._run();
  const dialog = [...document.querySelectorAll('dialog')].at(-1);
  const title = dialog.querySelector('h2')?.textContent || '';
  const bodyText = dialog.textContent || '';
  const submit = dialog.querySelector('button[type="submit"]');
  const form = dialog.querySelector('form');
  const initialButton = submit.textContent;
  submit.click();
  const armedButton = submit.textContent;
  const saved = new Promise(resolve => form.addEventListener('rota-form-saved', resolve, { once: true }));
  const second = new Event('click', { bubbles: true, cancelable: true });
  submit.dispatchEvent(second);
  if (!second.defaultPrevented) form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  await saved;
  await settle();
  const toast = latestToast();
  return {
    menuLabel: item.textContent,
    menuGlyph: item.dataset.glyph,
    title,
    initialButton,
    armedButton,
    irreversibleWarning: bodyText.includes('This can’t be undone.'),
    integratedWarning: bodyText.includes('It stops being this period’s rota.'),
    toast: toast ? { text: toast.text, hasUndo: toast.hasUndo, hasRetry: toast.hasRetry } : null,
    undoBtn: toast?.undoBtn || null,
    sent,
  };
};

// 1. Baseline-backed draft: Archive across menu, dialog, confirm button, toast, and Undo.
const baseRun = await runDialog(data.baseline_detail, (url, body) => {
  if (url.includes('/api/commands') && body?.kind === 'workspace.delete_draft') {
    return json({ workspace: { ...data.baseline_detail, revision: 4, archived_at: '2026-10-06T09:00:00Z' } });
  }
  return json({ workspace: { ...data.baseline_detail, revision: 5, archived_at: null } });
});
let undoReason = null;
if (baseRun.undoBtn) {
  const restored = new Promise(resolve => {
    const onSaved = e => {
      if (e.detail?.kind === 'workspace.restore') {
        window.removeEventListener('rota-saved', onSaved);
        resolve(e.detail);
      }
    };
    window.addEventListener('rota-saved', onSaved);
  });
  baseRun.undoBtn.click();
  await restored;
  await settle();
  const restoreCall = baseRun.sent.find(c => c.body?.kind === 'workspace.restore');
  undoReason = restoreCall?.body?.payload?.reason || null;
}

// 2. Baseline-backed integrated draft from list (has_baseline only): Archive + integrated consequence.
const intRun = await runDialog(data.baseline_integrated, () =>
  json({ workspace: { ...data.baseline_integrated, revision: 3, archived_at: '2026-10-06T09:00:00Z' } }));

// 3. Legacy no-baseline draft: Delete draft across menu, dialog, confirm button, irreversible warning, no Undo.
const legRun = await runDialog(data.legacy_draft, () =>
  json({ workspace: { id: data.legacy_draft.id, deleted: true, allowed_actions: [] }, deleted: true }));

// 4. Null reply for baseline-backed draft still active vs already archived.
const noReply = () => json(null);
const notFound = () => new Response(JSON.stringify({ error: { code: 'NOT_FOUND', message: 'Not found' } }), {
  status: 404,
  headers: { 'Content-Type': 'application/json' },
});
const baseUnconfirmed = await runDialog(data.baseline_detail, (url) => {
  if (url.includes('/api/commands')) return noReply();
  return json({ workspace: data.baseline_detail });
});
const baseConfirmedArchived = await runDialog(data.baseline_detail, (url) => {
  if (url.includes('/api/commands')) return noReply();
  return json({ workspace: { ...data.baseline_detail, archived_at: '2026-10-06T09:00:00Z' } });
});

// 5. Null reply for legacy no-baseline draft still active vs gone (404).
const legUnconfirmed = await runDialog(data.legacy_draft, (url) => {
  if (url.includes('/api/commands')) return noReply();
  return json({ workspace: data.legacy_draft });
});
const legConfirmedDeleted = await runDialog(data.legacy_draft, (url) => {
  if (url.includes('/api/commands')) return noReply();
  return notFound();
});

const pick = ({ undoBtn, sent, ...rest }) => rest;
console.log(JSON.stringify({
  presentations,
  baseRun: pick(baseRun),
  undoReason,
  intRun: pick(intRun),
  legRun: pick(legRun),
  baseUnconfirmed: baseUnconfirmed.toast,
  baseConfirmedArchived: baseConfirmedArchived.toast,
  legUnconfirmed: legUnconfirmed.toast,
  legConfirmedDeleted: legConfirmedDeleted.toast,
  failures,
}));
process.exit(0);
"""
    got = _run_node(client_modules, body, payload)
    assert got['failures'] == []
    assert got['presentations'] == {
        'baseline_delete': {'label': 'Archive', 'glyph': 'inbox', 'archives': True},
        'baseline_list_delete': {'label': 'Archive', 'glyph': 'inbox', 'archives': True},
        'legacy_delete': {'label': 'Delete draft', 'glyph': 'trash', 'archives': False},
        'archive': {'label': 'Archive', 'glyph': 'inbox', 'archives': True},
        'restore': {'label': 'Restore', 'glyph': 'reset', 'archives': False},
    }
    assert got['baseRun'] == {
        'menuLabel': 'Archive…',
        'menuGlyph': 'inbox',
        'title': 'Archive · Baseline draft',
        'initialButton': 'Archive',
        'armedButton': 'Confirm archive?',
        'irreversibleWarning': False,
        'integratedWarning': False,
        'toast': {'text': 'Baseline draft archived.', 'hasUndo': True, 'hasRetry': False},
    }
    assert got['undoReason'] == 'Undo archive'
    assert got['intRun'] == {
        'menuLabel': 'Archive…',
        'menuGlyph': 'inbox',
        'title': 'Archive · Integrated draft',
        'initialButton': 'Archive',
        'armedButton': 'Confirm archive?',
        'irreversibleWarning': False,
        'integratedWarning': True,
        'toast': {'text': 'Integrated draft archived.', 'hasUndo': True, 'hasRetry': False},
    }
    assert got['legRun'] == {
        'menuLabel': 'Delete draft…',
        'menuGlyph': 'trash',
        'title': 'Delete draft · Legacy draft',
        'initialButton': 'Delete draft',
        'armedButton': 'Confirm delete draft?',
        'irreversibleWarning': True,
        'integratedWarning': False,
        'toast': {'text': 'Legacy draft deleted.', 'hasUndo': False, 'hasRetry': False},
    }
    assert got['baseUnconfirmed'] == {'text': 'Couldn’t confirm the archive', 'hasUndo': False, 'hasRetry': True}
    assert got['baseConfirmedArchived'] == {'text': 'Baseline draft archived.', 'hasUndo': False, 'hasRetry': False}
    assert got['legUnconfirmed'] == {'text': 'Couldn’t confirm the delete', 'hasUndo': False, 'hasRetry': True}
    assert got['legConfirmedDeleted'] == {'text': 'Legacy draft deleted.', 'hasUndo': False, 'hasRetry': False}
