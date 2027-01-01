"""Home role-aware rota strip (issue 288 / D-161 / D-162): compiled home.ts in Node.

Proves all three Done-when criteria across every role, multi-role combo, and rota state:
1. No repeated planning facts between the rota strip, Needs you attention list, and footer.
2. Read-only roles (approver, programme_lead, auditor, admin+approver, staff+auditor, etc.) see published facts and
   review state with labelled marks — never unsubmitted draft workflow, draft bars, or coordinator planning text;
   non-planner roles (staff, pure admin, credentialer, operator, installation_admin) see no rota strip at all.
3. One compact column/line per month with accessible non-colour cues and a complete, role-aware legend matching
   every drawn bar/today mark 1-to-1.
"""
import json
import subprocess

import pytest

from .test_client_autoschedule_live import CLICKS, FAKE_DOM, GLOBALS

TODAY = '2026-10-15'

# Extend FAKE_DOM with the few extra DOM APIs home.ts + dom.ts legend() touch in Node.
HOME_DOM = (
    GLOBALS
    + FAKE_DOM
    + CLICKS
    + r"""
globalThis.Element = N;
globalThis.HTMLElement = N;
globalThis.HTMLButtonElement = N;
globalThis.HTMLSpanElement = N;
globalThis.requestAnimationFrame = cb => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};
globalThis.ResizeObserver = class { observe(){} unobserve(){} disconnect(){} };
globalThis.localStorage = globalThis.sessionStorage;
globalThis.localStorage.removeItem = k => store.delete(k);
document.documentElement = new N('html');
document.body = new N('body');
Object.defineProperty(N.prototype, 'isConnected', { get() { let p = this; while (p.parentElement) p = p.parentElement; return p === document.body; } });
Object.defineProperty(N.prototype, 'parentNode', { get() { return this.parentElement; } });
Object.defineProperty(N.prototype, 'childElementCount', { get() { return this.kids.length; } });
Object.defineProperty(N.prototype, 'firstChild', { get() { return this.kids[0] || null; } });
// A copy, so a caller may move what it reads. Words set as textContent are a text child here too, or a move would lose them.
Object.defineProperty(N.prototype, 'childNodes', { configurable: true, get() {
  if (this._t && this.tag !== '#text') { const t = document.createTextNode(this._t); t.parentElement = this; this._t = ''; this.kids.unshift(t); }
  return [...this.kids];
} });
Object.defineProperty(N.prototype, 'clientWidth', { get() { return 640; } });
Object.defineProperty(N.prototype, 'scrollWidth', { get() { return 320; } });
N.prototype.style = null;
const origCtor = N.prototype.constructor;
const _wrap = t => {
  const n = new N(t);
  const props = {};
  n.style = { setProperty(k, v) { props[k] = String(v); }, getPropertyValue(k) { return props[k] || ''; }, _props: props };
  n.hidden = false;
  return n;
};
document.createElement = _wrap;
document.createElementNS = (_, t) => _wrap(t);
document.createTextNode = s => { const n = _wrap('#text'); n._t = String(s); return n; };
// Enhance matches() to handle tag names, :scope>, attribute presence ([data-lg]), and comma-separated selectors.
N.prototype.matches = function(sel) {
  return sel.split(',').map(x => x.trim()).filter(Boolean).some(part => {
    const clean = part.replace(/^:scope\s*>\s*/, '');
    if (clean.includes(' ')) {
      const segs = clean.split(/\s+/);
      if (!this.matches(segs[segs.length - 1])) return false;
      let p = this.parentElement;
      for (let i = segs.length - 2; i >= 0; i--) {
        while (p && !p.matches(segs[i])) p = p.parentElement;
        if (!p) return false;
        p = p.parentElement;
      }
      return true;
    }
    const tagM = clean.match(/^([a-zA-Z][\w-]*)/);
    if (tagM && this.tag.toLowerCase() !== tagM[1].toLowerCase()) return false;
    const cls = [...clean.replace(/:not\([^)]*\)|\[[^\]]*\]/g, '').matchAll(/\.([\w-]+)/g)].map(x => x[1]);
    const nots = [...clean.matchAll(/:not\(\.([\w-]+)\)/g)].map(x => x[1]);
    const eqAttrs = [...clean.matchAll(/\[([\w-]+)="([^"]*)"\]/g)];
    const hasAttrs = [...clean.replace(/\[[\w-]+="[^"]*"\]/g, '').matchAll(/\[([\w-]+)\]/g)].map(x => x[1]);
    const readAttr = k => k.startsWith('data-')
      ? this.dataset[k.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase())]
      : this.attrs[k];
    return cls.every(c => this.classList.contains(c))
      && !nots.some(c => this.classList.contains(c))
      && eqAttrs.every(([, k, v]) => readAttr(k) === v)
      && hasAttrs.every(k => readAttr(k) !== undefined);
  });
};
N.prototype.getAttribute = function(k) {
  if (k.startsWith('data-')) {
    const camel = k.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase());
    return camel in this.dataset ? this.dataset[camel] : null;
  }
  return k in this.attrs ? this.attrs[k] : null;
};
N.prototype.hasAttribute = function(k) { return this.getAttribute(k) !== null; };
N.prototype.focus = function() {};
N.prototype.getRootNode = function() { let p = this; while (p.parentElement) p = p.parentElement; return p === document.body ? document : p; };
N.prototype.cloneNode = function() {
  const c = _wrap(this.tag);
  c.attrs = { ...this.attrs };
  c.dataset = { ...this.dataset };
  c._t = this._t;
  c.hidden = this.hidden;
  for (const k of this.kids) c.append(k.cloneNode(true));
  return c;
};
const origAppend = N.prototype.append;
N.prototype.append = function(...ns) {
  for (const n of ns) {
    if (n === null || n === undefined || n === false || n === '') continue;
    if (typeof n === 'string' || typeof n === 'number') {
      const t = document.createTextNode(String(n));
      t.parentElement = this;
      this.kids.push(t);
      continue;
    }
    n.remove();
    n.parentElement = this;
    this.kids.push(n);
  }
};
Object.defineProperty(N.prototype, 'textContent', {
  get() { return this.tag === '#text' ? this._t : this._t + this.kids.map(k => k.textContent).join(''); },
  set(v) { this._t = String(v); this.kids = []; },
});
N.prototype.after = function(...ns) {
  const p = this.parentElement;
  if (!p) return;
  let idx = p.kids.indexOf(this) + 1;
  for (const n of ns) {
    if (n === null || n === undefined || n === false || n === '') continue;
    const node = typeof n === 'string' || typeof n === 'number' ? document.createTextNode(String(n)) : n;
    node.remove();
    node.parentElement = p;
    p.kids.splice(idx++, 0, node);
  }
};
N.prototype.prepend = function(...ns) {
  for (const n of [...ns].reverse()) {
    if (n === null || n === undefined || n === false || n === '') continue;
    const node = typeof n === 'string' || typeof n === 'number' ? document.createTextNode(String(n)) : n;
    node.remove();
    node.parentElement = this;
    this.kids.unshift(node);
  }
};
// As in a page: every node goes in place, in order, and a node that stands nowhere is left as it is.
N.prototype.before = function(...ns) {
  const p = this.parentElement;
  if (!p) return;
  for (const n of ns) {
    const node = n instanceof N ? n : document.createTextNode(String(n));
    if (node === this) continue;
    node.remove();
    node.parentElement = p;
    p.kids.splice(p.kids.indexOf(this), 0, node);
  }
};
N.prototype.replaceWith = function(...ns) {
  if (!this.parentElement) return;
  this.before(...ns);
  if (!ns.includes(this)) this.remove();
};
const _topbar = _wrap('div');
_topbar.className = 'topbar';
const _title = _wrap('div');
_title.className = 'page-title';
_title.append(_wrap('h1'));
_topbar.append(_title);
document.body.append(_topbar);
document.querySelector = s => document.body.querySelector(s);
document.querySelectorAll = s => s === '[data-live-pause]' ? onPage : document.body.querySelectorAll(s);
"""
)
# Home is read once it is at rest, however long that takes: every reply has come and been read, and no card waits for one.
AT_REST = r"""
let reading = 0;
const counted = async work => { reading++; try { return await work(); } finally { reading--; } };
for (const how of ['json', 'text']) {
  const read = Response.prototype[how];
  Response.prototype[how] = function () { return counted(() => read.call(this)); };
}
const turn = (ms = 0) => new Promise(done => setTimeout(done, ms));
const answers = (reply, slow = 0) => { globalThis.fetch = url => counted(async () => { if (slow) await turn(slow); return reply(url); }); };
const atRest = async page => {
  const until = performance.now() + 30000;
  // A few quiet turns: a reply just read is drawn, and its legend painted, in the next ones.
  for (let quiet = 0; quiet < 8; quiet = reading || page.querySelector('.loading') ? 0 : quiet + 1) {
    if (performance.now() > until) throw new Error(`Home never came to rest: ${reading} replies are still awaited`);
    await turn();
  }
};
"""


def render_home(
    client_modules,
    *,
    roles: list[str],
    rotas: list[dict],
    attention: list[dict] | None = None,
    review_rotas: list[dict] | None = None,
    today: str = TODAY,
    phone: bool = False,
    person_id: str | None = None,
    has_setup_gap: bool = False,
    slow_ms: int = 0,
    my_requests: list[dict] | None = None,
):
    """Run the real compiled homePage() in Node against mocked Home API responses and return a structured snapshot."""
    payload = {
        'roles': roles,
        'rotas': rotas,
        'attention': attention or [],
        'review_rotas': review_rotas if review_rotas is not None else [
            {k: w[k] for k in ('id', 'name', 'status', 'starts_on', 'ends_on', 'base_publication_id', 'outdated') if k in w}
            for w in rotas if w.get('status') == 'submitted'
        ],
        'today': today,
        'phone': phone,
        'person_id': person_id,
        'has_setup_gap': has_setup_gap,
        'slow_ms': slow_ms,
        'my_requests': my_requests or [],
    }
    script = (
        HOME_DOM
        + AT_REST
        + f"const cfg = JSON.parse(process.argv[1]);\n"
        + f"const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + f"const homeMod = await import({json.dumps((client_modules / 'home.js').as_uri())});\n"
        + r"""
// Pin departmentToday() by overriding Date.now / Intl clock via a deterministic Date subclass.
const RealDate = Date;
const fixedMs = RealDate.parse(cfg.today + 'T09:00:00Z');
globalThis.Date = class extends RealDate {
  constructor(...a) { super(...(a.length ? a : [fixedMs])); }
  static now() { return fixedMs; }
};

answers(async url => {
  const path = String(url);
  const json = body => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  if (path.startsWith('/api/home/rotas')) return json({ workspaces: cfg.rotas, limit: 100, offset: 0, has_more: false });
  if (path.startsWith('/api/home/expiring-credentials')) return json({ count: 0, groups: [] });
  if (path.startsWith('/api/home')) return json({
    attention: cfg.attention,
    rotas: cfg.rotas.length,
    review_rotas: cfg.review_rotas,
    my_requests: cfg.my_requests,
    recent_changes: [],
  });
  if (path.startsWith('/api/schedule/sessions')) return json({ shifts: [], coverage: [], findings: [], people: {}, services: {}, locations: {} });
  if (path.startsWith('/api/calendar')) return json({ events: [], people: [], pair_names: {} });
  if (path.startsWith('/api/content')) return json({ items: [] });
  if (path.startsWith('/api/events')) return json({ occurrences: [] });
  if (path.startsWith('/api/requests/all')) return json({ items: [] });
  return json({});
}, cfg.slow_ms);

const navigated = [];
const selectedWorkspaces = [];
const ctx = {
  me: {
    identity_id: 'id-1',
    person_id: cfg.person_id,
    display_name: 'Role Tester',
    roles: cfg.roles,
    organisation: { id: 'org-1', name: 'Org', timezone: 'UTC', week_start: 0 },
    department: { id: 'dept-1', name: 'Dept' },
    staff_swap_access: true,
  },
  permits: (...keys) => keys.some(k => dom.hasAccess(cfg.roles, k)),
  catalogues: {
    assignment_types: cfg.has_setup_gap ? [] : [{ id: 'at-1', name: 'Morning', active: true }],
    locations: cfg.has_setup_gap ? [] : [{ id: 'loc-1', name: 'Main', active: true }],
    services: [{ id: 'svc-1', name: 'Clinic', active: true, calendar_id: 'cal-1' }],
    people: [],
    categories: [{ id: 'cat-1', name: 'Rank A', active: true }],
  },
  navigate: p => navigated.push(p),
  setWorkspace: id => selectedWorkspaces.push(id),
  refresh: async () => {},
};
dom.setWeekStart(0, 'UTC');
const main = document.createElement('main');
main.id = 'main';
document.body.append(main);

const hooks = {
  openCatalogue: () => {},
  auditWords: () => ({ chip: 'change', verb: 'updated', what: '', colour: 'neutral' }),
  selfApproved: () => {},
  subscription: { current: () => true, open: () => {} },
  readDutyCalendar: async () => ({ events: [], pair_names: {} }),
  allowed: () => true,
  phone: cfg.phone,
  reviewCount: () => {},
};

await homeMod.homePage(ctx, main, hooks);
// Flush card fetches, showReviews redraw, and legend microtask paint().
await atRest(main);

const rotaCard = main.querySelector('.home-rota');
const footerNode = main.querySelector('.footer-status');
const needsRows = main.querySelectorAll('.home-needs-list li').map(li => ({
  key: li.dataset.need || '',
  text: li.textContent.trim(),
}));

let rota = null;
if (rotaCard) {
  const legendNode = rotaCard.querySelector('.view-legend');
  const legendEntries = legendNode && !legendNode.hidden
    ? legendNode.querySelectorAll('li[data-lg-entry]').map(li => ({
        entry: li.getAttribute('data-lg-entry'),
        key: li.dataset.lgK,
        swatchClass: li.kids[0]?.className || '',
        label: li.querySelector('.lg-words')?.textContent || '',
      }))
    : [];
  const stampedMarks = rotaCard.querySelectorAll('[data-lg]')
    .filter(n => !n.closest('.view-legend'))
    .map(n => ({
      cls: n.className,
      lg: n.getAttribute('data-lg'),
      from: n.style.getPropertyValue('--from'),
      fill: n.style.getPropertyValue('--fill'),
    }));
  const unstampedMarks = rotaCard.querySelectorAll('.fill, .home-now')
    .filter(n => !n.closest('.view-legend') && !n.hasAttribute('data-lg'))
    .map(n => ({ cls: n.className, fill: n.style.getPropertyValue('--fill') }));
  const months = rotaCard.querySelectorAll('.home-month').map(m => {
    const head = m.querySelector('.home-month-head');
    const btns = m.querySelectorAll('button').map(b => ({ text: b.textContent.trim(), label: b.getAttribute('aria-label') || '' }));
    const badges = m.querySelectorAll('.badge').map(b => ({
      cls: b.className,
      text: b.textContent.trim(),
      icon: b.querySelector('.icon')?.getAttribute('data-icon') || null,
    }));
    const fills = m.querySelectorAll('.home-bar .fill').map(f => ({
      cls: f.className,
      from: f.style.getPropertyValue('--from'),
      fill: f.style.getPropertyValue('--fill'),
      lg: f.getAttribute('data-lg'),
    }));
    const nowTick = m.querySelector('.home-now');
    const srNotes = m.querySelectorAll('.sr-only').map(s => s.textContent.trim());
    const stateNode = m.querySelector('.home-month-state');
    return {
      month: m.dataset.month,
      heading: head?.querySelector('strong')?.textContent || '',
      headCount: m.querySelectorAll('.home-month-head').length,
      barCount: m.querySelectorAll('.home-bar').length,
      stateCount: m.querySelectorAll('.home-month-state').length,
      badgeCount: badges.length,
      stateText: stateNode ? stateNode.textContent.trim() : '',
      badges,
      buttons: btns,
      fills,
      hasTodayTick: !!nowTick,
      todayTickLg: nowTick?.getAttribute('data-lg') || null,
      srNotes,
      fullText: m.textContent.trim(),
    };
  });
  const outside = rotaCard.querySelectorAll('.home-review-months li').map(li => ({
    text: li.textContent.trim(),
    badges: li.querySelectorAll('.badge').map(b => ({ cls: b.className, text: b.textContent.trim() })),
    buttons: li.querySelectorAll('button').map(b => ({ text: b.textContent.trim(), label: b.getAttribute('aria-label') || '' })),
  }));
  const emptyText = rotaCard.querySelector('.home-none')?.textContent?.trim() || '';
  rota = {
    emptyText,
    months,
    outside,
    legendLabel: legendNode?.getAttribute('aria-label') || null,
    legendHidden: legendNode ? legendNode.hidden : true,
    legendEntries,
    stampedMarks,
    unstampedMarks,
  };
}

console.log(JSON.stringify({
  hasRotaCard: !!rotaCard,
  footer: footerNode ? footerNode.textContent.trim() : '',
  needs: needsRows,
  requests: main.querySelectorAll('.home-request-list li').map(li => ({
    text: li.textContent.trim(), badge: li.querySelector('.badge')?.textContent.trim() || '' })),
  rota,
  navigated,
  selectedWorkspaces,
}));
process.exit(0);
"""
    )
    done = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, timeout=20,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def _rota(
    rid: str,
    name: str,
    status: str,
    starts_on: str,
    ends_on: str,
    *,
    outdated: bool = False,
    fresh: bool = True,
    checked: bool = True,
    places_needed: int = 10,
    places_filled: int = 5,
    places_open: int = 0,
    sessions_with_gaps: int = 0,
    session_count: int = 4,
    base_publication_id: str | None = None,
    fix_summary: dict | None = None,
    proposal: dict | None = None,
):
    summary = {
        'session_count': session_count,
        'places_needed': places_needed,
        'places_filled': places_filled,
        'places_open': places_open,
        'sessions_with_gaps': sessions_with_gaps,
        'fix_list': {'summary': fix_summary or {'must': 0, 'could': 0, 'checked_at': None}},
    }
    row = {
        'id': rid,
        'name': name,
        'status': status,
        'starts_on': starts_on,
        'ends_on': ends_on,
        'base_publication_id': base_publication_id,
        'outdated': outdated,
        'health': {'fresh': fresh, 'checked': checked, 'summary': summary},
    }
    if proposal is not None:
        row['proposal'] = proposal
    return row


def _assert_legend_bijection(rota_snapshot: dict):
    """Every drawn bar fill and today tick is stamped and matches the visible legend 1-to-1."""
    assert rota_snapshot['unstampedMarks'] == [], f"Unstamped marks in Rota strip: {rota_snapshot['unstampedMarks']}"
    stamped = {m['lg'] for m in rota_snapshot['stampedMarks']}
    entries = {e['entry'] for e in rota_snapshot['legendEntries']}
    assert stamped == entries, f'Legend mismatch: stamped={sorted(stamped)} entries={sorted(entries)}'
    if entries:
        assert rota_snapshot['legendHidden'] is False
        assert rota_snapshot['legendLabel'] == 'Rota key'
        for entry in rota_snapshot['legendEntries']:
            assert entry['label'].strip(), entry
            assert entry['swatchClass'].strip(), entry


@pytest.mark.parametrize('roles', [
    ['staff'],
    ['admin'],
    ['credentialer'],
    ['operator'],
    ['installation_admin'],
    ['staff', 'credentialer'],
])
def test_non_planner_roles_never_see_the_rota_strip_or_draft_footer(client_modules, roles):
    rotas = [
        _rota('pub-1', 'Oct published', 'published', '2026-10-01', '2026-11-01'),
        _rota('draft-1', 'Nov draft', 'draft', '2026-11-01', '2026-12-01', fresh=False, checked=True),
    ]
    out = render_home(client_modules, roles=roles, rotas=rotas)
    assert out['hasRotaCard'] is False
    assert out['footer'] == ''


@pytest.mark.parametrize('roles', [
    ['auditor'],
    ['programme_lead'],
    ['approver'],
    ['admin', 'approver'],
    ['approver', 'programme_lead'],
    ['staff', 'auditor'],
])
def test_read_only_roles_never_see_draft_workflow_wording_controls_bars_or_legend(client_modules, roles):
    """Criterion 2 & 3: read-only roles see published facts only when a month holds unsubmitted drafts
    (standalone or overlapping a publication), with zero draft wording, zero draft bars, zero draft controls,
    zero draft legend entries, and 'Not published' rather than 'Not started'."""
    rotas = [
        _rota('pub-sep', 'Sep published', 'published', '2026-09-01', '2026-10-01'),
        _rota('pub-oct', 'Oct published', 'published', '2026-10-01', '2026-11-01'),
        _rota('draft-oct', 'Oct amendment draft', 'draft', '2026-10-05', '2026-10-12', base_publication_id='pub-oct'),
        _rota('draft-nov', 'Nov planner draft', 'draft', '2026-11-01', '2026-12-01', places_needed=10, places_filled=6),
    ]
    out = render_home(client_modules, roles=roles, rotas=rotas)
    assert out['hasRotaCard'] is True
    assert out['footer'] == ''
    rota = out['rota']
    _assert_legend_bijection(rota)
    months = {m['month']: m for m in rota['months']}
    assert list(months) == ['2026-09', '2026-10', '2026-11', '2026-12']

    # Published months: published facts only; overlapping draft amendment is completely invisible.
    for key in ('2026-09', '2026-10'):
        assert months[key]['stateText'] == 'Published', (roles, key, months[key])
        assert months[key]['buttons'] == []
        assert months[key]['badges'] == []
        assert all('published' in f['cls'] for f in months[key]['fills'])

    # Unpublished future months (one with a hidden draft, one empty): read 'Not published', never 'Draft' or 'Not started'.
    for key in ('2026-11', '2026-12'):
        assert months[key]['stateText'] == 'Not published', (roles, key, months[key])
        assert months[key]['buttons'] == []
        assert months[key]['badges'] == []
        assert months[key]['fills'] == []

    # Zero draft text anywhere in the card, and legend only lists marks drawn for this role (Published + Today).
    all_text = ' '.join(m['fullText'] for m in rota['months'])
    assert 'draft' not in all_text.lower(), (roles, all_text)
    assert 'not started' not in all_text.lower(), (roles, all_text)
    assert 'needs a check' not in all_text.lower(), (roles, all_text)
    assert [e['key'] for e in rota['legendEntries']] == ['published', 'today']
    assert [e['label'] for e in rota['legendEntries']] == ['Published', 'Today']
    assert months['2026-10']['srNotes'] == ['Published', 'Today, 15 Oct']  # its bar and the key say Published; a screen reader hears it


@pytest.mark.parametrize('roles', [['auditor'], ['programme_lead'], ['approver']])
def test_read_only_roles_with_only_unsubmitted_drafts_see_no_rota_yet(client_modules, roles):
    rotas = [_rota('draft-nov', 'Private draft', 'draft', '2026-11-01', '2026-12-01')]
    out = render_home(client_modules, roles=roles, rotas=rotas)
    assert out['hasRotaCard'] is True
    assert out['rota']['emptyText'] == 'No rota yet.'
    assert out['rota']['months'] == []
    assert out['rota']['legendEntries'] == []
    assert out['footer'] == ''


def test_read_only_roles_see_review_and_approved_states_with_labelled_marks_even_when_draft_precedes_them(client_modules):
    """Criterion 2 & 3: submitted, approved, and outdated rotas render with distinct labelled marks, badges,
    and matching legend entries — never draft fill bars, never % filled / needs a check, and never hidden by an earlier draft."""
    rotas = [
        _rota('pub-sep', 'Sep published', 'published', '2026-09-01', '2026-10-01'),
        # An earlier draft in Oct must NOT hide Oct's submitted review for non-coordinators.
        _rota('draft-oct-early', 'Early Oct draft', 'draft', '2026-10-01', '2026-10-05'),
        _rota('sub-oct', 'Oct submitted rota', 'submitted', '2026-10-06', '2026-10-20', fresh=False, checked=True),
        _rota('app-nov', 'Nov approved rota', 'approved', '2026-11-01', '2026-12-01', fresh=False, checked=True),
        _rota('out-dec', 'Dec stale approved', 'approved', '2026-12-01', '2027-01-01', outdated=True, fresh=False, checked=True),
    ]

    # 1. Approver who can review sub-oct and publish app-nov (but cannot act on outdated approved out-dec).
    approver = render_home(
        client_modules,
        roles=['approver'],
        rotas=rotas,
        attention=[{'key': 'reviews', 'count': 1, 'rota_id': 'sub-oct', 'rota_ids': ['sub-oct'], 'rota_name': 'Oct submitted rota', 'rotas': 1}],
    )
    assert approver['footer'] == ''
    _assert_legend_bijection(approver['rota'])
    am = {m['month']: m for m in approver['rota']['months']}
    assert am['2026-09']['stateText'] == 'Published'
    assert am['2026-10']['stateText'] == 'Oct submitted rota'
    assert am['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert am['2026-10']['buttons'] == [{'text': 'Review', 'label': 'Review Oct submitted rota'}]
    assert [f['cls'] for f in am['2026-10']['fills']] == ['fill review']
    assert am['2026-11']['stateText'] == 'Nov approved rota'
    assert am['2026-11']['badges'] == [{'cls': 'badge ok', 'text': 'Approved', 'icon': None}]
    assert am['2026-11']['buttons'] == [{'text': 'Open', 'label': 'Open Nov approved rota'}]
    assert [f['cls'] for f in am['2026-11']['fills']] == ['fill approved']
    assert am['2026-12']['stateText'] == ''
    assert am['2026-12']['badges'] == [{'cls': 'badge warn', 'text': 'Needs resubmitting', 'icon': None}]
    assert am['2026-12']['buttons'] == []  # approver cannot reopen outdated approved rota
    assert [f['cls'] for f in am['2026-12']['fills']] == ['fill outdated']
    for m in approver['rota']['months']:
        assert 'draft' not in m['fullText'].lower()
        assert 'needs a check' not in m['fullText'].lower()
        assert '% filled' not in m['fullText'].lower()
    assert [e['key'] for e in approver['rota']['legendEntries']] == ['published', 'review', 'outdated', 'approved', 'today']
    assert [e['label'] for e in approver['rota']['legendEntries']] == [
        'Published', 'Waiting for approval', 'Needs resubmitting', 'Approved', 'Today',
    ]

    # 2. Auditor (pure read-only across all review states: waiting rota named with info/clock badge, zero action buttons, zero drafts).
    auditor = render_home(client_modules, roles=['auditor'], rotas=rotas)
    assert auditor['footer'] == ''
    _assert_legend_bijection(auditor['rota'])
    um = {m['month']: m for m in auditor['rota']['months']}
    assert um['2026-10']['stateText'] == 'Oct submitted rota'
    assert um['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert um['2026-11']['badges'] == [{'cls': 'badge ok', 'text': 'Approved', 'icon': None}]
    assert um['2026-12']['badges'] == [{'cls': 'badge warn', 'text': 'Needs resubmitting', 'icon': None}]
    assert all(m['buttons'] == [] for m in auditor['rota']['months'])
    assert [e['key'] for e in auditor['rota']['legendEntries']] == ['published', 'review', 'outdated', 'approved', 'today']

    # 3. Programme lead (can review sub-oct, read-only on approved/outdated).
    prog = render_home(
        client_modules,
        roles=['programme_lead'],
        rotas=rotas,
        attention=[{'key': 'reviews', 'count': 1, 'rota_id': 'sub-oct', 'rota_ids': ['sub-oct'], 'rota_name': 'Oct submitted rota', 'rotas': 1}],
    )
    assert prog['footer'] == ''
    _assert_legend_bijection(prog['rota'])
    pm = {m['month']: m for m in prog['rota']['months']}
    assert pm['2026-10']['buttons'] == [{'text': 'Review', 'label': 'Review Oct submitted rota'}]
    assert pm['2026-11']['buttons'] == []
    assert pm['2026-11']['badges'] == [{'cls': 'badge ok', 'text': 'Approved', 'icon': None}]
    assert pm['2026-12']['buttons'] == []
    assert pm['2026-12']['badges'] == [{'cls': 'badge warn', 'text': 'Needs resubmitting', 'icon': None}]


def test_coordinator_avoids_repeated_planning_facts_across_strip_attention_and_footer(client_modules):
    """Criterion 1 & 3: coordinator strip, Needs you, and footer never repeat stale check status,
    no-staffing-minimum text, empty draft names, or non-draft review status."""
    # Case A: Filled draft (50%) + stale draft (needs a check) + published month.
    out_a = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[
            _rota('pub-oct', 'Oct pub', 'published', '2026-10-01', '2026-11-01'),
            _rota('draft-nov', 'Nov stale draft', 'draft', '2026-11-01', '2026-12-01', fresh=False, checked=True),
            _rota('draft-dec', 'Dec half draft', 'draft', '2026-12-01', '2027-01-01', fresh=True, places_needed=10, places_filled=5),
        ],
        attention=[{'key': 'unchecked', 'count': 1, 'rota_id': 'draft-nov', 'rota_name': 'Nov stale draft', 'rotas': 1, 'checked': False}],
    )
    _assert_legend_bijection(out_a['rota'])
    ma = {m['month']: m for m in out_a['rota']['months']}
    # Stale check text appears in Needs you and footer, NOT repeated in the month strip.
    assert 'needs a check' in out_a['needs'][0]['text'].lower()
    assert 'needs a check' not in ma['2026-11']['fullText'].lower()
    assert ma['2026-11']['stateText'] == 'Draft · Nov stale draft'
    assert [f['cls'] for f in ma['2026-11']['fills']] == ['fill draft unknown']
    assert out_a['footer'] == 'November draft · needs a check'
    # Filled draft shows % filled and solid draft bar; legend matches all 4 drawn marks.
    assert ma['2026-12']['stateText'] == 'Draft · Dec half draft · 50% filled'
    assert [f['cls'] for f in ma['2026-12']['fills']] == ['fill draft']
    assert [e['key'] for e in out_a['rota']['legendEntries']] == ['published', 'draft', 'draft-unknown', 'today']

    # Case B: Fresh draft with no staffing minimum set -> strip says it once, footer stays empty.
    out_b = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[_rota('draft-nov', 'No min draft', 'draft', '2026-11-01', '2026-12-01', fresh=True, places_needed=0, places_filled=0, places_open=0, sessions_with_gaps=0, session_count=3)],
    )
    _assert_legend_bijection(out_b['rota'])
    mb = {m['month']: m for m in out_b['rota']['months']}
    assert mb['2026-11']['stateText'] == 'Draft · No min draft · no staffing minimum set'
    assert out_b['footer'] == ''

    # Case C: Empty draft (0 sessions, fresh) -> strip names it, footer stays empty (no bare "November draft").
    out_c = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[_rota('draft-nov', 'Blank draft', 'draft', '2026-11-01', '2026-12-01', fresh=True, places_needed=0, places_filled=0, session_count=0)],
    )
    _assert_legend_bijection(out_c['rota'])
    cm = next(m for m in out_c['rota']['months'] if m['month'] == '2026-11')
    assert cm['fills'] == []
    assert 'draft-unknown' not in {entry['key'] for entry in out_c['rota']['legendEntries']}
    assert out_c['footer'] == ''

    # Case D: Coordinator with ONLY submitted/approved rotas (no draft) -> footer stays empty, no draft bar, no % filled.
    out_d = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[
            _rota('sub-oct', 'Oct submitted', 'submitted', '2026-10-01', '2026-11-01'),
            _rota('app-nov', 'Nov approved', 'approved', '2026-11-01', '2026-12-01', fresh=True, places_needed=10, places_filled=10),
            _rota('out-dec', 'Dec stale approved', 'approved', '2026-12-01', '2027-01-01', outdated=True, fresh=False, checked=True),
        ],
    )
    _assert_legend_bijection(out_d['rota'])
    md = {m['month']: m for m in out_d['rota']['months']}
    assert out_d['footer'] == ''
    assert md['2026-10']['stateText'] == 'Oct submitted'
    assert md['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert md['2026-11']['badges'] == [{'cls': 'badge ok', 'text': 'Approved', 'icon': None}]
    assert md['2026-11']['buttons'] == [{'text': 'Open', 'label': 'Open Nov approved'}]
    assert md['2026-12']['badges'] == [{'cls': 'badge warn', 'text': 'Needs resubmitting', 'icon': None}]
    assert md['2026-12']['buttons'] == [{'text': 'Open', 'label': 'Open Dec stale approved'}]  # coordinator can reopen
    assert all('draft' not in f['cls'] for m in out_d['rota']['months'] for f in m['fills'])
    assert all('% filled' not in m['fullText'] and 'needs a check' not in m['fullText'].lower() for m in out_d['rota']['months'])
    assert [e['key'] for e in out_d['rota']['legendEntries']] == ['review', 'outdated', 'approved', 'today']

    # Case E: Draft with 0% filled -> strip shows 0% filled, footer shows 0%, no zero-width fill mark in legend.
    out_e = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[_rota('draft-nov', 'Zero filled', 'draft', '2026-11-01', '2026-12-01', fresh=True, places_needed=4, places_filled=0)],
    )
    _assert_legend_bijection(out_e['rota'])
    me = {m['month']: m for m in out_e['rota']['months']}
    assert me['2026-11']['stateText'] == 'Draft · Zero filled · 0% filled'
    assert me['2026-11']['fills'] == []
    assert out_e['footer'] == 'November draft 0%'
    assert [e['key'] for e in out_e['rota']['legendEntries']] == ['today']

    # Case F: Draft whose check is running -> footer uses summaryCheckWords ('Checking the rota'), strip omits check words.
    out_f = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[_rota('draft-nov', 'Checking draft', 'draft', '2026-11-01', '2026-12-01', fresh=False, checked=True,
                     fix_summary={'must': 0, 'could': 0, 'checking': True, 'check_status': 'running', 'check_queued_at': None})],
    )
    _assert_legend_bijection(out_f['rota'])
    mf = {m['month']: m for m in out_f['rota']['months']}
    assert mf['2026-11']['stateText'] == 'Draft · Checking draft'
    assert out_f['footer'] == 'November draft · Checking the rota'


def test_multi_role_coordinator_approver_keeps_review_and_draft_distinct_without_footer_leak(client_modules):
    """Multi-role coordinator+approver (and admin+coordinator+approver): submitted review shows Review + review mark,
    draft shows Open + draft mark, and published+amendment keeps published bar + review badge."""
    rotas = [
        _rota('pub-oct', 'Oct published', 'published', '2026-10-01', '2026-11-01'),
        _rota('amd-oct', 'Oct amendment', 'submitted', '2026-10-10', '2026-10-20', base_publication_id='pub-oct'),
        _rota('sub-nov', 'Nov submitted', 'submitted', '2026-11-01', '2026-12-01'),
        _rota('draft-dec', 'Dec draft', 'draft', '2026-12-01', '2027-01-01', fresh=True, places_needed=10, places_filled=8),
    ]
    out = render_home(
        client_modules,
        roles=['admin', 'coordinator', 'approver'],
        rotas=rotas,
        attention=[{'key': 'reviews', 'count': 2, 'rota_id': 'amd-oct', 'rota_ids': ['amd-oct', 'sub-nov'], 'rota_name': 'Oct amendment', 'rotas': 2}],
    )
    _assert_legend_bijection(out['rota'])
    m = {x['month']: x for x in out['rota']['months']}
    # Oct: published bar + Published · Oct amendment + Waiting for approval badge + Review button.
    assert [f['cls'] for f in m['2026-10']['fills']] == ['fill published']
    assert m['2026-10']['stateText'] == 'Published · Oct amendment'
    assert m['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert m['2026-10']['buttons'] == [{'text': 'Review', 'label': 'Review Oct amendment'}]
    # Nov: review bar + Nov submitted + Waiting for approval badge + Review button (never draft bar).
    assert [f['cls'] for f in m['2026-11']['fills']] == ['fill review']
    assert m['2026-11']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    # Dec: draft bar + 80% filled + Open; footer speaks only of the Dec draft.
    assert [f['cls'] for f in m['2026-12']['fills']] == ['fill draft']
    assert m['2026-12']['stateText'] == 'Draft · Dec draft · 80% filled'
    assert out['footer'] == 'December draft 80%'
    assert [e['key'] for e in out['rota']['legendEntries']] == ['published', 'draft', 'review', 'today']


def test_one_slot_per_month_and_outside_window_submitted_rotas(client_modules):
    """Criterion 3: exactly 4 month columns (one head, one bar, at most one state line and one badge each),
    plus one concise line per outside-window submitted rota."""
    rotas = [
        _rota('pub-oct', 'Oct pub', 'published', '2026-10-01', '2026-11-01'),
        _rota('sub-nov-1', 'Nov A', 'submitted', '2026-11-01', '2026-11-15'),
        _rota('sub-nov-2', 'Nov B', 'submitted', '2026-11-16', '2026-12-01'),
    ]
    outside = [
        {'id': 'far-1', 'name': 'March review', 'status': 'submitted', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01', 'base_publication_id': None, 'outdated': False},
        {'id': 'far-2', 'name': 'April stale', 'status': 'submitted', 'starts_on': '2027-04-01', 'ends_on': '2027-05-01', 'base_publication_id': None, 'outdated': True},
    ]
    out = render_home(
        client_modules,
        roles=['approver'],
        rotas=rotas,
        review_rotas=[*rotas[1:], *outside],
        attention=[{'key': 'reviews', 'count': 2, 'rota_id': 'sub-nov-1', 'rota_ids': ['sub-nov-1', 'sub-nov-2'], 'rota_name': 'Nov A', 'rotas': 2}],
    )
    _assert_legend_bijection(out['rota'])
    assert len(out['rota']['months']) == 4
    for m in out['rota']['months']:
        assert m['headCount'] == 1
        assert m['barCount'] == 1
        assert m['stateCount'] <= 1
        assert m['badgeCount'] <= 1
    nov = next(m for m in out['rota']['months'] if m['month'] == '2026-11')
    assert nov['stateText'] == 'Nov A · +1 rota to review'
    assert nov['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert len(out['rota']['outside']) == 2
    assert out['rota']['outside'][0]['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval'}]
    assert out['rota']['outside'][1]['badges'] == [{'cls': 'badge warn', 'text': 'Needs resubmitting'}]


def test_partial_published_month_proposals_amendment_footer_and_phone_scope(client_modules):
    """Edge cases: partial published ranges with overlapping drafts, auto-schedule proposals,
    amendment vs main draft footer priority, past-month drafts, and phone Home hiding the strip."""
    # 1. Partial published Oct + overlapping draft + superseded/ready proposals: coordinator sees them, auditor does not.
    rotas = [
        _rota('pub-oct', 'Half Oct', 'published', '2026-10-15', '2026-11-01'),
        _rota('draft-oct', 'Oct amendment', 'draft', '2026-10-16', '2026-10-20', base_publication_id='pub-oct', fresh=True, places_needed=10, places_filled=4),
        _rota('draft-nov', 'Nov ready proposal', 'draft', '2026-11-01', '2026-12-01', fresh=True, places_needed=10, places_filled=7, proposal={'id': 'j1', 'currency': 'current'}),
        _rota('draft-dec', 'Dec superseded', 'draft', '2026-12-01', '2027-01-01', fresh=True, places_needed=10, places_filled=3, proposal={'id': 'j2', 'currency': 'superseded'}),
    ]
    coord = render_home(client_modules, roles=['coordinator'], rotas=rotas)
    _assert_legend_bijection(coord['rota'])
    cm = {m['month']: m for m in coord['rota']['months']}
    assert cm['2026-09']['stateText'] == 'Not published'  # past month before a published month
    assert cm['2026-10']['stateText'].startswith('Published 15–31 Oct · draft · Oct amendment')
    assert [f['cls'] for f in cm['2026-10']['fills']] == ['fill published']
    assert 'proposal ready' in cm['2026-11']['stateText']
    assert cm['2026-11']['buttons'] == [{'text': 'Review', 'label': 'Review the auto-schedule proposal for Nov ready proposal'}]
    assert cm['2026-12']['badges'] == [{'cls': 'badge', 'text': 'Replaced by a newer run', 'icon': None}]
    assert cm['2026-12']['buttons'] == [{'text': 'Review latest run', 'label': 'Review latest run for Dec superseded'}]
    # Main draft (Nov) beats amendment draft (Oct) in coordinator footer.
    assert coord['footer'] == 'November draft 70%'

    # Same data for auditor: partial published range only, zero drafts/proposals, no footer.
    aud = render_home(client_modules, roles=['auditor'], rotas=rotas)
    _assert_legend_bijection(aud['rota'])
    am = {m['month']: m for m in aud['rota']['months']}
    assert am['2026-09']['stateText'] == 'Not published'
    assert am['2026-10']['stateText'] == 'Published 15–31 Oct'
    assert am['2026-11']['stateText'] == 'Not published'
    assert am['2026-12']['stateText'] == 'Not published'
    assert all(m['buttons'] == [] and m['badges'] == [] for m in aud['rota']['months'])
    assert aud['footer'] == ''
    assert [e['key'] for e in aud['rota']['legendEntries']] == ['published', 'today']

    # 2. Past-month draft alone never populates footer; amendment draft alone DOES populate footer.
    past_only = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[_rota('draft-sep', 'Old Sep draft', 'draft', '2026-09-01', '2026-10-01', fresh=True, places_needed=10, places_filled=5)],
    )
    _assert_legend_bijection(past_only['rota'])
    assert past_only['footer'] == ''

    amend_only = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[
            _rota('pub-oct', 'Oct pub', 'published', '2026-10-01', '2026-11-01'),
            _rota('draft-oct', 'Oct amendment', 'draft', '2026-10-16', '2026-10-20', base_publication_id='pub-oct', fresh=True, places_needed=10, places_filled=4),
        ],
    )
    _assert_legend_bijection(amend_only['rota'])
    assert amend_only['footer'] == 'October draft 40%'

    # 3. Published month with submitted amendment waiting on someone else names it with the info/clock badge.
    pub_with_review = render_home(
        client_modules,
        roles=['auditor'],
        rotas=[
            _rota('pub-oct', 'Oct pub', 'published', '2026-10-01', '2026-11-01'),
            _rota('amd-oct', 'Oct amendment', 'submitted', '2026-10-10', '2026-10-15', base_publication_id='pub-oct'),
        ],
    )
    _assert_legend_bijection(pub_with_review['rota'])
    pm = {m['month']: m for m in pub_with_review['rota']['months']}
    assert pm['2026-10']['stateText'] == 'Published · Oct amendment'
    assert pm['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert [f['cls'] for f in pm['2026-10']['fills']] == ['fill published']
    assert [e['key'] for e in pub_with_review['rota']['legendEntries']] == ['published', 'today']

    # 4. Phone Home never renders the rota strip or draft footer status for any role.
    for role in ('coordinator', 'approver', 'programme_lead', 'auditor'):
        phone = render_home(client_modules, roles=[role], rotas=rotas, phone=True)
        assert phone['hasRotaCard'] is False
        assert phone['footer'] == ''


def test_waiting_rotas_named_when_unactionable_and_counted_when_actionable(client_modules):
    """D-291 (issue 245): name the reader's actionable rota first and summarize other waiting rotas as a count;
    when nothing is actionable in a month, name the waiting rota with the info/clock waiting-for-approval badge."""
    # 1. Approver with actionable review(s) alongside rota(s) waiting on someone else.
    approver_mixed = render_home(
        client_modules,
        roles=['approver'],
        rotas=[
            _rota('pub-sep', 'Sep published', 'published', '2026-09-01', '2026-10-01'),
            _rota('wait-oct', 'Oct already reviewed', 'submitted', '2026-10-01', '2026-10-10'),
            _rota('rev-oct', 'Oct ready for review', 'submitted', '2026-10-11', '2026-10-20'),
            _rota('rev-nov-1', 'Nov review A', 'submitted', '2026-11-01', '2026-11-10'),
            _rota('rev-nov-2', 'Nov review B', 'submitted', '2026-11-11', '2026-11-20'),
            _rota('wait-nov-1', 'Nov waiting X', 'submitted', '2026-11-21', '2026-11-25'),
            _rota('wait-nov-2', 'Nov waiting Y', 'submitted', '2026-11-26', '2026-12-01'),
        ],
        attention=[{
            'key': 'reviews',
            'count': 3,
            'rota_id': 'rev-oct',
            'rota_ids': ['rev-oct', 'rev-nov-1', 'rev-nov-2'],
            'rota_name': 'Oct ready for review',
            'rotas': 3,
        }],
    )
    _assert_legend_bijection(approver_mixed['rota'])
    am = {m['month']: m for m in approver_mixed['rota']['months']}
    assert am['2026-09']['stateText'] == 'Published'
    assert am['2026-09']['badges'] == []
    assert am['2026-10']['stateText'] == 'Oct ready for review · +1 rota waiting'
    assert am['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert am['2026-10']['buttons'] == [{'text': 'Review', 'label': 'Review Oct ready for review'}]
    assert am['2026-11']['stateText'] == 'Nov review A · +1 rota to review · +2 rotas waiting'
    assert am['2026-11']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert am['2026-11']['buttons'] == [{'text': 'Review', 'label': 'Review Nov review A'}]
    assert am['2026-12']['stateText'] == 'Not published'
    assert am['2026-12']['badges'] == []

    # 2. Coordinator with actionable draft + waiting rota, actionable approved + waiting rota, and waiting-only month.
    coord_mixed = render_home(
        client_modules,
        roles=['coordinator'],
        rotas=[
            _rota('pub-sep', 'Sep pub', 'published', '2026-09-01', '2026-10-01'),
            _rota('wait-oct', 'Oct waiting rota', 'submitted', '2026-10-01', '2026-11-01'),
            _rota('draft-nov', 'Nov active draft', 'draft', '2026-11-01', '2026-11-15', fresh=True, places_needed=10, places_filled=5),
            _rota('wait-nov', 'Nov submitted rota', 'submitted', '2026-11-16', '2026-12-01'),
            _rota('app-dec', 'Dec approved rota', 'approved', '2026-12-01', '2026-12-15'),
            _rota('wait-dec-1', 'Dec waiting A', 'submitted', '2026-12-16', '2026-12-22'),
            _rota('wait-dec-2', 'Dec waiting B', 'submitted', '2026-12-23', '2027-01-01'),
        ],
    )
    _assert_legend_bijection(coord_mixed['rota'])
    cm = {m['month']: m for m in coord_mixed['rota']['months']}
    assert cm['2026-09']['stateText'] == 'Published'
    assert cm['2026-10']['stateText'] == 'Oct waiting rota'
    assert cm['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
    assert cm['2026-10']['buttons'] == []
    assert [f['cls'] for f in cm['2026-10']['fills']] == ['fill review']
    assert cm['2026-11']['stateText'] == 'Draft · Nov active draft · 50% filled · +1 rota waiting'
    assert cm['2026-11']['badges'] == []
    assert cm['2026-11']['buttons'] == [{'text': 'Open', 'label': 'Open Nov active draft'}]
    assert [f['cls'] for f in cm['2026-11']['fills']] == ['fill draft']
    assert cm['2026-12']['stateText'] == 'Dec approved rota · +2 rotas waiting'
    assert cm['2026-12']['badges'] == [{'cls': 'badge ok', 'text': 'Approved', 'icon': None}]
    assert cm['2026-12']['buttons'] == [{'text': 'Open', 'label': 'Open Dec approved rota'}]
    assert coord_mixed['footer'] == 'November draft 50%'

    # 3. Nothing actionable in a month with 1 or >1 waiting rotas (unpublished, published+amendment, and outdated submitted).
    for role in ('coordinator', 'approver', 'programme_lead', 'auditor'):
        waiting_only = render_home(
            client_modules,
            roles=[role],
            rotas=[
                _rota('pub-sep', 'Sep pub', 'published', '2026-09-01', '2026-10-01'),
                _rota('amd-sep-1', 'Sep amendment A', 'submitted', '2026-09-10', '2026-09-15', base_publication_id='pub-sep'),
                _rota('amd-sep-2', 'Sep amendment B', 'submitted', '2026-09-16', '2026-09-20', base_publication_id='pub-sep'),
                _rota('wait-oct', 'Oct waiting solo', 'submitted', '2026-10-01', '2026-11-01'),
                _rota('wait-nov-1', 'Nov waiting first', 'submitted', '2026-11-01', '2026-11-15'),
                _rota('wait-nov-2', 'Nov waiting second', 'submitted', '2026-11-16', '2026-12-01'),
                _rota('out-dec', 'Dec stale submitted', 'submitted', '2026-12-01', '2027-01-01', outdated=True),
            ],
        )
        _assert_legend_bijection(waiting_only['rota'])
        wm = {m['month']: m for m in waiting_only['rota']['months']}
        assert wm['2026-09']['stateText'] == 'Published · Sep amendment A · +1 rota waiting'
        assert wm['2026-09']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
        assert [f['cls'] for f in wm['2026-09']['fills']] == ['fill published']
        assert wm['2026-10']['stateText'] == 'Oct waiting solo'
        assert wm['2026-10']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
        assert [f['cls'] for f in wm['2026-10']['fills']] == ['fill review']
        assert wm['2026-11']['stateText'] == 'Nov waiting first · +1 rota waiting'
        assert wm['2026-11']['badges'] == [{'cls': 'badge info', 'text': 'Waiting for approval', 'icon': 'clock'}]
        assert [f['cls'] for f in wm['2026-11']['fills']] == ['fill review']
        # Outdated submitted rota stays Needs resubmitting (warn, no clock), never Waiting for approval.
        assert wm['2026-12']['badges'] == [{'cls': 'badge warn', 'text': 'Needs resubmitting', 'icon': None}]
        assert [f['cls'] for f in wm['2026-12']['fills']] == ['fill outdated']
        assert all(m['buttons'] == [] for m in waiting_only['rota']['months'])
        assert waiting_only['footer'] == ''


def test_home_rota_strip_keys_every_bar_mark_and_styles_review_states():
    """Issue 288 (D-161/D-162): Home's Rota strip filters drafts through actsOn, draws every bar/today mark
    through the shared legend(), and pairs review/approved/outdated bar marks with matching legend swatches."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    css = (root / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
    home = (root / 'apps/web/src/home.ts').read_text(encoding='utf-8')

    assert "actsOn('draft',roles)" in home
    assert "legend('Rota key')" in home
    assert '.home-rota .view-legend' in css
    for cls in ('.home-bar>.fill.review', '.home-bar>.fill.outdated', '.home-bar>.fill.approved'):
        assert cls in css, cls
    for swatch in (
        '.lg-swatch.lg-rota-published',
        '.lg-swatch.lg-rota-draft',
        '.lg-swatch.lg-rota-draft-unknown',
        '.lg-swatch.lg-rota-review',
        '.lg-swatch.lg-rota-outdated',
        '.lg-swatch.lg-rota-approved',
        '.lg-swatch.lg-rota-today',
    ):
        assert swatch in css, swatch


def test_the_strip_shows_its_months_however_slow_the_replies_are(client_modules):
    """Home is read when it is at rest, not after a number of turns: a busy computer read it before its rotas had come. Here the
    replies come only after a card already shows that it waits."""
    seen = render_home(client_modules, roles=['approver'], rotas=[_rota('pub-sep', 'Sep pub', 'published', '2026-09-01', '2026-10-01')], slow_ms=450)
    assert {m['month']: m['stateText'] for m in seen['rota']['months']}['2026-09'] == 'Published'


def test_the_shared_page_moves_children_into_a_replacement_as_a_browser_does():
    """dom.ts swaps a wrapper by spreading its childNodes into a new one: same nodes, same order, same place, no words lost."""
    script = HOME_DOM + r"""
const make = (tag, ...kids) => { const n = document.createElement(tag); n.append(...kids); return n; };
const box = make('input'), was = make('label'), first = make('i'), last = make('b'), row = make('div', first, was, last);
was.textContent = 'Pick '; was.append(box, 'this');
const read = was.childNodes, next = make('span', ...read);
was.replaceWith(next);
const out = {
  order: row.childNodes.map(n => n.tag), words: next.textContent, same: next.childNodes.every((n, i) => n === read[i]),
  box: next.childNodes[1] === box && box.parentElement === next, left: was.childNodes.length, gone: was.parentElement === null,
};
next.replaceWith('a', was, 'b');
out.several = row.childNodes.map(n => n.tag === '#text' ? n.textContent : n.tag);
next.replaceWith(last);  // it stands nowhere now: nothing moves
out.detached = last.parentElement === row && next.parentElement === null;
console.log(JSON.stringify(out));
process.exit(0);
"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        'order': ['i', 'span', 'b'], 'words': 'Pick this', 'same': True, 'box': True, 'left': 0, 'gone': True,
        'several': ['i', 'a', 'label', 'b', 'b'], 'detached': True,
    }
