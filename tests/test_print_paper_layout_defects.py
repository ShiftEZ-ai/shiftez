"""Paper layout defect regressions: repeated month-band weekdays, explicit light colour scheme
on server and client print sheets, and full unellipsised paper names across every layout
including People-by-Days and 150-person fixtures. Synthetic names only."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from packages.domain.reports import schedule_print
from .test_client_home_rota_strip import HOME_DOM

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
PRINT_CSS = ROOT / 'apps/web/public/assets/print.css'
WEB_SRC = ROOT / 'apps/web/src'

WEEKDAY_SHORTS = frozenset({'Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'})

PRINT_DOM = HOME_DOM + r"""
globalThis.HTMLAnchorElement = class HTMLAnchorElement extends N {};
globalThis.HTMLTableElement = class HTMLTableElement extends N {};
globalThis.MutationObserver = class { observe(){} disconnect(){} };
globalThis.ResizeObserver = class { observe(){} unobserve(){} disconnect(){} };
if (!globalThis.window.matchMedia) {
  globalThis.window.matchMedia = () => ({ matches: false, addEventListener(){}, removeEventListener(){} });
}
Object.defineProperty(N.prototype, 'classList', {
  get() {
    const s = () => this.className.split(/\s+/).filter(Boolean);
    return {
      contains: c => s().includes(c),
      add: (...cs) => { for (const c of cs) if (c && !s().includes(c)) this.className = [...s(), c].join(' '); },
      remove: (...cs) => { this.className = s().filter(x => !cs.includes(x)).join(' '); },
      toggle: (c, force) => {
        const has = s().includes(c);
        const want = force === undefined ? !has : !!force;
        if (want && !has) this.className = [...s(), c].join(' ');
        else if (!want && has) this.className = s().filter(x => x !== c).join(' ');
        return want;
      },
      [Symbol.iterator]: () => s()[Symbol.iterator](),
    };
  },
  configurable: true,
});
Object.defineProperty(N.prototype, 'childNodes', { get() { return [...this.kids]; }, configurable: true });
Object.defineProperty(N.prototype, 'nodeType', { get() { return this.tag === '#text' ? 3 : 1; }, configurable: true });
const _origCreateElement = document.createElement;
document.createElement = t => {
  const n = _origCreateElement(t);
  if (n.style && !n.style.removeProperty) {
    n.style.removeProperty = k => { if (n.style._props) delete n.style._props[k]; };
  }
  return n;
};
const _origCloneNode = N.prototype.cloneNode;
N.prototype.cloneNode = function(...args) {
  const c = _origCloneNode.apply(this, args);
  if (c.style && !c.style.removeProperty) {
    c.style.removeProperty = k => { if (c.style._props) delete c.style._props[k]; };
  }
  return c;
};
const _splitTop = (str, sep) => {
  const parts = []; let depth = 0, cur = '';
  for (const ch of str) {
    if (ch === '(' || ch === '[') depth++;
    else if (ch === ')' || ch === ']') depth--;
    if (depth === 0 && ch === sep) { parts.push(cur.trim()); cur = ''; }
    else cur += ch;
  }
  if (cur.trim()) parts.push(cur.trim());
  return parts;
};
const _matchSimple = (el, sel) => {
  if (!el || el.tag === '#text') return false;
  let clean = sel.trim();
  const isGroups = [];
  clean = clean.replace(/:is\(([^()]*)\)/g, (_, inner) => { isGroups.push(inner); return ''; });
  const notGroups = [];
  clean = clean.replace(/:not\(([^()]*)\)/g, (_, inner) => { notGroups.push(inner); return ''; });
  if (clean.includes(':last-child')) {
    clean = clean.replace(/:last-child/g, '');
    const p = el.parentElement;
    if (!p || p.kids[p.kids.length - 1] !== el) return false;
  }
  if (clean.includes(':empty')) {
    clean = clean.replace(/:empty/g, '');
    if (el.kids.length > 0 || el._t) return false;
  }
  if (clean.includes(':has(')) return false;
  const readAttr = k => k.startsWith('data-')
    ? el.dataset[k.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase())]
    : el.attrs[k];
  const opAttrs = [...clean.matchAll(/\[([\w-]+)([*~]?=)"?([^"\]]*)"?\]/g)];
  clean = clean.replace(/\[[\w-]+[*~]?="?(?:[^"\]]*)"?\]/g, '');
  const hasAttrs = [...clean.matchAll(/\[([\w-]+)\]/g)].map(m => m[1]);
  clean = clean.replace(/\[[\w-]+\]/g, '');
  const tagM = clean.match(/^([a-zA-Z][\w-]*)/);
  if (tagM && el.tag.toLowerCase() !== tagM[1].toLowerCase()) return false;
  const cls = [...clean.matchAll(/\.([\w-]+)/g)].map(m => m[1]);
  if (!cls.every(c => el.classList.contains(c))) return false;
  for (const [, k, op, v] of opAttrs) {
    const val = readAttr(k);
    if (val === undefined) return false;
    if (op === '=' && val !== v) return false;
    if (op === '*=' && !String(val).includes(v)) return false;
    if (op === '~=' && !String(val).split(/\s+/).includes(v)) return false;
  }
  if (!hasAttrs.every(k => readAttr(k) !== undefined)) return false;
  for (const grp of isGroups) {
    if (!_splitTop(grp, ',').some(s => _matchSimple(el, s))) return false;
  }
  for (const grp of notGroups) {
    if (_splitTop(grp, ',').some(s => _matchSimple(el, s))) return false;
  }
  return true;
};
const _matchChain = (el, chain, scopeRoot) => {
  // Tokenize combinators ('>' vs descendant ' ') outside parens/brackets.
  const tokens = []; let depth = 0, cur = '';
  for (let i = 0; i < chain.length; i++) {
    const ch = chain[i];
    if (ch === '(' || ch === '[') depth++;
    else if (ch === ')' || ch === ']') depth--;
    if (depth === 0 && ch === '>') {
      if (cur.trim()) tokens.push(cur.trim());
      tokens.push('>'); cur = '';
    } else if (depth === 0 && /\s/.test(ch)) {
      if (cur.trim()) { tokens.push(cur.trim()); cur = ''; }
    } else {
      cur += ch;
    }
  }
  if (cur.trim()) tokens.push(cur.trim());
  const step = (node, idx) => {
    const part = tokens[idx];
    if (part === ':scope') return node === scopeRoot;
    if (!_matchSimple(node, part)) return false;
    if (idx === 0) return true;
    const prev = tokens[idx - 1];
    if (prev === '>') {
      return !!node.parentElement && step(node.parentElement, idx - 2);
    }
    let p = node.parentElement;
    while (p) {
      if (step(p, idx - 1)) return true;
      p = p.parentElement;
    }
    return false;
  };
  return tokens.length > 0 && step(el, tokens.length - 1);
};
N.prototype.matches = function(sel) {
  return _splitTop(sel, ',').some(part => _matchChain(this, part, null));
};
N.prototype.querySelectorAll = function(sel) {
  const parts = _splitTop(sel, ',');
  return this.all().filter(n => parts.some(part => _matchChain(n, part, this)));
};
N.prototype.querySelector = function(sel) {
  return this.querySelectorAll(sel)[0] || null;
};
"""


def _strip_comments(css: str) -> str:
    return re.sub(r'/\*[\s\S]*?\*/', '', css)


def _iter_blocks(text: str):
    """Yield (header, body) for each top-level CSS block inside `text`."""
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in ' \t\r\n;':
            i += 1
        if i >= n:
            break
        brace = text.find('{', i)
        semi = text.find(';', i)
        if brace == -1:
            break
        if semi != -1 and semi < brace:
            i = semi + 1
            continue
        header = re.sub(r'\s+', ' ', text[i:brace].strip())
        depth, j = 1, brace + 1
        while j < n and depth > 0:
            depth += {'{': 1, '}': -1}.get(text[j], 0)
            j += 1
        yield header, text[brace + 1:j - 1]
        i = j


def _parse_rules(css: str) -> list[tuple[str | None, str, dict[str, str]]]:
    """Return ordered (media, selector, declarations) tuples from `css`, descending through @layer/@media."""
    clean = _strip_comments(css)
    out: list[tuple[str | None, str, dict[str, str]]] = []

    def decls_of(body: str) -> dict[str, str]:
        parsed: dict[str, str] = {}
        for item in body.split(';'):
            if ':' in item:
                prop, val = item.split(':', 1)
                parsed[prop.strip().lower()] = re.sub(r'\s+', ' ', val.strip())
        return parsed

    def split_selectors(header: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(header):
            if ch in '([':
                depth += 1
            elif ch in ')]':
                depth -= 1
            elif ch == ',' and depth == 0:
                piece = re.sub(r'\s+', ' ', header[start:idx].strip())
                if piece:
                    parts.append(piece)
                start = idx + 1
        tail = re.sub(r'\s+', ' ', header[start:].strip())
        if tail:
            parts.append(tail)
        return parts

    def walk(chunk: str, media: str | None) -> None:
        for header, body in _iter_blocks(chunk):
            if header.startswith('@layer'):
                walk(body, media)
            elif header.startswith('@media'):
                walk(body, header)
            elif not header.startswith('@'):
                decls = decls_of(body)
                for sel in split_selectors(header):
                    out.append((media, sel, decls))

    walk(clean, None)
    return out


def _run_node(client_modules: Path, body: str, payload=None):
    module_urls = {
        'DOM_URL': (client_modules / 'dom.js').as_uri(),
        'PL_URL': (client_modules / 'person_label.js').as_uri(),
        'SP_URL': (client_modules / 'schedule_print.js').as_uri(),
        'SE_URL': (client_modules / 'schedule_export.js').as_uri(),
        'PP_URL': (client_modules / 'print_presets.js').as_uri(),
        'PW_URL': (client_modules / 'planner_week.js').as_uri(),
        'PPL_URL': (client_modules / 'planner_people.js').as_uri(),
        'SG_URL': (client_modules / 'schedule_grid.js').as_uri(),
        'SPL_URL': (client_modules / 'schedule_people.js').as_uri(),
    }
    imports = '\n'.join(f'const {name} = {json.dumps(url)};' for name, url in module_urls.items())
    script = (
        PRINT_DOM
        + '\n'
        + imports
        + '\nconst dom = await import(DOM_URL);'
        + '\nconst pl = await import(PL_URL);'
        + '\nconst sp = await import(SP_URL);'
        + '\nconst se = await import(SE_URL);'
        + '\nconst pp = await import(PP_URL);'
        + '\nconst pw = await import(PW_URL);'
        + '\nconst ppl = await import(PPL_URL);'
        + '\nconst sg = await import(SG_URL);'
        + '\nconst spl = await import(SPL_URL);'
        + '\nconst input = JSON.parse(process.argv[1]);'
        + f'\nconst out = (() => {{{body}}})();'
        + '\nconsole.log(JSON.stringify(out));'
    )
    proc = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(proc.stdout)


def _snapshot_150() -> tuple[dict, list[str]]:
    people = {}
    names = []
    for index in range(1, 151):
        pid = f'p{index:03d}'
        name = f'Staff {index:03d} Continuity Clinician'
        names.append(name)
        people[pid] = {'id': pid, 'display_name': name}
    shifts = []
    for day_offset in range(15):
        day = f'2026-10-{day_offset + 1:02d}'
        start = f'{day}T08:00:00+00:00'
        end = f'{day}T12:00:00+00:00'
        batch = [f'p{day_offset * 10 + slot + 1:03d}' for slot in range(10)]
        shifts.append({
            'id': f's{day_offset + 1:02d}',
            'start': start,
            'end': end,
            'assignment_type_id': 't1',
            'type_snapshot': {'name': 'Continuity session', 'definition': {}},
            'service_ids': ['svc1'],
            'location_id': 'loc1',
            'participants': [
                {'id': f'a-{pid}', 'person_id': pid, 'start': start, 'end': end, 'participation': 'staff'}
                for pid in batch
            ],
        })
    snapshot = {
        'workspace': {'name': 'Synthetic 150-staff rota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'status': 'published'},
        'timezone': 'UTC',
        'week_start': 0,
        'people': people,
        'services': {'svc1': {'name': 'Outpatient Service'}},
        'locations': {'loc1': {'name': 'Main Wing'}},
        'shifts': shifts,
    }
    return snapshot, names


def test_server_print_document_declares_light_color_scheme_and_renders_150_full_names():
    snapshot, expected_names = _snapshot_150()
    before = json.dumps(snapshot, sort_keys=True)
    html = schedule_print(snapshot, 1, True, layout='month', stylesheet_url='/assets/print.css')
    assert json.dumps(snapshot, sort_keys=True) == before

    head = html[:html.index('</head>')]
    assert '<meta name="color-scheme" content="light">' in head
    assert 'style=' not in html, 'server print HTML must stay CSP-compliant with no inline style attributes'

    print_css = PRINT_CSS.read_text(encoding='utf-8')
    print_rules = _parse_rules(print_css)
    root_schemes = [decls['color-scheme'] for media, sel, decls in print_rules if sel == ':root' and 'color-scheme' in decls]
    assert 'light' in root_schemes, root_schemes
    media_print_schemes = [
        decls['color-scheme'] for media, sel, decls in print_rules
        if media and 'print' in media and sel == ':root' and 'color-scheme' in decls
    ]
    assert 'light' in media_print_schemes, media_print_schemes
    assert 'text-overflow:ellipsis' not in _strip_comments(print_css)

    for full_name in expected_names:
        assert full_name in html, f'missing full name in server print sheet: {full_name}'
    assert '…' not in html and '...' not in html


def test_printed_month_bands_remove_repeated_weekday_labels_across_renderers_and_css(client_modules):
    body = r"""
        const days = [];
        for (let d = 1; d <= 31; d++) days.push(`2026-10-${String(d).padStart(2, '0')}`);
        const people = {
            p1: {id: 'p1', display_name: 'Staff 001'},
            p2: {id: 'p2', display_name: 'Staff 002'},
        };
        const sessions = days.filter((_, idx) => idx % 3 === 0).map((day, idx) => ({
            id: `s${idx + 1}`, day, start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`,
            time: '08:00–12:00', hours: '4 h', type_id: 'dt1', type_name: 'Morning clinic', type_code: 'MC',
            service_ids: ['sv1'], service_name: 'Service A', location_id: 'loc1', location_name: 'Room 1',
            colour: 'teal', participants: [{id: `a${idx}`, person_id: idx % 2 ? 'p2' : 'p1', start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`}],
        }));
        const built = sp.renderSchedulePrint({
            mode: 'month', days, week_start: 0, weekend_days: [5, 6], timezone: 'UTC',
            sessions, people, label: {parts: ['full'], honorific: 'none'},
            group_by: 'service', then_by: 'none', sort_by: 'time', colour_by: 'type',
            properties: [{key: 'label', on: true}, {key: 'time', on: true}],
            staffing: false, checked: true, checks: true,
        });
        const spHeadWeekdays = built.root.querySelectorAll('.wk-head .wk-day strong').map(n => n.textContent);
        const spDayNums = built.root.querySelectorAll('.sp-mo-cell .sp-day-num').map(n => n.textContent);

        // Build a DOM Month grid with a weekday header plus repeated weekday labels in every .mo-wk band.
        const makeBandGrid = () => {
            const view = dom.el('div', {});
            const grid = dom.el('div', {class: 'wk-grid mo'});
            const head = dom.el('div', {class: 'wk-row wk-head'},
                dom.el('div', {class: 'wk-corner'}, 'Week'),
                ...['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map(w =>
                    dom.el('div', {class: 'wk-day'}, dom.el('div', {class: 'wk-day-top'}, dom.el('strong', {}, w)))
                ),
            );
            grid.append(head);
            for (const weekStart of [1, 8, 15, 22]) {
                const band = dom.el('div', {class: 'wk-row mo-wk'},
                    dom.el('div', {class: 'wk-corner'}, `${weekStart} – ${weekStart + 6} Oct`),
                    dom.el('div', {class: 'wk-day mo-out'},
                        dom.el('div', {class: 'wk-day-top'}, dom.el('strong', {}, '30'), dom.el('span', {}, 'Sep'))),
                    ...['Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((w, idx) =>
                        dom.el('div', {class: 'wk-day'},
                            dom.el('div', {class: 'wk-day-top'},
                                dom.el('strong', {}, w),
                                dom.el('span', {}, String(weekStart + idx)),
                            ),
                        ),
                    ),
                );
                const row = dom.el('div', {class: 'wk-row'},
                    dom.el('div', {class: 'wk-rowhead'}, dom.el('span', {class: 'clamp-2'}, 'Service A')),
                    ...Array.from({length: 7}, () => dom.el('div', {class: 'wk-cell'}, 'Staff 001')),
                );
                grid.append(band, row);
            }
            view.append(grid);
            return view;
        };

        const checkClean = prune => {
            const cleaned = se.cleanCopy(makeBandGrid(), pp.normalise({}), prune);
            const headNames = cleaned.querySelectorAll('.wk-head .wk-day strong').map(n => n.textContent);
            const inMonthStrongs = cleaned.querySelectorAll('.mo-wk > .wk-day:not(.mo-out) .wk-day-top > strong').map(n => n.textContent);
            const inMonthNumbers = cleaned.querySelectorAll('.mo-wk > .wk-day:not(.mo-out) .wk-day-top > span').map(n => n.textContent);
            const outMonthNumbers = cleaned.querySelectorAll('.mo-wk > .wk-day.mo-out .wk-day-top > strong').map(n => n.textContent);
            return {headNames, inMonthStrongs, inMonthNumbers, outMonthNumbers};
        };

        return {
            spHeadWeekdays,
            spDayNums,
            spMoWk: built.root.querySelectorAll('.mo-wk').length,
            cleanDefault: checkClean(false),
            cleanPruned: checkClean(true),
        };
    """
    got = _run_node(client_modules, body)
    assert len(got['spHeadWeekdays']) == 7 and set(got['spHeadWeekdays']) == WEEKDAY_SHORTS
    assert got['spMoWk'] == 0
    assert all(not any(w in label.split() for w in WEEKDAY_SHORTS) for label in got['spDayNums'])

    for mode in ('cleanDefault', 'cleanPruned'):
        res = got[mode]
        assert len(res['headNames']) == 7 and set(res['headNames']) == WEEKDAY_SHORTS, res
        assert res['inMonthStrongs'] == [], f'{mode} kept repeated weekday labels in month bands: {res}'
        assert len(res['inMonthNumbers']) == 24, res
        assert res['outMonthNumbers'] == ['30', '30', '30', '30'], res

    planner_week_src = (WEB_SRC / 'planner_week.ts').read_text(encoding='utf-8')
    assert 'bands&&weekView.forPrint?[]:[el(\'strong\',{},dayName(day))]' in planner_week_src

    css = APP_CSS.read_text(encoding='utf-8') + '\n' + (APP_CSS.parent / 'export_print.css').read_text(encoding='utf-8')
    assert '.export-body .wk-grid.mo .mo-wk>.wk-day:not(.mo-out) .wk-day-top>strong{display:none}' in css
    rules = _parse_rules(css)
    print_rules = [(sel, decls) for media, sel, decls in rules if media and 'print' in media]
    assert any(
        sel == '.wk-grid.mo .mo-wk>.wk-day:not(.mo-out) .wk-day-top>strong' and decls.get('display') == 'none'
        for sel, decls in print_rules
    ), print_rules
    assert any(sel == ':root' and decls.get('color-scheme') == 'light' for sel, decls in print_rules)


def test_paper_css_unclips_names_across_every_layout_in_export_and_print():
    css = APP_CSS.read_text(encoding='utf-8') + '\n' + (APP_CSS.parent / 'export_print.css').read_text(encoding='utf-8')
    assert '.export-body :is(.pchip,.dt-table td) :is(' not in css
    assert '.export-body .sp-group-title strong.clamp-2{overflow:hidden}' not in css

    rules = _parse_rules(css)
    export_rules = [(sel, decls) for media, sel, decls in rules if media is None and sel.startswith('.export-body')]
    print_rules = [(idx, sel, decls) for idx, (media, sel, decls) in enumerate(rules) if media and 'print' in media]

    # Required unclipped selectors inside .export-body covering pills, tables, People-by-Days, Schedule Grid, Day, Agenda, and Timeline.
    required_export_tokens = (
        '.truncate', '.pchip-name', '.rp', '.chip-text', '.tl-nm b', '.tl-gtoggle strong',
        '.clamp-2', '.people-grid .pg-name :is(strong,small,.truncate)',
        '.people-grid.tl-grid .pg-chip :is(.pr,.pg-chip-meta)',
        '.sg-cat-head>span', '.ag-what :is(strong,small)',
    )
    for token in required_export_tokens:
        assert any(
            token in sel and decls.get('text-overflow') == 'clip' and decls.get('overflow') == 'visible'
            and decls.get('white-space') == 'normal'
            for sel, decls in export_rules
        ), f'missing unclipping export rule for {token}'

    assert any(
        sel == '.export-body .clamp-2' and decls.get('-webkit-line-clamp') == 'unset'
        and decls.get('line-clamp') == 'unset'
        for sel, decls in export_rules
    )
    assert any(sel == '.export-body .sd-bar' and decls.get('overflow') == 'visible' and decls.get('white-space') == 'normal' for sel, decls in export_rules)
    assert any(sel == '.export-body .sd-bar>.team-box' and decls.get('overflow') == 'visible' for sel, decls in export_rules)

    # @media print unclipping rules must sit after every screen truncation rule in source order.
    last_screen_clip_idx = max(
        idx for idx, (media, sel, decls) in enumerate(rules)
        if media is None and decls.get('text-overflow') == 'ellipsis'
        and any(k in sel for k in ('.truncate', '.clamp-2', '.pchip-name', '.pg-chip-meta', '.rp', '.tl-nm', '.sd-bar'))
    )
    final_print_unclip_indices = [
        idx for idx, sel, decls in print_rules
        if decls.get('text-overflow') == 'clip' and decls.get('overflow') == 'visible' and decls.get('white-space') == 'normal'
    ]
    assert final_print_unclip_indices and max(final_print_unclip_indices) > last_screen_clip_idx

    for token in ('.truncate', '.pchip-name', '.rp', '.clamp-2', '.pg-chip-meta', '.tl-nm b', '.sg-cat-head>span', '.ag-what :is(strong,small)'):
        assert any(
            idx > last_screen_clip_idx and token in sel
            and decls.get('text-overflow') == 'clip' and decls.get('overflow') == 'visible'
            and decls.get('white-space') == 'normal'
            for idx, sel, decls in print_rules
        ), f'missing late @media print unclip rule for {token}'


def test_150_person_fixture_retains_full_unellipsised_paper_names_across_layouts(client_modules):
    body = r"""
        const days = ['2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09'];
        const staffList = Array.from({length: 150}, (_, idx) => {
            const num = String(idx + 1).padStart(3, '0');
            return {
                id: `p${num}`,
                revision: 1,
                active: true,
                display_name: `Dr. Staff ${num} Continuity Clinician`,
                short_code: `S${num}`,
                tags: [],
            };
        });
        const peopleById = Object.fromEntries(staffList.map(p => [p.id, p]));
        const shifts = [];
        for (let d = 0; d < days.length; d++) {
            const day = days[d];
            for (let slot = 0; slot < 3; slot++) {
                const base = d * 30 + slot * 10;
                const batch = staffList.slice(base, base + 10);
                const start = `${day}T${String(8 + slot * 4).padStart(2, '0')}:00:00Z`;
                const end = `${day}T${String(12 + slot * 4).padStart(2, '0')}:00:00Z`;
                shifts.push({
                    id: `sh-${d}-${slot}`,
                    assignment_type_id: 'dt1',
                    type_snapshot: {name: 'Continuity clinic', definition: {}},
                    service_ids: ['sv1'],
                    location_id: 'loc1',
                    start, end,
                    participants: batch.map((p, k) => ({
                        id: `asg-${p.id}`,
                        person_id: p.id,
                        start, end,
                        participation: k === 0 ? 'supervisor' : 'trainee',
                        supervisor_person_id: k === 0 ? null : batch[0].id,
                    })),
                });
            }
        }

        const props = [
            {key: 'label', on: true},
            {key: 'time', on: true},
            {key: 'supervisor', on: true, form: 'tree'},
        ];
        const printPeople = Object.fromEntries(staffList.map(p => [p.id, {id: p.id, display_name: p.display_name, short_code: p.short_code}]));
        const printSessions = shifts.map(s => ({
            id: s.id, day: s.start.slice(0, 10), start: s.start, end: s.end,
            time: `${s.start.slice(11, 16)}–${s.end.slice(11, 16)}`, hours: '4 h',
            type_id: 'dt1', type_name: 'Continuity clinic', type_code: 'CC',
            service_ids: ['sv1'], service_name: 'Outpatient Service',
            location_id: 'loc1', location_name: 'Main Wing',
            colour: 'teal', participants: s.participants,
        }));
        const label = {parts: ['full'], honorific: 'dr'};

        const wk = sp.renderSchedulePrint({
            mode: 'week', days, week_start: 0, weekend_days: [5, 6], timezone: 'UTC',
            sessions: printSessions, people: printPeople, label,
            group_by: 'service', then_by: 'none', sort_by: 'time', colour_by: 'type',
            properties: props, staffing: false, checked: true, checks: true,
        });
        const mo = sp.renderSchedulePrint({
            mode: 'month', days, week_start: 0, weekend_days: [5, 6], timezone: 'UTC',
            sessions: printSessions, people: printPeople, label,
            group_by: 'service', then_by: 'none', sort_by: 'time', colour_by: 'type',
            properties: props, staffing: false, checked: true, checks: true,
        });

        // People-by-Days and Schedule Grid (Timeline) with weekView.forPrint = true.
        pl.useLabel(() => label);
        const ctx = {
            me: {identity_id: 'id1', person_id: null, organisation: {timezone: 'UTC', week_start: 0, input_revision: 1, availability_revision: 1}, department: {}},
            catalogues: {
                people: staffList,
                assignment_types: [{id: 'dt1', name: 'Continuity clinic', short_code: 'CC', colour: 'teal'}],
                services: [{id: 'sv1', name: 'Outpatient Service'}],
                locations: [{id: 'loc1', name: 'Main Wing'}],
                categories: [{id: 'cat1', name: 'Clinician'}],
                memberships: staffList.map(p => ({person_id: p.id, category_id: 'cat1', starts_on: '2020-01-01'})),
                rotation_types: [],
            },
            permits: () => false,
        };
        const wsData = {
            workspace: {id: 'ws1', revision: 1, status: 'published', starts_on: days[0], ends_on: '2026-10-10', validation: null},
            shifts,
            wishes: [],
        };
        const hooks = {
            name: pl.displayName,
            code: p => p?.short_code || '',
            details: () => {},
            view: () => {},
            menu: () => {},
        };

        const prevPrint = pw.weekView.forPrint;
        const prevLeave = ppl.peopleView.leave;
        const prevRot = ppl.peopleView.rotations;
        pw.weekView.forPrint = true;
        ppl.peopleView.leave = false;
        ppl.peopleView.rotations = false;
        let peopleRoot, gridRoot;
        try {
            peopleRoot = ppl.peopleTimeline(ctx, wsData, shifts, hooks, false, days);
            gridRoot = sg.scheduleGrid(ctx, wsData, shifts, days, {rows: 'person', columns: 'day', group: 'none', subgroup: 'none', cells: 'codes'}, 0, hooks);
        } finally {
            pw.weekView.forPrint = prevPrint;
            ppl.peopleView.leave = prevLeave;
            ppl.peopleView.rotations = prevRot;
        }

        const collect = (nodes) => nodes.map(n => ({
            text: (n.textContent || '').trim(),
            classes: (n.className || '').split(/\s+/).filter(Boolean),
        }));

        return {
            weekNames: collect(wk.root.querySelectorAll('.pchip-name')),
            weekAltCount: wk.root.querySelectorAll('.pchip-alt').length,
            monthNames: collect(mo.root.querySelectorAll('.pchip-name')),
            monthAltCount: mo.root.querySelectorAll('.pchip-alt').length,
            peopleNames: collect(peopleRoot.querySelectorAll('.pg-row.person-group > .pg-name > strong')),
            peopleSupervisors: collect(peopleRoot.querySelectorAll('.pg-chip .pr')),
            gridNames: collect(gridRoot.querySelectorAll('.pg-row[data-row-person] > .pg-name > strong')),
        };
    """
    got = _run_node(client_modules, body)
    expected = {f'Staff {i:03d} Continuity Clinician' for i in range(1, 151)}

    assert got['weekAltCount'] == 0 and got['monthAltCount'] == 0
    for layout_key in ('weekNames', 'monthNames', 'peopleNames', 'gridNames'):
        entries = got[layout_key]
        texts = [e['text'] for e in entries]
        ellipsised = [t for t in texts if '…' in t or '...' in t]
        assert ellipsised == [], f'{layout_key} produced ellipsised names: {ellipsised[:10]}'
        assert set(texts) == expected, f'{layout_key} missing/changed names: {len(set(texts))} of 150'
        assert all(not t.startswith(('Dr.', 'Prof.')) for t in texts), texts[:5]

    # People-by-Days supervisor lines also retain full paper names without ellipsis.
    sup_texts = [e['text'] for e in got['peopleSupervisors']]
    assert len(sup_texts) == 135, len(sup_texts)
    assert [t for t in sup_texts if '…' in t or '...' in t] == []
    assert all(t.startswith('↳ Staff ') and 'Continuity Clinician' in t for t in sup_texts), sup_texts[:5]
