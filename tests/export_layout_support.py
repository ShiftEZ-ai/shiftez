"""Synthetic schedules for an export's own layouts (apps/web/src/export_layout.ts), and the compiled client run in Node on a
small DOM. Every name here is made up; the awkward ones (very long, one letter, markup, formulas, other scripts) are the
point."""
from datetime import date, datetime, timedelta
import json
import subprocess
from zoneinfo import ZoneInfo

LONG_NAME = 'Maximiliana-Alexandrina Featherstonehaugh-Cholmondeley van den Wolkenstein-Trostburg y Montenegro'
UNBROKEN = 'Donaudampfschifffahrtselektrizitatenhauptbetriebswerkbauunterbeamtengesellschaft'
LONG_SESSION = 'Emergency department resuscitation and paediatric high-dependency overnight cover (north wing, level 3)'
MARKUP = '<script>alert("x")</script><img src=x onerror=alert(1)> & Sons'
AWKWARD = ['A', 'Q', LONG_NAME, UNBROKEN, "Zoë D'Árcy-Ångström", "Siân O'Neill", '山田 太郎', 'Αλέξανδρος Παπαδόπουλος', 'ليلى حداد', 'שרה כהן',
           'mixed ليلى Kim', MARKUP, '=HYPERLINK("http://example.invalid","x")', '+44 Test', '-Dash Person', '@handle person', 'Alex Kim', 'Alex Kim']
PROPS = [{'key': 'time', 'on': True}, {'key': 'open', 'on': True}]
HUES = ('teal', 'sky', 'violet', 'amber', 'indigo', 'green')


def person(i, name):
    return {'id': f'p{i:03}', 'display_name': name, 'short_code': f'S{i}', 'tags': []}


def people(count):
    """`count` people: the awkward names first, then plain ones."""
    names = AWKWARD[:count] + [f'Person {i:03} Sample' for i in range(len(AWKWARD[:count]), count)]
    return {p['id']: p for p in (person(i, n) for i, n in enumerate(names))}


def days(first, count):
    start = date.fromisoformat(first)
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def session(i, day, who, start='08:00', hours=8.0, zone='UTC', kind=0, service=0, location=0, cover='met', **extra):
    """One session on local `day`; `who` are person ids or participant dicts."""
    tz = ZoneInfo(zone)
    begins = datetime.fromisoformat(f'{day}T{start}').replace(tzinfo=tz).astimezone(ZoneInfo('UTC'))
    ends = begins + timedelta(hours=hours)
    iso = lambda t: t.isoformat().replace('+00:00', 'Z')
    clock = lambda t: t.astimezone(tz).strftime('%H:%M')
    parts = [{'id': f's{i}a{n}', 'person_id': p, 'start': iso(begins), 'end': iso(ends), 'dims': {'rank': [f'Rank {n % 2}'], 'programme': [], 'tag': []}}
             if isinstance(p, str) else {'id': f's{i}a{n}', 'start': iso(begins), 'end': iso(ends), **p} for n, p in enumerate(who)]
    need = max(1, len(parts))
    known = {'met': {'required': need, 'available': need, 'open': 0}, 'short': {'required': need + 2, 'available': need, 'open': 2}, 'unknown': None}[cover]
    hues = {'type': HUES[kind % 6], 'service': HUES[service % 6], 'location': HUES[location % 6], 'time_of_day': 'amber'}
    return {'id': f's{i}', 'day': day, 'start': iso(begins), 'end': iso(ends), 'time': f'{clock(begins)}–{clock(ends)}', 'hours': f'{hours:g} h',
            'type_id': f't{kind}', 'type_name': extra.pop('type_name', f'Duty {kind}'), 'type_code': f'D{kind}', 'service_ids': [f'v{service}'], 'service_name': f'Service {service}',
            'location_id': f'l{location}', 'location_name': f'Room {location}', 'colour': hues['type'], 'participants': parts, 'cover': known,
            'open_known': 0 if known is None else known['open'], 'hues': hues,
            'codes': {'type': f'D{kind}', 'service': f'V{service}', 'location': f'R{location}', 'time_of_day': 'M'},
            'part': {'key': 'M', 'name': 'Morning', 'start': '07:00'}, **extra}


def schedule(sessions, who, period, zone='UTC', **extra):
    return {'mode': 'week', 'days': period, 'week_start': 0, 'weekend_days': [5, 6], 'timezone': zone, 'sessions': sessions, 'people': who,
            'label': {'parts': ['full'], 'honorific': 'none'}, 'group_by': 'service', 'then_by': 'none', 'sort_by': 'time', 'colour_by': 'type',
            'properties': PROPS, 'checked': True, 'checks': True, 'tallies': True, **extra}


def department(count, first='2026-12-01', length=14):
    """A department of `count`: each person on every third day, two to a session, over three services and duty types,
    with nights, open places, a closed, an unstaffed and an unchecked session."""
    who, period, out, n = people(count), days(first, length), [], 0
    ids = list(who)
    for d, day in enumerate(period):
        on = [p for i, p in enumerate(ids) if i % 3 == d % 3] or ([ids[0]] if d % 2 == 0 else [])
        for i in range(0, len(on), 2):
            night = i % 4 == 2
            out.append(session(n, day, on[i:i + 2], '20:00' if night else '08:00', 12 if night else 8, kind=i // 2 % 3, service=i // 2 % 3, location=d % 2,
                               cover='short' if n % 7 == 3 else 'met', **({'type_name': LONG_SESSION} if i // 2 % 3 == 2 else {})))
            n += 1
    out += [session(n, period[0], [], cover='short'), session(n + 1, period[-1], ids[:1], closed=True), session(n + 2, period[-1], [], cover='unknown')]
    return schedule(out, who, period)


def busy(count, sessions, length=31, first='2026-12-01'):
    """A month at scale: `count` people sharing `sessions` sessions of one to four, over 12 services, 9 duty types and
    6 places, by day, evening and night."""
    who, period, out = people(count), days(first, length), []
    ids, at = list(who), 0
    for n in range(sessions):
        size = 1 + n % 4
        on = list(dict.fromkeys(ids[(at + k) % count] for k in range(size)))
        at += size
        start, hours = (('08:00', 8), ('14:00', 6), ('20:00', 12))[n % 3]
        out.append(session(n, period[n * length // sessions], on, start, hours, kind=n % 9, service=n % 12, location=n % 6,
                           cover='short' if n % 11 == 0 else 'met', **({'type_name': LONG_SESSION} if n % 9 == 4 else {})))
    return schedule(out, who, period)


DOM = r"""
// A small DOM: what el(), legend() and the export's renderer and writer touch, no more.
const camel = k => k.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase()), dashed = k => 'data-' + k.replace(/[A-Z]/g, c => '-' + c.toLowerCase());
class Node { constructor() { this.parentNode = null; this.childNodes = []; } }
class Text extends Node { constructor(t) { super(); this.data = String(t); } get nodeType() { return 3; } get textContent() { return this.data; } remove() { Element.prototype.remove.call(this); } }
class Element extends Node {
  constructor(tag) { super(); this.localName = tag.toLowerCase(); this._a = new Map(); this._s = new Map(); }
  get nodeType() { return 1; }
  get tagName() { return this.localName.toUpperCase(); }
  get attributes() { const s = [...this._s].map(([k, v]) => `${k}: ${v};`).join(' '); return [...this._a, ...(s ? [['style', s]] : [])].map(([name, value]) => ({ name, value })); }
  setAttribute(k, v) { this._a.set(k, String(v)); } getAttribute(k) { return this._a.get(k) ?? null; } hasAttribute(k) { return this._a.has(k); } removeAttribute(k) { this._a.delete(k); }
  get className() { return this._a.get('class') || ''; } set className(v) { this._a.set('class', v); }
  get hidden() { return this._a.has('hidden'); } set hidden(v) { v ? this._a.set('hidden', '') : this._a.delete('hidden'); }
  get classList() { const s = () => this.className.split(/\s+/).filter(Boolean); return { contains: c => s().includes(c), add: (...c) => { this.className = [...new Set([...s(), ...c])].join(' '); }, remove: (...c) => { this.className = s().filter(x => !c.includes(x)).join(' '); }, forEach: f => s().forEach(f) }; }
  get dataset() { return new Proxy({}, { get: (_, k) => this._a.get(dashed(k)), set: (_, k, v) => { this._a.set(dashed(k), String(v)); return true; }, deleteProperty: (_, k) => { this._a.delete(dashed(k)); return true; } }); }
  get style() { return { setProperty: (k, v) => this._s.set(k, String(v)), getPropertyValue: k => this._s.get(k) || '', removeProperty: k => this._s.delete(k) }; }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get textContent() { return this.childNodes.map(n => n.textContent).join(''); } set textContent(v) { this.childNodes = []; if (v !== '') this.append(String(v)); }
  append(...ns) { for (const n of ns) { const x = typeof n === 'object' ? n : new Text(n); if (x.parentNode) x.remove(); x.parentNode = this; this.childNodes.push(x); } }
  prepend(...ns) { const was = this.childNodes; this.childNodes = []; this.append(...ns); this.childNodes.push(...was); }
  replaceChildren(...ns) { this.childNodes = []; this.append(...ns); }
  remove() { const p = this.parentNode; if (p) { p.childNodes = p.childNodes.filter(n => n !== this); this.parentNode = null; } }
  cloneNode() { const c = new Element(this.localName); c._a = new Map(this._a); c._s = new Map(this._s); for (const n of this.childNodes) c.append(n.nodeType === 3 ? new Text(n.data) : n.cloneNode()); return c; }
  get isConnected() { return false; } addEventListener() {}
  matches(sel) { return sel.split(',').some(s => { const m = s.trim(), tag = m.match(/^[a-z][\w-]*/i)?.[0], has = [...m.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)];
    return (!tag || tag === this.localName) && [...m.replace(/\[[^\]]*\]/g, '').matchAll(/\.([\w-]+)/g)].every(c => this.classList.contains(c[1])) && has.every(([, k, v]) => this._a.has(k) && (v === undefined || this._a.get(k) === v)); }); }
  closest(sel) { let n = this; while (n && !n.matches(sel)) n = n.parentNode; return n; }
  querySelectorAll(sel) { return this.children.flatMap(c => [...(c.matches(sel) ? [c] : []), ...c.querySelectorAll(sel)]); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
Object.assign(globalThis, { Node, Text, Element, HTMLElement: Element, HTMLTableElement: Element, HTMLButtonElement: Element, HTMLAnchorElement: Element, SVGElement: Element, CSS: { escape: s => s },
  MutationObserver: class { observe() {} disconnect() {} }, ResizeObserver: class { observe() {} unobserve() {} disconnect() {} } });
const store = new Map(), storage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) };
globalThis.localStorage ??= storage; globalThis.sessionStorage ??= storage;
globalThis.matchMedia ??= () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.addEventListener ??= () => {}; globalThis.requestAnimationFrame ??= () => 0;
globalThis.document = { createElement: t => new Element(t), createElementNS: (_, t) => new Element(t), createTextNode: t => new Text(t), documentElement: new Element('html'), body: new Element('body'),
  querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, styleSheets: [] };
"""


def run(client_modules, body, payload=None, **named):
    """The compiled client's layout (`x`), renderer (`r`) and presets (`p`) in Node; `body` returns what to read back.
    `named`: more exports it uses, by the module each is from."""
    urls = {k: json.dumps((client_modules / f'{n}.js').as_uri()) for k, n in (('x', 'export_layout'), ('r', 'export_render'), ('p', 'print_presets'))}
    script = DOM + ''.join(f'const {k} = await import({u});\n' for k, u in urls.items()) + ''.join(
        f'const {{{k}}} = await import({json.dumps((client_modules / f"{n}.js").as_uri())});\n' for k, n in named.items()) + (
        "import {readFileSync} from 'node:fs';\nconst input = JSON.parse(readFileSync(0, 'utf8'));\n"
        # Deeply frozen: a reader that changed what the Schedule gave it would throw.
        "const freeze = o => { if (o && typeof o === 'object') { Object.freeze(o); Object.values(o).forEach(freeze); } return o; };\nfreeze(input);\n"
        "const layout = (key, next = {}) => { const base = x.LAYOUTS.find(l => l.key === key).layout; return x.normaliseLayout({ ...base, ...next }); };\n"
        f"const out = await (() => {{{body}}})();\nprocess.stdout.write(JSON.stringify(out));")
    done = subprocess.run(['node', '--input-type=module', '-e', script], input=json.dumps(payload), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout)
