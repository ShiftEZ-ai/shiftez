"""Issue 618: waiting-for-approval states use informational tone (info) plus a clock icon,
distinct from actionable warning (warn) states, across dom.ts, Rules, Requests, Home, and sibling callers."""
import json
import re
import subprocess
from pathlib import Path

from .test_client_home_rota_strip import HOME_DOM

ROOT = Path(__file__).resolve().parents[1]
WEB_SRC = ROOT / 'apps/web/src'
APP_CSS = ROOT / 'apps/web/public/assets/app.css'


def _run_node(script: str) -> dict:
    done = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True, text=True, timeout=20,
    )
    assert done.returncode == 0, f'stderr:\n{done.stderr}\nstdout:\n{done.stdout}'
    return json.loads(done.stdout)


def test_status_badge_separates_waiting_states_from_actionable_warnings(client_modules):
    ui_url = json.dumps((client_modules / 'dom.js').as_uri())
    script = (
        HOME_DOM
        + f"""
const ui = await import({ui_url});
const inspect = (state, label) => {{
  const el = label === undefined ? ui.statusBadge(state) : ui.statusBadge(state, label);
  const svg = el.querySelector('.icon');
  return {{
    tone: ui.statusTone(state),
    cls: el.className,
    text: el.textContent.trim(),
    icon: svg ? svg.getAttribute('data-icon') : null,
  }};
}};
const waitingStates = ['submitted', 'proposed', 'pending', 'waiting', 'reviewing'];
const warnStates = ['outdated', 'attention', 'partly_applied', 'reply', 'queued', 'offered', 'counteroffered', 'accepted', 'invited', 'new'];
const otherStates = ['running', 'open', 'preview', 'approved', 'published', 'active', 'rejected', 'declined', 'draft', 'retired', 'withdrawn'];
const out = {{
  waiting: Object.fromEntries(waitingStates.map(s => [s, inspect(s)])),
  waitingCustom: inspect('proposed', 'Proposed'),
  warn: Object.fromEntries(warnStates.map(s => [s, inspect(s)])),
  other: Object.fromEntries(otherStates.map(s => [s, inspect(s)])),
}};
console.log(JSON.stringify(out));
process.exit(0);
"""
    )
    out = _run_node(script)

    for state, expected_text in (
        ('submitted', 'Waiting for approval'),
        ('proposed', 'Waiting for approval'),
        ('pending', 'Pending'),
        ('waiting', 'Waiting'),
        ('reviewing', 'Waiting for approval'),
    ):
        assert out['waiting'][state] == {
            'tone': 'info',
            'cls': 'badge info',
            'text': expected_text,
            'icon': 'clock',
        }, (state, out['waiting'][state])

    assert out['waitingCustom'] == {
        'tone': 'info',
        'cls': 'badge info',
        'text': 'Proposed',
        'icon': 'clock',
    }

    for state, row in out['warn'].items():
        assert row['tone'] == 'warn', (state, row)
        assert row['cls'] == 'badge warn', (state, row)
        assert row['icon'] is None, (state, row)
    assert out['warn']['outdated']['text'] == 'Needs resubmitting'

    # Non-waiting info states stay info without a clock icon; other tones keep their palette.
    for state in ('running', 'open', 'preview'):
        assert out['other'][state]['tone'] == 'info'
        assert out['other'][state]['cls'] == 'badge info'
        assert out['other'][state]['icon'] is None
    assert out['other']['approved']['cls'] == 'badge ok' and out['other']['approved']['icon'] is None
    assert out['other']['declined']['cls'] == 'badge err' and out['other']['declined']['icon'] is None
    assert out['other']['draft']['cls'] == 'badge draft' and out['other']['draft']['icon'] is None
    assert out['other']['retired']['cls'] == 'badge neutral' and out['other']['retired']['icon'] is None


def test_requests_waiting_for_approval_uses_info_and_clock_while_actionable_reply_stays_warn(client_modules):
    ui_url = json.dumps((client_modules / 'dom.js').as_uri())
    req_url = json.dumps((client_modules / 'requests.js').as_uri())
    script = (
        HOME_DOM
        + f"""
const ui = await import({ui_url});
const reqMod = await import({req_url});
const ctx = {{ me: {{ person_id: 'p-staff-1', identity_id: 'id-staff-1', roles: ['staff'] }} }};
const badgeFor = (row) => {{
  const stage = reqMod.requestStage(row);
  const word = reqMod.requestStageWord(row, ctx);
  const b = ui.statusBadge(stage, word);
  const svg = b.querySelector('.icon');
  return {{ stage, cls: b.className, text: b.textContent.trim(), icon: svg ? svg.getAttribute('data-icon') : null }};
}};
const out = {{
  leaveWaiting: badgeFor({{ id: 'r1', source: 'request', kind: 'leave', stage: 'waiting' }}),
  absenceWaiting: badgeFor({{ id: 'r2', source: 'request', kind: 'absence_report', stage: 'waiting', absence_progress: 'waiting_for_approval' }}),
  swapReplyMine: badgeFor({{ id: 'r3', source: 'swap', stage: 'reply', effective_status: 'offered', recipient_person_id: 'p-staff-1', proposer_name: 'Staff Member A' }}),
  swapDeclined: badgeFor({{ id: 'r4', source: 'swap', stage: 'withdrawn', effective_status: 'withdrawn', declined_by_name: 'Staff Member B' }}),
  approved: badgeFor({{ id: 'r5', source: 'request', kind: 'leave', stage: 'approved' }}),
}};
console.log(JSON.stringify(out));
process.exit(0);
"""
    )
    out = _run_node(script)
    assert out['leaveWaiting'] == {
        'stage': 'waiting', 'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock',
    }
    assert out['absenceWaiting'] == {
        'stage': 'waiting', 'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock',
    }
    assert out['swapReplyMine'] == {
        'stage': 'reply', 'cls': 'badge warn', 'text': 'Waiting for your reply', 'icon': None,
    }
    assert out['swapDeclined'] == {
        'stage': 'declined', 'cls': 'badge err', 'text': 'Declined', 'icon': None,
    }
    assert out['approved'] == {
        'stage': 'approved', 'cls': 'badge ok', 'text': 'Approved', 'icon': None,
    }


def test_rules_tree_and_catalogue_waiting_and_proposed_badges_use_info_and_clock(client_modules):
    rules_tree_url = json.dumps((client_modules / 'rules_tree.js').as_uri())
    script = (
        HOME_DOM
        + f"""
globalThis.MutationObserver = class {{ observe(){{}} disconnect(){{}} takeRecords(){{ return []; }} }};
globalThis.CSS = {{ escape: s => String(s) }};
globalThis.HTMLInputElement = N;
globalThis.HTMLSelectElement = N;
globalThis.HTMLTextAreaElement = N;
const origClassListDesc = Object.getOwnPropertyDescriptor(N.prototype, 'classList');
Object.defineProperty(N.prototype, 'classList', {{
  get() {{
    const cl = origClassListDesc.get.call(this);
    cl.toggle = (c, force) => {{
      const has = cl.contains(c);
      const want = force === undefined ? !has : Boolean(force);
      if (want) cl.add(c); else cl.remove(c);
      return want;
    }};
    return cl;
  }},
}});
if (!N.prototype.after) N.prototype.after = function(...ns) {{
  const p = this.parentElement; if (!p) return;
  const idx = p.kids.indexOf(this); if (idx < 0) return;
  for (let i = 0; i < ns.length; i++) {{
    const x = typeof ns[i] === 'string' ? document.createTextNode(ns[i]) : ns[i];
    if (!x) continue; x.remove(); x.parentElement = p; p.kids.splice(idx + 1 + i, 0, x);
  }}
}};
if (!N.prototype.replaceWith) N.prototype.replaceWith = function(...ns) {{
  this.after(...ns); this.remove();
}};
Object.defineProperty(N.prototype, 'placeholder', {{
  get() {{ return this.attrs.placeholder || ''; }},
  set(v) {{ this.attrs.placeholder = String(v); }},
}});
if (!N.prototype.getBoundingClientRect) N.prototype.getBoundingClientRect = () => ({{ left: 0, top: 0, right: 100, bottom: 32, width: 100, height: 32 }});
if (!N.prototype.contains) N.prototype.contains = function(x) {{
  for (let p = x; p; p = p.parentElement) if (p === this) return true;
  return false;
}};
if (!document.activeElement) document.activeElement = document.body;
globalThis.fetch = async () => ({{ ok: true, status: 200, headers: new Map(), json: async () => ({{ views: [] }}), text: async () => JSON.stringify({{ views: [] }}) }});
const treeMod = await import({rules_tree_url});
const host = document.createElement('div');
document.body.append(host);
const ctx = {{
  me: {{ identity_id: 'id-approver', person_id: null, roles: ['approver', 'coordinator'], department: {{ id: 'dept-1' }}, organisation: {{ timezone: 'UTC' }} }},
  catalogues: {{ people: [], categories: [], locations: [], services: [], programmes: [], rotation_types: [], skills: [], tags: [], policies: [] }},
  permits: () => true,
  navigate: () => {{}},
  refresh: async () => {{}},
}};
const data = {{
  day: '2026-10-15',
  catalogue_version: 2,
  families: [{{ id: 'workload', name: 'Workload' }}],
  entries: [
    {{
      id: 'rule-wait',
      family: 'workload',
      name: 'Hours per week',
      safety: false,
      rule: {{ id: 'v1', status: 'active', definition: {{ rule: {{ on: true, lines: [{{ id: 'l1', who: null, where: null, numbers: {{ max: {{ value: 40, level: 'mandatory' }} }} }}] }} }} }},
      proposed: {{ id: 'v2', status: 'proposed', diff: {{}}, definition: {{ rule: {{ on: true, lines: [{{ id: 'l1', who: null, where: null, numbers: {{ max: {{ value: 36, level: 'mandatory' }} }} }}] }} }} }},
      reach: {{ l1: 0 }},
      people: 0,
      overlaps: 0,
      numbers: {{ max: {{ label: 'Maximum', unit: 'hours' }} }},
    }},
  ],
  attention: [
    {{ id: 'att-1', kind: 'no_one', rule_id: 'v1', catalogue_id: 'rule-wait', lines: [0], line_ids: ['l1'], people: 0, facts: {{}}, fixes: [] }},
  ],
}};
const opts = {{ parts: [], openTag: () => {{}}, navigate: () => {{}} }};
treeMod.rulesDatabase(ctx, host, data, opts, true, async () => {{}});
for (let i = 0; i < 4; i++) await new Promise(r => setTimeout(r, 0));
const waitingChips = host.querySelectorAll('.rt-waiting-chip').map(n => ({{
  cls: n.className,
  text: n.textContent.trim(),
  icon: n.querySelector('.icon')?.getAttribute('data-icon') || null,
}}));
const attentionChips = host.querySelectorAll('.rt-att').map(n => ({{
  cls: n.className,
  text: n.textContent.trim(),
  icon: n.querySelector('.icon')?.getAttribute('data-icon') || null,
}}));
console.log(JSON.stringify({{ waitingChips, attentionChips }}));
process.exit(0);
"""
    )
    out = _run_node(script)
    assert len(out['waitingChips']) >= 1, out
    for chip in out['waitingChips']:
        assert 'badge' in chip['cls'].split() and 'info' in chip['cls'].split(), chip
        assert 'warn' not in chip['cls'].split(), chip
        assert chip['text'] == 'Waiting for approval', chip
        assert chip['icon'] == 'clock', chip
    assert len(out['attentionChips']) >= 1, out
    for chip in out['attentionChips']:
        assert 'badge' in chip['cls'].split() and 'warn' in chip['cls'].split(), chip
        assert chip['icon'] != 'clock', chip


def test_the_published_changes_chip_is_informational_only_while_it_just_waits(client_modules):
    """Waiting alone: info and the clock. Not sent (also when it has to be sent again) or returned: a draft, no clock. A
    change that ended needs somebody: a warning, whatever else is in the list, and never the clock."""
    out = _run_node(HOME_DOM + r"""
const states = {
  waiting: {id: 'w', status: 'submitted'}, approved: {id: 'a', status: 'approved'}, unsent: {id: 'u', status: 'draft'},
  again: {id: 'g', status: 'draft', send_again: true, session_changed: true},
  returned: {id: 'r', status: 'submitted', returned: {at: '2026-10-05T08:00:00Z', reason: 'Name the cover'}},
  ended: {id: 'e', status: 'withdrawn', ended: {code: 'removed', message: 'Gone', sessions: []}},
};
const lists = ['waiting', 'approved', 'unsent', 'again', 'returned', 'waiting+unsent', 'waiting+returned',
  'ended', 'waiting+ended', 'unsent+ended', 'returned+ended'];
globalThis.fetch = async path => new Response(JSON.stringify({workspace: null, urgent_route: {active: false, approver_count: 0},
  changes: lists[Number(String(path).match(/pub-(\d+)/)[1])].split('+').map(name => ({kind: 'add', shift_id: 's', ...states[name]}))}),
  {status: 200, headers: {'Content-Type': 'application/json'}});
const pc = await import(__PC_URL__);
const hooks = {zone: 'UTC', name: id => id, redraw() {}, sessions: () => [], sources: () => [], place: () => '', open() {}};
await Promise.all(lists.map((_, i) => new Promise(done => pc.loadChanges(['pub-' + i], done))));
console.log(JSON.stringify(Object.fromEntries(lists.map((name, i) => {
  const chip = pc.changesChip(['pub-' + i], hooks);
  return [name, [['info', 'draft', 'warn'].filter(tone => chip.classList.contains(tone)).join(' '),
    chip.querySelector('.icon')?.getAttribute('data-icon') || null, !!chip.querySelector('.dot'), chip.textContent.trim()]];
}))));
process.exit(0);
""".replace('__PC_URL__', json.dumps((client_modules / 'published_changes.js').as_uri())))
    assert out == {
        'waiting': ['info', 'clock', False, '1 change waiting'],
        'approved': ['info', 'clock', False, '1 change waiting'],
        'unsent': ['draft', None, True, '1 change · not sent'],
        'again': ['draft', None, True, '1 change · not sent'],
        'returned': ['draft', None, True, '1 change returned'],
        'waiting+unsent': ['draft', None, True, '1 change · not sent'],
        'waiting+returned': ['draft', None, True, '1 change returned'],
        'ended': ['warn', None, True, '1 ended'],
        'waiting+ended': ['warn', None, True, '1 change waiting · 1 ended'],
        'unsent+ended': ['warn', None, True, '1 change · not sent · 1 ended'],
        'returned+ended': ['warn', None, True, '1 change returned · 1 ended'],
    }


def test_callers_and_css_keep_waiting_states_informational_with_clock():
    catalogue = (WEB_SRC / 'rule_catalogue.ts').read_text(encoding='utf-8')
    bulk = (WEB_SRC / 'bulk_change.ts').read_text(encoding='utf-8')
    rotation = (WEB_SRC / 'rotation_board.ts').read_text(encoding='utf-8')
    published = (WEB_SRC / 'published_changes.ts').read_text(encoding='utf-8')
    profile = (WEB_SRC / 'person_profile.ts').read_text(encoding='utf-8')
    score_rev = (WEB_SRC / 'score_review.ts').read_text(encoding='utf-8')
    gen_opts = (WEB_SRC / 'generation_options.ts').read_text(encoding='utf-8')
    css = APP_CSS.read_text(encoding='utf-8') + '\n' + (APP_CSS.parent / 'bulk_sheet.css').read_text(encoding='utf-8')

    # Rule catalogue proposed line marks use info + clock (not warn).
    assert "proposed:[()=>badge('Proposed','info','lg-mark',{icon:'clock'})" in catalogue
    assert "ruleMark(statusBadge('proposed','Proposed'),'proposed')" in catalogue
    assert "badge('Proposed','warn'" not in catalogue

    # Bulk changes waiting status uses info + statusBadge('waiting', ...).
    assert "waiting:['Waiting for approval','info']" in bulk
    assert "tile('waiting','waiting for someone else',c.waiting+other,'clock','info')" in bulk
    assert "statusBadge('waiting',PREVIEW.waiting[0])" in bulk
    assert "statusBadge('waiting',RESULT.waiting[0])" in bulk

    # Rotation board, published changes, person profile, score review use statusBadge / info + clock.
    assert "statusBadge('waiting','Change waiting')" in rotation
    assert "statusBadge('waiting','Change requested')" in rotation
    assert "statusBadge('waiting','Waiting')" in rotation
    assert "icon('clock'),words" in published
    assert "statusBadge('proposed','Awaiting decision')" in profile
    assert "statusBadge('proposed','Proposed')" in score_rev

    # Worker crash recovery stays actionable warn (not waiting-for-approval info).
    assert "statusTone(restarted?'attention':'running')" in gen_opts
    assert "statusTone('attention'),'auto-attempt-badge'" in gen_opts

    # CSS: .rota-status hides duplicate dot when statusBadge provides a clock icon,
    # Home review bar/swatch use info tokens while outdated stays warn, and .bulk-tile.info is styled.
    assert '.rota-status:has(>.icon) .dot{display:none}' in css
    assert '.rota-status>.icon{margin-left:0}' in css
    assert re.search(r'\.lg-swatch\.lg-rota-review\{background:var\(--info-soft\);border:1px solid var\(--info\)\}', css)
    assert re.search(r'\.home-bar>\.fill\.review\{background:var\(--info-soft\);border:1px solid var\(--info\)\}', css)
    assert re.search(r'\.home-bar>\.fill\.outdated\{[^}]*--warn', css)
    assert '.bulk-tile.info .icon{color:var(--info)}' in css
    assert '.bulk-tile.info[aria-pressed=true]{background:var(--info-soft)}' in css


def test_pending_retirement_status_and_withdraw_control_survive_catalogue_reload(client_modules):
    """The live rule projection keeps the pending state available to every Rules page session."""
    catalogue = (WEB_SRC / 'rule_catalogue.ts').read_text(encoding='utf-8')
    tree = (WEB_SRC / 'wb_rules.ts').read_text(encoding='utf-8')
    compiled = (client_modules / 'rule_catalogue.js').read_text(encoding='utf-8')
    assert 'live?.pending_approval' in catalogue
    assert "command('policy.withdraw_approval'" in catalogue
    assert 'Retirement pending · ${pending.approvals_received} of ${pending.approvals_required} approvals' in catalogue
    assert "el('div',{class:'rc-summary'},e.proposed?el('span',{class:'rc-now'},'In force now:'):'',draftSwitch(),onText,pendingNode,headFacts)" in catalogue
    assert 'e.rule?.pending_approval' in tree
    assert 'const stampOf=(e:Entry)=>JSON.stringify([' in tree
    assert 'Retirement pending · ${pending.approvals_received} of ${pending.approvals_required} approvals' in compiled
