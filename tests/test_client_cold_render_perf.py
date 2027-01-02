"""Cold-render bundle isolation, GPU-composited skeleton CSS, and incremental patch parity guards."""
import json
import re
from pathlib import Path

from scripts.check_web_import_cycles import graph

from .test_client_app_fragments import node

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'


def reached(edges, entry):
    seen, todo = set(), [entry]
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += edges.get(name, [])
    return seen


def test_config_requests_and_rules_cold_graphs_stay_decoupled_from_heavy_subpages(client_modules):
    edges = graph(client_modules)
    app = reached(edges, 'app')
    config_extra = reached(edges, 'config_pages') - app
    requests_extra = reached(edges, 'requests') - app
    rules_extra = reached(edges, 'rules_pages') - app
    wb_rules_extra = reached(edges, 'wb_rules') - app
    home_graph = reached(edges, 'home')

    # Configuration cold bundle must not pull in Schedule, Forms, or lazy sub-pages.
    assert config_extra.isdisjoint({
        'forms', 'leave_forms', 'bulk_change', 'draft_impact', 'supervisor_options',
        'planner_week', 'planner_rules', 'schedule', 'view_settings',
        'governance', 'sheet', 'rotation_board', 'branding_settings', 'autoschedule_settings',
        'scheduling_groups', 'ai_provider', 'integrations', 'sign_in_config', 'notifications',
        'agent_access', 'staff_import', 'leave_balances',
    }), sorted(config_extra)

    # Requests cold bundle must not pull in Leave forms, Wish calendar, Governance routing, or Schedule.
    assert requests_extra.isdisjoint({
        'leave_forms', 'wishes', 'governance', 'forms', 'planner_week', 'schedule',
    }), sorted(requests_extra)

    # Rules & Rules workbench cold bundles must not pull in Print/Export, Schedule, or (for wb_rules) Forms.
    assert rules_extra.isdisjoint({
        'schedule_export', 'rules_pack', 'schedule_print', 'export_layout', 'export_render',
        'planner_week', 'planner_rules', 'schedule', 'view_settings', 'zip',
    }), sorted(rules_extra)
    assert wb_rules_extra.isdisjoint({
        'schedule_export', 'rules_pack', 'schedule_print', 'export_layout', 'export_render',
        'planner_week', 'planner_rules', 'schedule', 'view_settings', 'zip', 'forms',
    }), sorted(wb_rules_extra)

    # Home must not pull in the full Wishes calendar module just for wish wording helpers.
    assert 'wishes' not in home_graph


def test_skeleton_and_top_progress_animations_are_gpu_composited_and_paused_while_hidden():
    css = APP_CSS.read_text(encoding='utf-8')
    assert '.loading.sk-wait .sk' in css and 'animation:none' in css
    shimmer = re.search(r'@keyframes shimmer\{([^}]*)\}', css)
    assert shimmer and 'background-position' not in shimmer.group(1)
    top_progress = re.search(r'@keyframes top-progress\{([^}]*)\}', css)
    assert top_progress and 'left:' not in top_progress.group(1) and 'transform:' in top_progress.group(1)


def test_cached_date_formatters_and_weakmap_lookups_preserve_exact_output(client_modules):
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
globalThis.window=globalThis;
globalThis.addEventListener=()=>{};globalThis.dispatchEvent=()=>true;
globalThis.location={hash:'',href:'http://x/'};
globalThis.document={cookie:'',addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[]};
const [rrw, sl, td, sa, ww, js, det, cfg] = await Promise.all([
  import(base + 'rota_rule_words.js'),
  import(base + 'schedule_layout.js'),
  import(base + 'timeline_dates.js'),
  import(base + 'schedule_axes.js'),
  import(base + 'wish_words.js'),
  import(base + 'job_state_api.js'),
  import(base + 'details.js'),
  import(base + 'config_pages.js'),
]);
const listA = [{id: 'p1', display_name: 'Dr Alice'}, {id: 'p2', display_name: 'Dr Bob'}];
const listB = [{id: 'p1', display_name: 'Dr Alice Updated'}];
const ctxA = {catalogues: {people: listA, policies: [
  {id: 'old', status: 'retired', created_at: '2026-02-01T00:00:00Z', definition: {calendar_entry_id: 'e1'}},
  {id: 'a', status: 'active', created_at: '2026-01-01T00:00:00Z', definition: {calendar_entry_id: 'e1'}},
  {id: 'b', status: 'proposed', created_at: '2026-01-15T00:00:00Z', definition: {calendar_entry_id: 'e1'}},
]}};
const ctxB = {catalogues: {people: listB}};
console.log(JSON.stringify({
  dayTitle: [rrw.dayTitle('2026-10-05'), rrw.dayTitle('2026-10-05')],
  weekday: [sl.weekdayName('2026-10-05', 'short'), sl.weekdayName('2026-10-05', 'narrow'), sl.weekdayName('2026-10-05', 'long')],
  timelineFmt: td.shortDay('2026-09-10'),
  buckets: sa.bucketsOf(['2026-10-05', '2026-10-06'], 'day', 0, 'UTC', '2026-10-05').list.map(b => [b.head, b.sub]),
  periodName: [ww.periodName('month', '2026-10-01'), ww.periodName('quarter', '2026-10-01')],
  causeWords: js.causeWords({kind: 'wish', actor: 'Dr Alice', about: '', date: '2026-12-17'}),
  nameA: [det.nameIn(ctxA, 'p1'), det.nameIn(ctxA, 'p2')],
  nameB: det.nameIn(ctxB, 'p1'),
  protectedId: cfg.protectedTimeRule(ctxA, 'e1')?.id ?? null,
}));
process.exit(0);
""")
    assert got['dayTitle'] == ['Monday 5 Oct', 'Monday 5 Oct']
    assert got['weekday'] == ['Mon', 'M', 'Monday']
    assert got['timelineFmt'] == '10 Sep'
    assert got['buckets'] == [['Mon', '5'], ['Tue', '6']]
    assert got['periodName'] == ['October 2026', 'the quarter from Oct 2026']
    assert got['causeWords'] == 'Dr Alice added a wish for Thu 17 Dec while it ran.'
    assert got['nameA'] == ['Dr Alice', 'Dr Bob']
    assert got['nameB'] == 'Dr Alice Updated'
    assert got['protectedId'] == 'b'


def test_date_formatter_cache_keys_options_and_caps_at_500(client_modules):
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
globalThis.window=globalThis;
globalThis.addEventListener=()=>{};globalThis.dispatchEvent=()=>true;
globalThis.location={hash:'',href:'http://x/'};
globalThis.document={cookie:'',addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[]};
const dom = await import(base + 'dom.js');
const sample = new Date('2026-10-05T12:00:00Z');
const shortFmt = dom.dateFormatter('same', 'UTC', {month: 'short', day: 'numeric'}, 'en-GB');
const longFmt = dom.dateFormatter('same', 'UTC', {month: 'long', day: 'numeric'}, 'en-GB');
const reorderedFmt = dom.dateFormatter('same', 'UTC', {day: 'numeric', month: 'short', year: undefined}, 'en-GB');
let last500 = null;
for (let i = 0; i < 498; i++) {
  last500 = dom.dateFormatter(`cap-${i}`, 'UTC', {day: 'numeric'}, 'en-GB');
}
const hitAt500First = dom.dateFormatter('same', 'UTC', {month: 'short', day: 'numeric'}, 'en-GB') === shortFmt;
const hitAt500Last = dom.dateFormatter('cap-497', 'UTC', {day: 'numeric'}, 'en-GB') === last500;
// Inserting entry 501 must evict when size >= 500 so cache never exceeds 500 entries.
dom.dateFormatter('cap-498', 'UTC', {day: 'numeric'}, 'en-GB');
const evictedFirst = dom.dateFormatter('same', 'UTC', {month: 'short', day: 'numeric'}, 'en-GB') !== shortFmt;
const evictedLast = dom.dateFormatter('cap-497', 'UTC', {day: 'numeric'}, 'en-GB') !== last500;
console.log(JSON.stringify({
  distinctInstances: shortFmt !== longFmt,
  deterministicKeyOrder: shortFmt === reorderedFmt,
  shortOut: shortFmt.format(sample),
  longOut: longFmt.format(sample),
  hitAt500First,
  hitAt500Last,
  evictedFirst,
  evictedLast,
}));
process.exit(0);
""")
    assert got['distinctInstances'] is True
    assert got['deterministicKeyOrder'] is True
    assert got['shortOut'] == '5 Oct'
    assert got['longOut'] == '5 October'
    assert got['hitAt500First'] is True
    assert got['hitAt500Last'] is True
    assert got['evictedFirst'] is True
    assert got['evictedLast'] is True


def test_leave_findings_reuse_only_calendar_days_across_fresh_replies(client_modules):
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
globalThis.document={cookie:''};
const {plainFindings}=await import(base+'findings.js');
const {hydrateShiftWire}=await import(base+'api.js');
const {lastIncludedDate}=await import(base+'date_picker.js');
let built=0, formatted=0;
Intl.DateTimeFormat=new Proxy(Intl.DateTimeFormat, {construct(target,args){
  built++;
  const formatter=new target(...args), format=formatter.format;
  Object.defineProperty(formatter,'format',{value:date=>{formatted++;return format(date);}});
  return formatter;
}});
const read=leaves=>{
  const items=leaves.map((leave,i)=>({code:'UNAVAILABLE',severity:'error',message:'raw',person_id:'p'+i,leave}));
  const reply=plainFindings(hydrateShiftWire(JSON.parse(JSON.stringify({part:'validation',items}))));
  return reply.items.map(f=>f.message);
};
const single={type:'Study',starts_on:'2028-09-05',ends_on:'2028-09-05',note:'Workshop'};
const batch=[single,{...single,ends_on:'2028-09-09',note:''},
  {type:'Annual',starts_on:'2028-09-09',ends_on:'2028-10-01'},
  {type:'Annual',starts_on:'2028-12-31',ends_on:'2029-01-01'},
  {type:'Annual',starts_on:'2028-02-29',ends_on:lastIncludedDate('2028-03-01T00:00:00')}];
const hidden=read([undefined]), before=[built,formatted];
const cold=read(batch), first=[built,formatted];
const warm=read(Array(100).fill(batch).flat());
const changed=read([{...single,type:'Annual',note:'Updated'},{...single,type:'Other',note:undefined},undefined]);
const after=[built,formatted];
let invalid;
try{read([{...single,ends_on:'bad-date'}]);}catch(error){invalid=error.name;}
console.log(JSON.stringify({hidden,before,cold,first,warm,changed,after,invalid}));
""")
    hidden = 'Recorded leave or unavailability at this time.'
    assert got['hidden'] == [hidden]
    assert got['cold'] == ['Study · 5 Sep · Workshop', 'Study · 5–9 Sep', 'Annual · 9 Sep – 1 Oct',
                           'Annual · 31 Dec – 1 Jan', 'Annual · 29 Feb']
    assert got['warm'] == got['cold'] * 100
    assert got['changed'] == ['Annual · 5 Sep · Updated', 'Other · 5 Sep', hidden]
    assert got['invalid'] == 'RangeError'
    assert got['before'] == [0, 0]
    # Two formatters, seven distinct (date, show month) pairs. Fresh replies need no more of either.
    assert got['first'] == got['after'] == [2, 7]


def test_service_worker_install_caps_concurrent_precaching():
    web = ROOT / 'apps/web/dist'
    got = node(f"const swPath={json.dumps(str(web / 'sw.js'))};" + r"""
import fs from 'node:fs';import vm from 'node:vm';
const origin='https://rota.test', handlers={};
let active=0, peak=0, count=0;
const cache={
  entries:new Map(),
  async keys(){return [];},
  async add(f){
    active++; peak=Math.max(peak, active); count++;
    await new Promise(r=>setTimeout(r, 1));
    this.entries.set(f, true);
    active--;
  },
};
const caches={async open(){return cache;}, async keys(){return [];}, async delete(){return true;}};
vm.runInNewContext(fs.readFileSync(swPath, 'utf8'), {
  URL, Response, caches, location:{origin}, setTimeout,
  self:{addEventListener:(n,f)=>handlers[n]=f, skipWaiting:async()=>{}, clients:{claim:async()=>{}, matchAll:async()=>[]}},
});
let done;
handlers.install({waitUntil:p=>done=p});
await done;
console.log(JSON.stringify({peak, count}));
process.exit(0);
""")
    assert got['count'] > 10
    assert got['peak'] <= 2, got

