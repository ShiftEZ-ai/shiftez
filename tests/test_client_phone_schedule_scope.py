"""Compiled-client tests (Node, no browser) for phone Schedule own-duty defaults across every role,
planning-badge hiding on normal phone published Schedule, explicit ?approve=/?rota= review preservation,
and footer status pill retention (issue 344 / D-011)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

from packages.contracts.schemas import ROLE_NAMES

from .test_client_app_fragments import cut

ROOT = Path(__file__).resolve().parents[1]


def _run_node(client_modules: Path, body: str, payload: object = None) -> object:
    script = (
        "class FakeNode { constructor(type){ this.nodeType=type; } }"
        "FakeNode.ELEMENT_NODE=1; FakeNode.TEXT_NODE=3;"
        "class FakeElement extends FakeNode {"
        "  constructor(tag){"
        "    super(1);"
        "    this.tagName=String(tag||'div').toUpperCase();"
        "    this._attrs={};"
        "    this.children=[];"
        "    this.childNodes=[];"
        "    this.style={setProperty(){},removeProperty(){}};"
        "    this.dataset={};"
        "    this.className='';"
        "    this.isConnected=false;"
        "    this.hidden=false;"
        "    this.tabIndex=0;"
        "    this._listeners={};"
        "    this.classList={"
        "      add:(...xs)=>{for(const x of xs){if(x&&!this.className.split(/\\s+/).includes(x))this.className=(this.className?this.className+' ':'')+x;}},"
        "      remove:(...xs)=>{this.className=this.className.split(/\\s+/).filter(c=>c&&!xs.includes(c)).join(' ');},"
        "      toggle:(x,f)=>{const has=this.className.split(/\\s+/).includes(x);if(f===undefined?has:!f)this.classList.remove(x);else this.classList.add(x);},"
        "      contains:(x)=>this.className.split(/\\s+/).includes(x),"
        "    };"
        "  }"
        "  setAttribute(k,v){this._attrs[k]=String(v);if(k==='class')this.className=String(v);if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=String(v);}"
        "  getAttribute(k){return k==='class'?this.className:(k in this._attrs?this._attrs[k]:null);}"
        "  hasAttribute(k){return k in this._attrs;}"
        "  removeAttribute(k){delete this._attrs[k];if(k==='class')this.className='';}"
        "  toggleAttribute(k,f){const on=f===undefined?!this.hasAttribute(k):!!f;if(on)this.setAttribute(k,'');else this.removeAttribute(k);return on;}"
        "  addEventListener(type,fn){(this._listeners[type]??=[]).push(fn);}"
        "  removeEventListener(){}"
        "  click(){for(const fn of this._listeners.click||[])fn({preventDefault(){},stopImmediatePropagation(){}});}"
        "  append(...items){for(const it of items){if(it==null||it===false)continue;if(typeof it==='string'||typeof it==='number'){const t=new FakeNode(3);t.textContent=String(it);this.childNodes.push(t);}else{it.parentElement=this;if(it.nodeType===1)this.children.push(it);this.childNodes.push(it);}}}"
        "  prepend(...items){const add=[];for(const it of items){if(it==null||it===false)continue;if(typeof it==='string'||typeof it==='number'){const t=new FakeNode(3);t.textContent=String(it);add.push(t);}else{it.parentElement=this;add.push(it);}}this.childNodes.unshift(...add);this.children=this.childNodes.filter(n=>n.nodeType===1);}"
        "  replaceChildren(...items){this.children=[];this.childNodes=[];this.append(...items);}"
        "  insertBefore(child,ref){const i=this.childNodes.indexOf(ref);if(i<0)this.append(child);else{child.parentElement=this;this.childNodes.splice(i,0,child);this.children=this.childNodes.filter(n=>n.nodeType===1);}return child;}"
        "  remove(){const p=this.parentElement;if(p){p.children=p.children.filter(x=>x!==this);p.childNodes=p.childNodes.filter(x=>x!==this);this.parentElement=null;}}"
        "  focus(){}"
        "  closest(){return null;}"
        "  contains(n){return n===this||this._walk().includes(n);}"
        "  matches(sel){return sel.split(',').some(part=>{part=part.trim();if(part.startsWith('.'))return this.classList.contains(part.slice(1));if(part.startsWith('[')&&part.endsWith(']')){const inner=part.slice(1,-1);return this.hasAttribute(inner.split('=')[0]);}return this.tagName===part.toUpperCase();});}"
        "  _walk(out=[]){for(const c of this.children){out.push(c);c._walk(out);}return out;}"
        "  querySelector(sel){return this.querySelectorAll(sel)[0]||null;}"
        "  querySelectorAll(sel){"
        "    if(sel.startsWith(':scope>')){const sub=sel.slice(7);return this.children.filter(c=>c.matches(sub));}"
        "    return this._walk().filter(c=>c.matches(sel));"
        "  }"
        "  get childElementCount(){return this.children.length;}"
        "  get firstChild(){return this.childNodes[0]||null;}"
        "  get firstElementChild(){return this.children[0]||null;}"
        "  get lastElementChild(){return this.children[this.children.length-1]||null;}"
        "  get textContent(){return this.childNodes.map(c=>c.textContent||'').join('');}"
        "  set textContent(v){const t=new FakeNode(3);t.textContent=String(v);this.children=[];this.childNodes=[t];}"
        "}"
        "class FakeButton extends FakeElement { constructor(){ super('button'); } }"
        "class FakeAnchor extends FakeElement { constructor(){ super('a'); } }"
        "globalThis.Node=FakeNode;"
        "globalThis.Element=FakeElement;"
        "globalThis.HTMLElement=FakeElement;"
        "globalThis.HTMLButtonElement=FakeButton;"
        "globalThis.HTMLAnchorElement=FakeAnchor;"
        "globalThis.CSS={escape:s=>String(s)};"
        "globalThis.requestAnimationFrame=()=>1;"
        "globalThis.cancelAnimationFrame=()=>{};"
        "globalThis.document={"
        "  cookie:'',"
        "  body:new FakeElement('body'),"
        "  activeElement:null,"
        "  createElement:tag=>String(tag).toLowerCase()==='button'?new FakeButton():String(tag).toLowerCase()==='a'?new FakeAnchor():new FakeElement(tag),"
        "  createElementNS:(_ns,tag)=>new FakeElement(tag),"
        "  createTextNode:t=>{const n=new FakeNode(3);n.textContent=String(t);return n;},"
        "  getElementById:()=>null,"
        "  querySelector:()=>null,"
        "  querySelectorAll:()=>[],"
        "  addEventListener:()=>{},"
        "  removeEventListener:()=>{},"
        "};"
        "globalThis.location={hash:''};"
        "globalThis.window={location:globalThis.location,matchMedia:()=>({matches:true,addEventListener:()=>{}}),addEventListener:()=>{},localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}};"
        "globalThis.matchMedia=globalThis.window.matchMedia;"
        "globalThis.localStorage=globalThis.window.localStorage;"
        "globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};"
        "globalThis.MutationObserver=class{observe(){}disconnect(){}};"
        f"const DOM_URL={json.dumps((client_modules / 'dom.js').as_uri())};"
        f"const SCHEDULE_URL={json.dumps((client_modules / 'schedule.js').as_uri())};"
        f"const WEEK_URL={json.dumps((client_modules / 'planner_week.js').as_uri())};"
        "const dom=await import(DOM_URL);"
        "const sched=await import(SCHEDULE_URL);"
        "const week=await import(WEEK_URL);"
        "const input=JSON.parse(process.argv[1]);"
        f"const out=await (async()=>{{{body}}})();"
        "console.log(JSON.stringify(out));"
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(result.stdout)


def test_phone_schedule_scope_defaults_to_own_duties_for_every_role_and_preserves_exceptions(client_modules):
    """Every schedule-permitted role with a linked person defaults to own published duties on phone Schedule
    with planning badges hidden and footer status pill kept; explicit Everyone/target links, ?approve=/?rota=
    reviews, unlinked accounts, and desktop/operator phone mode behave as specified."""
    role_sets = [
        *[([r], r) for r in ROLE_NAMES],
        (['coordinator', 'staff'], 'coordinator+staff'),
        (['approver', 'staff'], 'approver+staff'),
        (['admin', 'staff'], 'admin+staff'),
        (['auditor', 'staff'], 'auditor+staff'),
        (['programme_lead', 'staff'], 'programme_lead+staff'),
        (['admin', 'coordinator', 'staff'], 'admin+coordinator+staff'),
    ]
    body = """
    const permits = (roles, ...keys) => keys.some(k => dom.hasAccess(roles, k));
    const evalRole = (roles, overrides) => {
      const team = dom.grants(roles, 'schedule.read_team');
      const staff = permits(roles, dom.CAPABILITY.STAFF);
      const plannerRole = permits(
        roles,
        dom.CAPABILITY.COORDINATOR,
        dom.CAPABILITY.APPROVER,
        dom.CAPABILITY.PROGRAMME_LEAD,
        dom.CAPABILITY.AUDITOR,
      );
      return {
        team,
        staff,
        plannerRole,
        scope: sched.phoneScheduleScope({
          phoneLite: true,
          phoneDraftOpen: false,
          team,
          staff,
          plannerRole,
          personId: 'p1',
          allDuties: false,
          mineOnly: false,
          explicitTarget: false,
          hasSource: false,
          ...overrides,
        }),
      };
    };

    const out = {};
    for (const [roles, label] of input.roleSets) {
      out[label] = {
        phoneLinkedDefault: evalRole(roles, {}),
        phoneLinkedEveryone: evalRole(roles, {allDuties: true}),
        phoneLinkedTarget: evalRole(roles, {explicitTarget: true}),
        phoneUnlinked: evalRole(roles, {personId: null}),
        phoneReviewApprove: evalRole(roles, {phoneDraftOpen: true}),
        desktopDefault: evalRole(roles, {phoneLite: false}),
        desktopMineOnly: evalRole(roles, {phoneLite: false, mineOnly: true}),
      };
    }
    return out;
    """
    got = _run_node(client_modules, body, {'roleSets': role_sets})

    schedule_linked_roles = [
        'staff', 'coordinator', 'approver', 'admin', 'auditor', 'programme_lead',
        'coordinator+staff', 'approver+staff', 'admin+staff', 'auditor+staff',
        'programme_lead+staff', 'admin+coordinator+staff',
    ]
    planner_roles = {
        'coordinator', 'approver', 'auditor', 'programme_lead',
        'coordinator+staff', 'approver+staff', 'auditor+staff',
        'programme_lead+staff', 'admin+coordinator+staff',
    }
    team_roles = planner_roles | {'admin', 'admin+staff'}

    for label in schedule_linked_roles:
        case = got[label]
        # 1. Default phone Schedule: own published duties for EVERY linked role, badges hidden, duty footer unit.
        default_scope = case['phoneLinkedDefault']['scope']
        assert default_scope == {
            'phonePublished': True,
            'ownOnly': True,
            'canTogglePublishedScope': True,
            'showingEveryone': False,
            'hidePlanningBadges': True,
            'footerUnit': 'duty',
        }, (label, default_scope)

        # 2. Explicit Everyone switch (?duties=all): whole department published duties, still phone published (no planning badges).
        everyone_scope = case['phoneLinkedEveryone']['scope']
        assert everyone_scope == {
            'phonePublished': True,
            'ownOnly': False,
            'canTogglePublishedScope': True,
            'showingEveryone': True,
            'hidePlanningBadges': True,
            'footerUnit': 'session' if label in planner_roles else 'duty',
        }, (label, everyone_scope)

        # 3. Explicit colleague/session link (?person=<other>, ?shift=, ?shifts=, ?service=):
        #    team readers open the targeted session/colleague; staff-only ?shift= stays on own duties.
        target_scope = case['phoneLinkedTarget']['scope']
        if label in team_roles:
            assert target_scope['ownOnly'] is False, (label, target_scope)
            assert target_scope['showingEveryone'] is True, (label, target_scope)
        else:
            assert target_scope['ownOnly'] is True, (label, target_scope)
        assert target_scope['hidePlanningBadges'] is True, (label, target_scope)

        # 4. Unlinked account on phone: clean read-only published view without toggle or planning badges.
        unlinked_scope = case['phoneUnlinked']['scope']
        assert unlinked_scope == {
            'phonePublished': True,
            'ownOnly': False,
            'canTogglePublishedScope': False,
            'showingEveryone': False,
            'hidePlanningBadges': True,
            'footerUnit': 'session' if label in planner_roles else 'duty',
        }, (label, unlinked_scope)

        # 5. Explicit ?approve=<id> / ?rota=<id> phone review exception preserves full rota + planning status pills.
        review_scope = case['phoneReviewApprove']['scope']
        assert review_scope['phonePublished'] is False, (label, review_scope)
        assert review_scope['hidePlanningBadges'] is False, (label, review_scope)
        if label in team_roles:
            assert review_scope['ownOnly'] is False, (label, review_scope)
        if label in planner_roles:
            assert review_scope['footerUnit'] == 'session', (label, review_scope)

        # 6. Desktop / phone_notice=False keeps desktop defaults intact (coordinator counts sessions in view).
        desk_scope = case['desktopDefault']['scope']
        assert desk_scope['phonePublished'] is False, (label, desk_scope)
        assert desk_scope['hidePlanningBadges'] is False, (label, desk_scope)
        if label in team_roles:
            assert desk_scope['ownOnly'] is False, (label, desk_scope)
            assert desk_scope['canTogglePublishedScope'] is False, (label, desk_scope)
        else:
            assert desk_scope['ownOnly'] is True, (label, desk_scope)
            assert desk_scope['canTogglePublishedScope'] is True, (label, desk_scope)
        if label in planner_roles:
            assert desk_scope['footerUnit'] == 'session', (label, desk_scope)


def test_phone_agenda_and_grid_enforce_own_duties_and_hide_planning_badges(client_modules):
    """Compiled planner_week.ts + schedule.ts:
    - Phone own-duty default filters out colleagues' sessions, hides day-header/item/grid planning issue markers,
      retains open-place vacancy chips (.ag-open), and leaves no orphan legend entries.
    - Empty own-duty week shows 'You have no duties this week' with a working 'Show everyone' control.
    - Review/desktop mode (hidePlanningBadges: false) keeps planning issue markers intact."""
    body = """
    dom.setWeekStart(0, 'UTC');
    const people = [
      {id: 'p1', revision: 1, display_name: 'Staff 01(test)'},
      {id: 'p2', revision: 1, display_name: 'Staff 02(test)'},
    ];
    const shifts = [
      {
        id: 's_own',
        assignment_type_id: 't1',
        location_id: 'loc1',
        service_ids: ['svc1'],
        start: '2026-10-05T08:00:00Z',
        end: '2026-10-05T12:00:00Z',
        cancelled: false,
        publication_id: 'pub1',
        type_snapshot: {name: 'Morning clinic', code: 'MC'},
        staffing: {places_open: 1},
        participants: [{id: 'a1', person_id: 'p1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z'}],
      },
      {
        id: 's_own_broken',
        assignment_type_id: 't1',
        location_id: 'loc1',
        service_ids: ['svc1'],
        start: '2026-10-06T08:00:00Z',
        end: '2026-10-06T12:00:00Z',
        cancelled: false,
        publication_id: 'pub1',
        type_snapshot: {name: 'Afternoon clinic', code: 'AC'},
        participants: [{id: 'a2', person_id: 'p1', start: '2026-10-06T08:00:00Z', end: '2026-10-06T12:00:00Z'}],
      },
      {
        id: 's_colleague',
        assignment_type_id: 't1',
        location_id: 'loc1',
        service_ids: ['svc1'],
        start: '2026-10-07T08:00:00Z',
        end: '2026-10-07T12:00:00Z',
        cancelled: false,
        publication_id: 'pub1',
        type_snapshot: {name: 'Colleague clinic', code: 'CC'},
        participants: [{id: 'a3', person_id: 'p2', start: '2026-10-07T08:00:00Z', end: '2026-10-07T12:00:00Z'}],
      },
    ];
    const validation = {
      valid: false,
      error_count: 2,
      warning_count: 0,
      coverage: [
        {shift_id: 's_own', status: 'gap', required: 2, scheduled: 1, available_eligible: 1, places_needed: 2, places_filled: 1, places_open: 1},
      ],
      findings: [
        {code: 'NOT_ELIGIBLE', severity: 'error', shift_id: 's_own_broken', person_id: 'p1', message: 'Not eligible'},
        {code: 'DURATION_LIMIT', severity: 'error', shift_id: 's_own_broken', message: 'Session exceeds duration limit'},
        {code: 'NOT_ELIGIBLE', severity: 'error', shift_id: 's_colleague', person_id: 'p2', message: 'Not eligible'},
      ],
    };
    const period = sched.periodFor('week', '2026-10-05', 0);
    const ctx = {
      me: {
        identity_id: 'id-coord',
        person_id: 'p1',
        display_name: 'Staff 01(test)',
        roles: ['coordinator'],
        organisation: {id: 'o1', name: 'Org', timezone: 'UTC', week_start: 0},
        department: {id: 'd1', name: 'Dept'},
      },
      catalogues: {
        people,
        locations: [{id: 'loc1', name: 'Room 1'}],
        services: [{id: 'svc1', name: 'Clinic A'}],
        assignment_types: [{id: 't1', name: 'Morning clinic', code: 'MC', colour: 'teal'}],
        categories: [],
      },
      navigate: () => {},
      permits: () => true,
    };

    const renderAgenda = ({ownOnly, hidePlanningBadges, sourceShifts = shifts}) => {
      let showedEveryone = false;
      const {rota, unfiltered} = week.plannerSessions(sourceShifts, ownOnly ? 'p1' : null, false);
      const data = {
        workspace: {id: 'published', revision: 0, status: 'published', starts_on: period.days[0], ends_on: '2026-10-12', validation},
        shifts: unfiltered,
      };
      const hooks = {
        name: p => p ? p.display_name : '',
        code: p => p ? p.display_name : '',
        details: () => {},
        open: () => {},
        view: () => {},
        dnd: n => n,
        proposal: null,
        editable: false,
        fresh: true,
        checks: true,
        selected: new Set(),
        onSelect: () => {},
        refresh: async () => {},
        tallies: false,
        mine: ownOnly,
        hidePlanningBadges,
        unfiltered,
        rota,
        onShowEveryone: ownOnly ? () => { showedEveryone = true; } : undefined,
      };
      const root = week.dayAgenda(ctx, unfiltered, period, () => {}, hooks, {data});
      const showBtn = root.querySelectorAll('button').find(b => b.textContent.trim() === 'Show everyone');
      if (showBtn) showBtn.click();
      return {
        sessions: root.querySelectorAll('.ag-item').map(n => n.getAttribute('data-session')),
        openTexts: root.querySelectorAll('.ag-open').map(n => n.textContent.trim()),
        issueMarks: root.querySelectorAll('.iss-mark').length,
        agIssues: root.querySelectorAll('.ag-issue').length,
        mineBadges: root.querySelectorAll('.ag-mine-count').length,
        legendText: root.querySelector('.view-legend') ? root.querySelector('.view-legend').textContent : '',
        emptyHeading: root.querySelector('h2') ? root.querySelector('h2').textContent.trim() : '',
        showedEveryone,
      };
    };

    const renderGrid = ({hidePlanningBadges}) => {
      const data = {
        workspace: {id: 'published', revision: 0, status: 'published', starts_on: period.days[0], ends_on: '2026-10-12', validation},
        shifts,
      };
      const hooks = {
        name: p => p ? p.display_name : '',
        code: p => p ? p.display_name : '',
        details: () => {},
        open: () => {},
        view: () => {},
        dnd: n => n,
        proposal: null,
        editable: false,
        fresh: true,
        checks: true,
        selected: new Set(),
        onSelect: () => {},
        refresh: async () => {},
        tallies: false,
        mine: false,
        hidePlanningBadges,
        unfiltered: shifts,
        rota: shifts,
      };
      const root = week.weekGrid(ctx, data, shifts, period, () => {}, hooks);
      return {
        issueMarks: root.querySelectorAll('.iss-mark').length,
        cellMarks: root.querySelectorAll('.wk-cell-mark').length,
      };
    };

    return {
      phoneOwnDefault: renderAgenda({ownOnly: true, hidePlanningBadges: true}),
      phoneEveryone: renderAgenda({ownOnly: false, hidePlanningBadges: true}),
      phoneOwnEmpty: renderAgenda({ownOnly: true, hidePlanningBadges: true, sourceShifts: [shifts[2]]}),
      reviewOrDesktop: renderAgenda({ownOnly: false, hidePlanningBadges: false}),
      gridPhoneHidden: renderGrid({hidePlanningBadges: true}),
      gridDesktopShown: renderGrid({hidePlanningBadges: false}),
    };
    """
    got = _run_node(client_modules, body)

    # 1. Phone own-duty default: colleague session filtered out, planning issue badges hidden, vacancy chip retained.
    own = got['phoneOwnDefault']
    assert own['sessions'] == ['s_own', 's_own_broken'], own
    assert own['openTexts'] == ['1 open'], own
    assert own['issueMarks'] == 0, own
    assert own['agIssues'] == 0, own
    assert own['mineBadges'] == 0, own
    assert 'Must fix' not in own['legendText'], own

    # 2. Phone switched to Everyone: all sessions shown, planning issue badges still hidden.
    everyone = got['phoneEveryone']
    assert everyone['sessions'] == ['s_own', 's_own_broken', 's_colleague'], everyone
    assert everyone['openTexts'] == ['1 open'], everyone
    assert everyone['issueMarks'] == 0, everyone
    assert everyone['agIssues'] == 0, everyone

    # 3. Empty own-duty week (only colleague works): personal empty wording + working Show everyone button.
    empty_own = got['phoneOwnEmpty']
    assert empty_own['sessions'] == [], empty_own
    assert empty_own['emptyHeading'] == 'You have no duties this week', empty_own
    assert empty_own['showedEveryone'] is True, empty_own

    # 4. Review / desktop mode (hidePlanningBadges=False): planning issue markers remain visible.
    review = got['reviewOrDesktop']
    assert review['sessions'] == ['s_own', 's_own_broken', 's_colleague'], review
    assert review['issueMarks'] > 0, review
    assert review['agIssues'] > 0, review

    # 5. Grid layout respects hidePlanningBadges too.
    assert got['gridPhoneHidden'] == {'issueMarks': 0, 'cellMarks': 0}, got['gridPhoneHidden']
    assert got['gridDesktopShown']['issueMarks'] > 0, got['gridDesktopShown']
    assert got['gridDesktopShown']['cellMarks'] > 0, got['gridDesktopShown']


def test_my_duties_link_waits_only_for_the_needed_windows_and_retires_on_refusal(client_modules):
    body = """
    const {upcoming} = await import(new URL('agenda.js', SCHEDULE_URL));
    const api = await import(new URL('api.js', SCHEDULE_URL));
    const {default: assert} = await import('node:assert/strict');
    window.clearTimeout = clearTimeout;
    const tick = () => new Promise(resolve => setImmediate(resolve));
    const ctx = {me:{person_id:'me', organisation:{timezone:'UTC'}}};
    const today = Date.parse('2026-01-01T00:00Z'), RealDate = Date;
    globalThis.Date = class extends RealDate {
      constructor(...args) { super(...(args.length ? args : [today])); }
      static now() { return today; }
    };
    const iso = days => new Date(today + days * 86400000).toISOString();
    const duty = day => ({kind:'duty', person_id:'me', source_id:'s', id:day, start:iso(day), end:iso(day+1)});
    const fail = status => new api.ApiError('DENIED','',status);
    async function open(first=[]) {
      const reads = [], visits = [];
      const read = path => new Promise((ok, reject) => {
        const reply = (versions,...events) => ok({events,input_revision:1,availability_revision:1,...versions});
        reads.push({path, send:(...events)=>reply({},...events), reply, reject});
      });
      const nextDuty = async withdraw => {
        const [next] = (await upcoming(ctx, 1, read, withdraw)).duties;
        return next && {label:next.start, go:()=>visits.push(next.id)};
      };
      const node = sched.scheduleEmpty('week',{filtered:false, hooks:{mine:true,nextDuty}});
      node.isConnected = true;
      assert.equal(reads.length,1);
      reads[0].send(...first);
      await tick();
      assert.equal(reads.length, first.length ? 1 : 4);
      return {node, reads, visits, link:()=>node.querySelector('button')};
    }
    const hit = await open([duty(1)]);
    assert.equal(hit.link().textContent,iso(1));
    const fast = await open();
    assert.deepEqual(fast.reads.map(r=>new URLSearchParams(r.path.split('?')[1]).get('start')),
                     [0,14,45,76].map(day=>iso(day).slice(0,10)));
    fast.reads[1].send(duty(24), duty(16), {...duty(16),start:iso(15)}, {...duty(14),cancelled:true},
                       {...duty(14),person_id:'other'});
    await tick();
    assert.equal(fast.link()?.textContent,iso(16));
    fast.link().click();
    fast.reads[2].reject(new Error('dropped'));
    fast.reads[3].send(duty(90));
    await tick();
    assert.deepEqual(fast.visits,[16]);
    assert.equal(fast.node.querySelectorAll('button').length,1);
    const retained = fast.link();
    fast.node.isConnected = false;
    retained.click();
    assert.deepEqual(fast.visits,[16]);
    for (const dropped of [false,true]) {
      const gap = await open();
      gap.reads[3].send(duty(91));
      gap.reads[2].send(duty(52));
      await tick();
      assert.equal(gap.link(),null);
      if (dropped) gap.reads[1].reject(new Error('dropped'));
      else gap.reads[1].send();
      await tick();
      assert.equal(gap.link()?.textContent,dropped ? undefined : iso(52));
    }
    for (const stop of [r=>r.reject(fail(401)), r=>r.reject(fail(403)), ()=>api.leavePage(), ()=>api.clearSessionState(),
                        r=>r.reply({input_revision:2}), r=>r.reply({availability_revision:2})]) {
      for (const early of [true,false]) {
        const view = await open();
        if (early) { stop(view.reads[3]); await tick(); }
        view.reads[1].send(duty(15));
        await tick();
        const link = view.link();
        if (!early) {
          assert.equal(link.textContent,iso(15));
          link.click();
          stop(view.reads[3]);
        }
        view.reads[2].send(duty(55));
        await tick();
        assert.equal(view.link(),null);
        link?.click();
        assert.deepEqual(view.visits,early ? [] : [15]);
      }
    }
    // Wide Home also asks for one duty. It must still see the final read settle before it can save.
    let finish, count=0, shown=false;
    const home = upcoming(ctx,1,async () => {
      if (++count===4) return new Promise(resolve=>{finish=resolve;});
      return {events:count===2 ? [duty(18)] : []};
    }).then(result=>{shown=true;return result;});
    await tick();
    assert.equal(count,4);
    assert.equal(shown,false);
    finish({events:[]});
    assert.equal((await home).duties[0].id,18);
    return true;
    """
    assert _run_node(client_modules, body)


def test_next_duty_rechecks_cached_windows_before_navigation(client_modules):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    reads = cut(app, r'\n(const latestDuties = .*?\nasync function readDutyCalendar\(.*?\n\})\n')
    hook = cut(app, r'\n    (const nextDuty = .*?\n    \};)\n')
    body = """
    const {default: assert} = await import('node:assert/strict');
    const {upcoming, upcomingPaths} = await import(new URL('agenda.js', SCHEDULE_URL));
    const {ApiError, get, keptReads, request, pageReadSignal} = await import(new URL('api.js', SCHEDULE_URL));
    const {WEB_KEPT_READS} = await import(new URL('generated.js', SCHEDULE_URL));
    const {toLocal, formatDay} = dom, zoneNow = 'UTC', scope = {ownOnly:true};
    const tick = () => new Promise(resolve => setImmediate(resolve));
    Object.assign(window, {clearTimeout, setTimeout, dispatchEvent(){}});
    let now = Date.parse('2026-01-01T00:00Z');
    globalThis.Date = class extends Date {
      constructor(...args) { super(...(args.length ? args : [now])); }
      static now() { return now; }
    };
    const duty = day => ({kind:'duty', person_id:'me', id:day,
                         start:day+'T08:00Z', end:day+'T16:00Z'});
    function shortcut() {
      const me = {person_id:'me', organisation:{timezone:zoneNow,input_revision:1,availability_revision:1}};
      const ctx = () => ({me}), visits = [], navigate = path => visits.push(path);
    """ + reads + hook + """
      return {paths:upcomingPaths(me.person_id),visits,nextDuty};
    }
    for (const held of [0,1,3]) for (const refused of [true,false]) {
      const {paths,visits,nextDuty} = shortcut(), other = '/api/publications';
      const cached = path => Response.json({events:path===paths[1] ? [duty('2026-01-17')] : [],
                                            input_revision:1,availability_revision:1});
      globalThis.fetch = async path => cached(path);
      await Promise.all([...paths,other].map(path => get(path)));
      now += WEB_KEPT_READS.fresh_ms;
      // A second background check holds the page's redraw. The shortcut must handle its own refusal.
      const calls = [];
      let answer, finish, node;
      globalThis.fetch = async path => {
        if (path===other) return new Promise(resolve=>{finish=resolve;});
        calls.push(path);
        return path===paths[held] ? new Promise(resolve=>{answer=resolve;}) : cached(path);
      };
      await keptReads(async () => {
        await get(other);
        node = sched.scheduleEmpty('week',{filtered:false,hooks:{mine:true,nextDuty}});
        node.isConnected = true;
        await tick();
      },()=>{});
      const retained = node.querySelector('button');
      const events = held===0 ? [duty('2026-01-02')] : [];
      answer(refused ? Response.json({error:{code:'DENIED',message:'Denied'}},{status:403})
                     : Response.json({events,input_revision:2,availability_revision:1}));
      await tick();
      retained?.click();
      const link = node.querySelector('button');
      link?.click();
      finish(cached(other));
      await tick();
      const replaced = held===0 && !refused;
      assert.deepEqual(visits,replaced ? ['schedule/week/2026-01-02'] : []);
      assert.equal(Boolean(retained),held===3);
      assert.equal(Boolean(link),replaced);
      assert.deepEqual(calls,held===0 ? paths.slice(0,1) : paths);
    }
    // A recent second-window hit predicts two conditional reads, never the answer.
    for (const outcome of ['unchanged','earlier','later','refused','late refusal','dropped']) {
      const {paths,visits,nextDuty} = shortcut(), calls = [], send = [];
      const calendar = (...events) => Response.json({events,input_revision:1,availability_revision:1},
                                                   {headers:{ETag:'"calendar"'}});
      const unchanged = () => new Response(null,{status:304});
      const refused = () => Response.json({error:{code:'DENIED',message:'Denied'}},{status:403});
      globalThis.fetch = async path => path===paths[1] ? calendar(duty('2026-01-17')) : calendar();
      await Promise.all(paths.map(path=>get(path)));
      globalThis.fetch = (path,options) => new Promise(resolve=>{
        calls.push([path,options.headers.get('If-None-Match')]);
        send[paths.indexOf(path)] = resolve;
      });
      const node = await keptReads(async()=>sched.scheduleEmpty('week',{filtered:false,hooks:{mine:true,nextDuty}}),()=>{});
      node.isConnected = true;
      const link = () => node.querySelector('button');
      const expected = paths.map(path=>[path,'"calendar"']);
      assert.deepEqual(calls,expected.slice(0,2));
      assert.equal(link(),null);
      if (outcome==='late refusal') {
        send[0](calendar(duty('2026-01-02')));
        await tick();
        const retained = link();
        assert.ok(retained);
        send[1](refused());
        await tick();
        retained.click();
        assert.equal(link(),null);
      } else {
        send[1](outcome==='later' ? calendar() : unchanged());
        await tick();
        assert.equal(link(),null);
        send[0](outcome==='earlier' ? calendar(duty('2026-01-02')) : outcome==='refused' ? refused()
                : outcome==='dropped' ? Promise.reject(new Error('dropped')) : unchanged());
        await tick();
        if (outcome==='later') {
          assert.deepEqual(calls,expected);
          send[3](calendar(duty('2026-03-27')));
          send[2](unchanged());
          await tick();
        }
        link()?.click();
      }
      const day = {unchanged:'2026-01-17',earlier:'2026-01-02',later:'2026-03-27'}[outcome];
      assert.deepEqual(visits,day ? ['schedule/week/'+day] : []);
      assert.deepEqual(calls,outcome==='later' ? expected : expected.slice(0,2));
    }
    return true;
    """
    assert _run_node(client_modules, body)


def test_app_wiring_hides_phone_planning_badges_and_keeps_footer_status_pill():
    """Single-source wiring guard in app.ts and home.ts for phone Schedule own-duty default,
    planning-badge suppression (nav count, topbar .pc-chip, agenda/year checks) and footer status pill retention."""
    app_src = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    home_src = (ROOT / 'apps/web/src/home.ts').read_text(encoding='utf-8')

    # Single-source scope helper used throughout Schedule.
    assert 'phoneScheduleScope({' in app_src
    assert 'const changeChip=pubHooks&&!scope.hidePlanningBadges?changesChip(changePubs,pubHooks,w?.id):null;' in app_src
    assert 'hidePlanningBadges:scope.hidePlanningBadges' in app_src
    assert 'plannerSessions(shown.shifts,scope.ownOnly&&me!.person_id||null,' in app_src
    assert "if(scope.canTogglePublishedScope)panel.append(...segment('Published duties',[['mine','My duties'],['all','Everyone']],scope.showingEveryone?'all':'mine'" in app_src

    # Sidebar Schedule planning badge (draft open places / rotas waiting) suppressed on phone navigation.
    assert "const badge=b.dataset.route==='schedule'\n      ?(!desktopNow()?undefined:scheduleReviews" in app_src

    # Footer status pill retained with unit driven by scope.footerUnit ('duty' vs 'session').
    assert "el('span',{class:'muted footer-total'},schedView==='year'||failed&&!draftData?'':(scope.footerUnit==='duty'?plural(live.length,'duty','duties'):plural(live.length,'session'))+' in view')" in app_src
    assert '!scope.hidePlanningBadges&&attention>0?' in app_src

    # Home's 'All' link resets to ?duties=mine on phone for any linked role.
    assert "ctx.me.person_id&&(hooks.phone||grants(ctx.me.roles,'ui.staff')&&!grants(ctx.me.roles,'schedule.read_team'))" in home_src
