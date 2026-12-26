"""A Schedule that follows an edit says exactly what the same Schedule drawn afresh says, in every layout.

`follow` in DRIVER is how a drawn page takes a change. Today it is drawn again whole; whatever replaces that (only the
cells that say something else) has to pass this unchanged. The layouts are drawn by the real modules in a real page,
without a server: two frames get the same random edits, one follows them, the other draws each state from nothing."""
from collections import Counter
import mimetypes

import pytest

pytestmark = pytest.mark.browser

ORIGIN = 'http://layouts.test'
LAYOUTS = ('week', 'names', 'people', 'hours', 'month', 'coverage', 'board', 'list')
EDITS = ('assign', 'unassign', 'replace', 'lead', 'overtime', 'time', 'day', 'close', 'lock', 'add', 'delete', 'checked', 'stale')

DRIVER = r'''
import {drawLayout} from '/m/schedule_layouts.js';
import {dimensions} from '/m/wb_dims.js';
import {scheduleDefaults} from '/m/wb_view.js';
import {dressSchedule} from '/m/wb_schedule.js';
import {scheduleView} from '/m/planner_tools.js';
import {peopleView} from '/m/planner_people.js';
import {legend} from '/m/dom.js';
import {displayName} from '/m/person_label.js';
const ZONE='UTC',FIRST='2027-03-01',plus=(d,n)=>new Date(Date.parse(d+'T12:00:00Z')+n*864e5).toISOString().slice(0,10);
const week=Array.from({length:7},(_,n)=>plus(FIRST,n)),two=Array.from({length:14},(_,n)=>plus(FIRST,n)),month=Array.from({length:31},(_,n)=>plus(FIRST,n));
const V={
  names:{layout:'grid',rows:'service',columns:'day',cells:'names',group:'none'},hours:{layout:'hours',range:'day'},month:{layout:'month',range:'month'},
  coverage:{layout:'coverage',rows:'type',cells:'counts'},board:{layout:'board',columns:'status'},
  week:{layout:'grid'},people:{layout:'people',rows:'person',group:'rank'},list:{layout:'list',group:'none'}};
const DAYS={hours:[FIRST],month,people:two,list:month},OLD={week:['week','week'],people:['person','2weeks'],list:['list','month']};
// Widths in pixels: they come from the window, not from the rota.
const MEASURED=/^(data-lg-width|aria-value(now|text))$/;
const frame=()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
peopleView.leave=false;peopleView.rotations=false;
window.schedule=(name,catalogues)=>{
  const view=Object.assign(scheduleDefaults(),V[name]),days=DAYS[name]||week,calls=[];let data=null,host=null;
  const me={person_id:null,roles:['coordinator'],permissions:[],organisation:{timezone:ZONE,week_start:0},department:{id:'d'}};
  const ctx={me,catalogues,ready:async()=>{},refresh:async()=>{},navigate(){},setWorkspace(){},permits:()=>true};
  const told=x=>JSON.stringify(x,(k,v)=>v instanceof Node||typeof v==='function'?undefined:v);
  const note=key=>(...args)=>{calls.push(key+' '+told(args));};
  const hooks={name:displayName,code:p=>p?.code||'',details:note('details'),dnd:n=>n,proposal:null,editable:true,fresh:true,selected:new Set(),onSelect(){},refresh:async()=>{},
    live:()=>data,menu:t=>{note('menu')(t);return [{label:'Open',icon:'eye',run(){}}];},tallies:true,checks:true};
  const draw=async place=>{
    const dims=dimensions({catalogues,data,times:[],zone:ZONE,name:displayName,test:()=>({keeps:()=>true,keepsFor:()=>true})},view),key=legend('Key'),inner=document.createElement('div');
    await dressSchedule(place,{view,dims});place.append(inner);hooks.unfiltered=hooks.rota=data.shifts;
    if(OLD[name])scheduleView(ctx,inner,data,{},...OLD[name],0,()=>{},hooks,{days,page:0,has_previous:false,has_next:false,unit:OLD[name][1],label:'',weekStart:0});
    else drawLayout(inner,{ctx,data,sessions:data.shifts,days,today:plus(FIRST,2),zone:ZONE,weekStart:0,view,dims,legend:key,name:displayName,open:note('open'),go:note('go'),fill:note('fill'),change:note('change'),hooks});
    place.append(key.root);if(place!==host)host.replaceWith(place);host=place;
    for(let was='',n=0;n<40;n++){await frame();const now=host.outerHTML;if(now===was)break;was=now;}};
  return {
    // Drawn from nothing, in a place nothing was drawn in.
    fresh:async next=>{data=next;host=document.createElement('div');document.body.replaceChildren(host);await draw(host);},
    // What a page on screen does with a change: the new page is made off screen, then takes the place of the one shown.
    follow:async next=>{data=next;await draw(document.createElement('div'));},
    say:()=>{const ids=new Map();for(const n of host.querySelectorAll('[id],[data-lg-key]'))for(const v of [n.id,n.dataset.lgKey])if(v&&!ids.has(v))ids.set(v,'#'+ids.size);
      const copy=host.cloneNode(true);for(const n of [copy,...copy.querySelectorAll('*')])for(const a of [...n.attributes])if(MEASURED.test(a.name))n.removeAttribute(a.name);else if(/^(id|for|headers|data-lg-key|aria-(labelledby|describedby|controls|owns|details|activedescendant))$/.test(a.name))a.value=a.value.split(' ').map(v=>ids.get(v)||v).join(' ');
      return copy.innerHTML.replace(/></g,'>\n<');},
    // What pressing a session, or asking for its menu, hands to the page: the newest session, never the one first drawn.
    press:async id=>{calls.length=0;const at=host.querySelectorAll(`[data-session~="${id}"]`);
      for(const n of [...at].flatMap(x=>[x,...x.querySelectorAll('button')]).slice(0,4))n.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,cancelable:true}));
      await frame();document.querySelectorAll('.popover').forEach(p=>p.remove());return at.length?calls.join('\n'):null;}};
};
window.ready=true;
'''

SWEEP = r'''async ([layout, seed, steps, broken]) => {
  let state = seed; const rnd = n => (state = (state * 1103515245 + 12345) % 2147483648) % 65536 % n, pick = l => l[rnd(l.length)];
  const names = ['Ada Birch', 'Ben Cole', 'Cy Dunn', 'Di Ellis', 'Ed Frost', 'Flo Grant', 'Gus Hale', 'Ivy James'];
  const catalogues = {people: names.map((n, i) => ({id: 'p' + i, display_name: n, first_name: n.split(' ')[0], last_name: n.split(' ')[1], code: n.split(' ').map(x => x[0]).join(''), active: true, tags: []})),
    services: ['Heart', 'Lung'].map((n, i) => ({id: 'sv' + i, name: n})), locations: ['Room 1', 'Room 2'].map((n, i) => ({id: 'l' + i, name: n})),
    assignment_types: ['Clinic', 'Ward'].map((n, i) => ({id: 't' + i, name: n, definition: {}})), categories: [{id: 'c0', name: 'Senior'}, {id: 'c1', name: 'Junior'}],
    memberships: names.map((n, i) => ({id: 'm' + i, person_id: 'p' + i, category_id: 'c' + i % 2, starts_on: '2020-01-01', ends_on: null})), programmes: [], programme_memberships: [], capabilities: []};
  let made = 0;
  const at = (day, hour) => new Date(Date.UTC(2027, 2, 1 + day, hour)).toISOString().replace('.000', '');
  const seat = (id, p) => ({id: id + ':' + p, shift_id: id, person_id: p, team_lead: false, overtime: false});
  // A seat has the session's times, as the server gives them.
  const timed = s => ({...s, participants: s.participants.map(p => ({...p, start: s.start, end: s.end}))});
  const session = day => { const id = 's' + made++, hour = 7 + rnd(8), t = rnd(2);
    return timed({id, workspace_id: 'w', assignment_type_id: 't' + t, type_snapshot: {name: ['Clinic', 'Ward'][t], definition: {fields: [], requirements: [{minimum: 2}]}}, service_ids: ['sv' + rnd(2)],
      location_id: 'l' + rnd(2), start: at(day, hour), end: at(day, hour + 4), attributes: {}, locked: false, cancelled: false, closed: false, revision: 1, participants: rnd(3) ? [seat(id, 'p' + rnd(8))] : []}); };
  // What the check says follows the sessions, as an edit's own reply would bring it.
  const check = (shifts, findings, stale) => ({findings, coverage: shifts.filter(s => !s.cancelled).map(s => ({shift_id: s.id, status: s.participants.length < 2 ? 'gap' : 'covered', required: 2, places_needed: 2,
    places_filled: Math.min(2, s.participants.length), places_open: Math.max(0, 2 - s.participants.length), scheduled: s.participants.length, available_eligible: s.participants.length})), stale_shift_ids: stale});
  const rota = (shifts, findings = [], stale = [], revision = 1) => ({workspace: {id: 'w', name: 'Draft', status: 'draft', revision, starts_on: '2027-03-01', ends_on: '2027-04-01', validation: check(shifts, findings, stale)}, shifts, wishes: []});
  const finding = s => ({code: 'REST', message: 'Short rest ' + made++, severity: rnd(2) ? 'error' : 'warning', shift_id: s.id, person_id: s.participants[0]?.person_id || null});
  const edit = (kind, d) => {
    const w = d.workspace, v = w.validation, near = d.shifts.filter(s => Date.parse(s.start) < Date.UTC(2027, 2, layout === 'hours' ? 2 : 8)); let s = pick(near), shifts = d.shifts, findings = v.findings, stale = v.stale_shift_ids;
    if (['unassign', 'replace', 'lead', 'overtime'].includes(kind)) s = pick(near.filter(x => x.participants.length)) || s;
    const free = catalogues.people.map(p => p.id).filter(p => !s.participants.some(x => x.person_id === p)), put = change => { shifts = shifts.map(x => x.id === s.id ? timed({...x, revision: x.revision + 1, ...change}) : x); };
    const first = s.participants[0], rest = s.participants.slice(1);
    if (kind === 'assign') put({participants: [...s.participants, seat(s.id, pick(free))]});
    if (kind === 'unassign') put({participants: rest});
    if (kind === 'replace') put({participants: [seat(s.id, pick(free)), ...rest]});
    if (kind === 'lead' && first) put({participants: [{...first, team_lead: !first.team_lead}, ...rest]});
    if (kind === 'overtime' && first) put({participants: [{...first, overtime: !first.overtime}, ...rest]});
    if (kind === 'time') put({end: new Date(Date.parse(s.end) + 36e5).toISOString().replace('.000', '')});
    if (kind === 'day') put({start: new Date(Date.parse(s.start) + 864e5).toISOString().replace('.000', ''), end: new Date(Date.parse(s.end) + 864e5).toISOString().replace('.000', '')});
    if (kind === 'close') put({cancelled: !s.cancelled, closed: !s.cancelled});
    if (kind === 'lock') put({locked: !s.locked});
    if (kind === 'add') { s = session(layout === 'hours' ? 0 : rnd(7)); shifts = [...shifts, s]; }
    if (kind === 'delete') shifts = shifts.filter(x => x.id !== s.id);
    if (kind === 'checked') { findings = [...findings.filter(() => rnd(2)), finding(s)]; stale = []; }
    if (kind === 'stale') stale = [...new Set([...stale, s.id])];
    findings = findings.filter(f => shifts.some(x => x.id === f.shift_id));
    return {id: s.id, data: rota(shifts, findings, stale, w.revision + 1)}; };
  const [kept, fresh] = [...document.querySelectorAll('iframe')].map(f => f.contentWindow.schedule(layout, catalogues));
  let data = rota(Array.from({length: 21}, (_, i) => session(layout === 'hours' ? 0 : i % 7)));
  await kept.fresh(data); await fresh.fresh(data);
  const out = {seen: [], wrong: [], pressed: 0, size: fresh.say().length};
  const differ = (what, a, b) => { if (a === b) return; const x = (a || '').split('\n'), y = (b || '').split('\n'), i = y.findIndex((l, n) => l !== x[n]);
    out.wrong.push([what, (x[i] ?? '(nothing)').slice(0, 400), (y[i] ?? '(nothing)').slice(0, 400)]); };
  differ('the first draw', kept.say(), fresh.say());
  for (const kind of steps) {
    const next = edit(kind, data), before = kept.say(); data = next.data;
    await fresh.fresh(data); const now = fresh.say(); if (before !== now) out.seen.push(kind);
    if (!broken) await kept.follow(data);
    differ(kind, kept.say(), now);
    const mine = await kept.press(next.id), theirs = await fresh.press(next.id); if (theirs) out.pressed++; differ(kind + ', its menu', mine, theirs);
    if (out.wrong.length > 4) break;
  }
  return out;
}'''


@pytest.fixture
def drawing(chromium, client_modules):
    context = chromium.ensure().new_context(viewport={'width': 1500, 'height': 1800})
    page = context.new_page()
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def serve(route):
        path = route.request.url.removeprefix(ORIGIN).partition('?')[0]
        if path == '/':
            return route.fulfill(content_type='text/html', body='<iframe src="/one" width=1450 height=850></iframe><iframe src="/two" width=1450 height=850></iframe>')
        if path in ('/one', '/two'):
            return route.fulfill(content_type='text/html', body='<!doctype html><body><script type="module" src="/driver.js"></script>')
        if path == '/driver.js':
            return route.fulfill(content_type='text/javascript', body=DRIVER)
        if path.endswith('.css'):
            return route.fulfill(content_type='text/css', body='')
        if path == '/api/availability':  # nobody is away: the one read a drawn week makes
            return route.fulfill(json={'availability': [], 'availability_partial': False})
        if path.startswith('/api/'):
            errors.append('read ' + path)
        file = client_modules / path.removeprefix('/m/')
        if path.startswith('/m/') and file.is_file():
            return route.fulfill(content_type=mimetypes.guess_type(path)[0] or 'text/javascript', body=file.read_bytes())
        return route.fulfill(status=404, body='')
    page.route('**/*', serve)
    page.goto(ORIGIN + '/')
    page.wait_for_function("() => [...document.querySelectorAll('iframe')].every(f=>f.contentWindow.ready)")
    yield page
    assert errors == []
    context.close()


@pytest.mark.parametrize('layout', LAYOUTS)
def test_a_followed_schedule_says_what_a_fresh_one_says(drawing, layout):
    steps = [*EDITS, *EDITS[::-1]]
    got = drawing.evaluate(SWEEP, [layout, 20270301 + LAYOUTS.index(layout), steps, False])
    for what, kept, fresh in got['wrong']:
        print('WRONG', layout, '|', what, '\n  followed', kept, '\n  fresh   ', fresh)
    print(layout, 'size', got['size'], 'seen', dict(Counter(got['seen'])), 'menus', got['pressed'])
    assert got['wrong'] == []
    # The comparison is worth something only where an edit changes what is said.
    assert {'assign', 'unassign', 'add', 'delete', 'checked'} <= set(got['seen'])


@pytest.mark.parametrize('layout', LAYOUTS)
def test_a_schedule_that_does_not_follow_is_caught(drawing, layout):
    got = drawing.evaluate(SWEEP, [layout, 7, ['assign', 'delete'], True])
    print(layout, got['wrong'][:2])
    assert {what for what, *_ in got['wrong']} >= {'assign', 'delete'}
