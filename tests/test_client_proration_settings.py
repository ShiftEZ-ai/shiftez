"""Client-side proration basis/weekdays formatting, preservation and quota explanation wording."""
import json
import subprocess

from tests.test_client_toast_save import FAKE_DOM


def _run(client_modules, expression, payload=None):
    script = (
        f"const rc=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
        f"const f=await import({json.dumps((client_modules / 'forms.js').as_uri())});"
        f"const fi=await import({json.dumps((client_modules / 'findings.js').as_uri())});"
        f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        f"const p=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));"
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(out.stdout)


def test_proration_setting_words_and_values_format_in_week_order(client_modules):
    result = _run(
        client_modules,
        "(()=>{const ctx={catalogues:{}},names={label:(_,v)=>v,tag:()=>undefined};"
        "d.setWeekStart(6,'UTC');"
        "const sundayFirst={basis:Object.fromEntries(p.bases.map(b=>[b,rc.settingValue(ctx,names,'proration_basis',b)])),"
        "weekdays:rc.settingValue(ctx,names,'proration_weekdays',[0,3,6]),"
        "clearedNull:rc.settingValue(ctx,names,'proration_weekdays',null),"
        "clearedUndef:rc.settingValue(ctx,names,'proration_weekdays',undefined),"
        "clearedEmpty:rc.settingValue(ctx,names,'proration_weekdays',[]),"
        "labels:[rc.settingWords('block_quota','proration_basis'),rc.settingWords('block_quota','proration_weekdays')]};"
        "d.setWeekStart(0,'UTC');"
        "return {...sundayFirst,mondayFirst:rc.settingValue(ctx,names,'proration_weekdays',[0,3,6])};})()",
        {'bases': ['department_days', 'rotation_weekdays', 'countable_session_days', 'eligible_duty_days']},
    )
    assert result['labels'] == ['Proration basis', 'Proration weekdays']
    assert result['basis'] == {
        'department_days': 'Department days',
        'rotation_weekdays': 'Rotation weekdays',
        'countable_session_days': 'Countable session days',
        'eligible_duty_days': 'Eligible duty days',
    }
    assert result['weekdays'] == 'Sunday, Monday, Thursday'
    assert result['mondayFirst'] == 'Monday, Thursday, Sunday'
    assert result['clearedNull'] == 'Every working day'
    assert result['clearedUndef'] == 'Every working day'
    assert result['clearedEmpty'] == 'Every working day'


def test_legacy_block_quota_form_preserves_proration_basis_and_weekdays(client_modules):
    result = _run(
        client_modules,
        "{both:f.preservedProration({proration_basis:'eligible_duty_days',proration_weekdays:[0,3]}),"
        "weekdaysOnly:f.preservedProration({proration_weekdays:[3]}),"
        "nullWeekdays:f.preservedProration({proration_basis:'rotation_weekdays',proration_weekdays:null}),"
        "empty:f.preservedProration({})}",
    )
    assert result == {
        'both': {'proration_basis': 'eligible_duty_days', 'proration_weekdays': [0, 3]},
        'weekdaysOnly': {'proration_weekdays': [3]},
        'nullWeekdays': {'proration_basis': 'rotation_weekdays'},
        'empty': {},
    }


def test_quota_proration_explanation_names_each_basis_and_selected_weekdays(client_modules):
    cases = [
        {'configured_amount': 7, 'amount': 7, 'working_days': 2, 'full_working_days': 5, 'status': 'fixed'},
        {'configured_amount': 7, 'amount': 0, 'working_days': 0, 'full_working_days': 5, 'status': 'zero'},
        {'configured_amount': 7, 'amount': 7, 'working_days': 5, 'full_working_days': 5, 'status': 'full'},
        {'configured_amount': 2, 'amount': 1, 'working_days': 1, 'full_working_days': 5},
        {'configured_amount': 6, 'amount': 3, 'working_days': 2, 'full_working_days': 5, 'basis': 'rotation_weekdays'},
        {'configured_amount': 6, 'amount': 4, 'working_days': 1, 'full_working_days': 2, 'basis': 'countable_session_days',
         'planned_days': 14, 'window_days': 21, 'weekdays': [0, 3]},
        {'configured_amount': 5, 'amount': 3, 'working_days': 1, 'full_working_days': 2, 'basis': 'eligible_duty_days',
         'weekdays': [0, 3, 6]},
        {'configured_amount': 6, 'amount': 6, 'working_days': 2, 'full_working_days': 2, 'basis': 'eligible_duty_days',
         'weekdays': [0, 3]},
        {'configured_amount': 5, 'amount': 5, 'working_days': 0, 'full_working_days': 0, 'basis': 'eligible_duty_days'},
        {'configured_amount': 5, 'amount': 0, 'working_days': 0, 'full_working_days': 0, 'basis': 'eligible_duty_days',
         'planned_days': 3, 'window_days': 7},
        {'configured_amount': 3, 'amount': 2, 'working_days': 5, 'full_working_days': 5, 'kept_days': 2, 'counted_days': 3},
        {'configured_amount': 3, 'amount': 2, 'working_days': 4, 'full_working_days': 5, 'kept_days': 2, 'counted_days': 3},
        {'status': 'zero', 'configured_amount': 3, 'amount': 0, 'working_days': 5, 'full_working_days': 5, 'kept_days': 0, 'counted_days': 3},
        {'configured_amount': 5, 'amount': 3, 'working_days': 3, 'full_working_days': 4, 'earlier_days': 1,
         'earlier_amount': 2},
        {'configured_amount': 1, 'amount': 1, 'working_days': 3, 'full_working_days': 5, 'weekdays': [0, 3],
         'unmatched_days': 4},
    ]
    result = _run(
        client_modules,
        "(()=>{d.setWeekStart(6,'UTC');return p.map(x=>({prorated:fi.prorated(x),calc:fi.prorationCalculation(x)}));})()",
        cases,
    )
    assert result == [
        {'prorated': ' (fixed amount, 2 of 5 days)', 'calc': '7 · fixed amount · 7'},
        {'prorated': ' (no counted days, 0 of 5 days)', 'calc': '7 · no counted days · 0'},
        {'prorated': ' (full amount, 5 of 5 days)', 'calc': '7 · full amount · 7'},
        {'prorated': ' (prorated: 1 of 5 days)', 'calc': '2 prorated by working days'},
        {'prorated': ' (prorated: 2 of 5 days by rotation schedule)', 'calc': '6 prorated by rotation weekdays'},
        {'prorated': ' (prorated: 1 of 2 matching session days, 14 of 21 planned days on Mon, Thu)',
         'calc': '6 prorated by matching session days on Mon, Thu'},
        {'prorated': ' (prorated: 1 of 2 eligible duty days on Sun, Mon, Thu)',
         'calc': '5 prorated by eligible duty days on Sun, Mon, Thu'},
        {'prorated': ' (2 of 2 eligible duty days on Mon, Thu)',
         'calc': '6 prorated by eligible duty days on Mon, Thu'},
        {'prorated': ' (0 of 0 eligible duty days, configured amount retained)',
         'calc': '5 prorated by eligible duty days'},
        {'prorated': ' (prorated: 0 of 0 eligible duty days, 3 of 7 planned days)',
         'calc': '5 prorated by eligible duty days'},
        {'prorated': ' (prorated: 2 of 3 days this rule counts)', 'calc': '3 prorated by the days this rule counts'},
        {'prorated': ' (prorated: 4 of 5 days, 2 of 3 days this rule counts)',
         'calc': '3 prorated by working days and the days this rule counts'},
        {'prorated': ' (no counted days, 0 of 3 days this rule counts)', 'calc': '3 · no counted days · 0'},
        {'prorated': ' (prorated: 3 of 4 days, after 1 earlier with 2)', 'calc': '5 prorated by working days'},
        {'prorated': ' (3 of 5 days on Mon, Thu, 4 without a duty this rule counts)',
         'calc': '1 prorated by working days on Mon, Thu'},
    ]


def test_single_weekday_setting_formats_day_name_in_summary_and_diff(client_modules):
    script = (
        FAKE_DOM
        + f"const rc=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
        + f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        + r"""
const ctx={catalogues:{}},names={label:(_,v)=>v,tag:()=>undefined};
d.setWeekStart(6,'UTC');
const allDays=[0,1,2,3,4,5,6].map(i=>rc.settingValue(ctx,names,'weekend_start',i));
const summary=`${rc.settingWords('weekend_shape','weekend_start')} ${rc.settingValue(ctx,names,'weekend_start',5)}`;
const namedField=rc.settingValue(ctx,names,'weekend_start_weekday',5);
const stringNum=rc.settingValue(ctx,names,'weekend_start','5');
const emptyVals={
  nullVal:rc.settingValue(ctx,names,'weekend_start',null),
  undefVal:rc.settingValue(ctx,names,'weekend_start',undefined),
  blankVal:rc.settingValue(ctx,names,'weekend_start',''),
};
const table=rc.settingsChange(
  ctx,
  names,
  {weekend_shape:{weekend_start:4},balance_goal:{weekend_start_weekday:0}},
  {weekend_shape:{weekend_start:5},balance_goal:{weekend_start_weekday:6}},
);
const diffRows=table.querySelector('tbody').querySelectorAll('tr').map(tr=>tr.querySelectorAll('td').map(td=>td.textContent));
console.log(JSON.stringify({allDays,summary,namedField,stringNum,emptyVals,diffRows}));
"""
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True, text=True, check=True, timeout=15,
    )
    got = json.loads(out.stdout)
    assert got['allDays'] == ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    assert got['summary'] == 'Weekend starts on Saturday'
    assert got['namedField'] == 'Saturday'
    assert got['stringNum'] == 'Saturday'
    assert got['emptyVals'] == {'nullVal': 'None', 'undefVal': 'None', 'blankVal': '—'}
    assert got['diffRows'] == [
        ['Weekend starts on', 'Friday', 'Saturday'],
        ['Weekend start weekday', 'Monday', 'Sunday'],
    ]


def test_quota_keep_reports_only_a_new_conflict_on_this_line(client_modules):
    from .test_client_app_fragments import cut, node
    from .test_client_menu_keep import SELECTORS
    from .test_client_reach_list_repaint import CLONE

    source = (client_modules / 'rule_catalogue.js').read_text(encoding='utf-8')
    helpers = cut(source, r'\n(const lineOfIssue = .*?)\nconst checked = new Map')
    validator = cut(source, r'\n\s*(const withLine = .*?)\n\s*const edit = button')
    got = node(FAKE_DOM + SELECTORS + CLONE
               + f"const rc=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
               + helpers + r"""
N.prototype.checkValidity=()=>true;
// The fake DOM treats an attribute inside :not as a positive match.
const matches=N.prototype.matches;
N.prototype.matches=function(s){return matches.call(this,s.replace('button:not([role=radio])',
  this.getAttribute('role')==='radio'?'never':'button'));};
const field='prorate_department_days';
const e={id:'workload_limit',name:'Workload',line_settings:{block_quota:[field,'reference_days']}};
const schema={properties:{rule:{discriminator:{mapping:{block_quota:'#/$defs/Quota'}}}},
  $defs:{Quota:{properties:{[field]:{type:'boolean',default:false},reference_days:{type:'integer'}}}}};
globalThis.fetch=async()=>Response.json({definition_schema:schema});
const own={block_quota:{[field]:false,reference_days:17}}, w={id:'mine',settings:own},s={day:'2026-10-04'};
const fresh=true,draft={lines:[{id:'other'}],settings:{}},withW=()=>[...draft.lines,w];
const issue=(field,message)=>({field,message,code:'INVALID_RULE_DEFINITION'});
const mine=issue('definition.rule.lines.1','Line 2: incompatible period');
const other=issue('definition.rule.lines.10','Another line');
let existing=false,offline=false;
const checkLines=async(_,body)=>{
  if(offline)throw new Error('Check unavailable.');
  return {issues:[other,issue('definition.rule.lines.1.numbers','Numbers'),
    ...(existing||body.lines[1].settings.block_quota[field]?[mine]:[])]};};
""" + validator + r"""
const anchor=new N('button');body.append(anchor);
const kept=[];
await rc.settingsPopover({me:{},catalogues:{}},e,anchor,own,true,v=>kept.push(v),0,undefined,withLine,true);
const pop=body.querySelector('.rc-settings'),toggle=pop.querySelector('input[type=checkbox]');
const keep=pop.querySelectorAll('button').find(b=>b.textContent==='Keep');
const press=async()=>{keep.click();await new Promise(resolve=>setImmediate(resolve));};
toggle.checked=true;
await press();
const alert=pop.querySelector('.rc-setting-error');
const refused={open:pop.isConnected,kept:kept.length,checked:toggle.checked,number:pop.querySelector('input[type=number]').value,
  role:alert?.getAttribute('role'),linked:!!alert&&toggle.getAttribute('aria-describedby').split(' ').includes(alert.id),
  invalid:toggle.getAttribute('aria-invalid'),message:alert?.textContent};
// A successful answer to an older edit cannot close the settings.
toggle.checked=false;
keep.click();
toggle.checked=true;
await new Promise(resolve=>setImmediate(resolve));
const staleIgnored=pop.isConnected&&!kept.length;
toggle.checked=false;
offline=true;
await press();
const retry=pop.querySelectorAll('button').find(b=>b.textContent==='Retry');
const retained=pop.isConnected&&!kept.length&&!!retry;
offline=false;
retry?.click();
await new Promise(resolve=>setImmediate(resolve));
existing=true;
const unrelated=await withLine({block_quota:{[field]:true}});
console.log(JSON.stringify({refused,retained,staleIgnored,closed:!pop.isConnected,kept,unrelated}));process.exit(0);
""")
    assert got['refused']['open'] and got['refused']['kept'] == 0, got
    assert got['staleIgnored']
    assert got['refused']['checked'] and got['refused']['number'] == '17'
    assert got['refused']['role'] == 'alert' and got['refused']['linked'] and got['refused']['invalid'] == 'true', got
    assert 'incompatible period' in got['refused']['message']
    assert got['retained'] and got['closed'] and got['kept'] == [{'block_quota': {'prorate_department_days': False, 'reference_days': 17}}]
    assert got['unrelated'] == []


def test_personal_quota_checks_the_proposal_without_changing_its_settings(client_modules):
    from .test_client_app_fragments import cut, node

    source = (client_modules / 'person_facts.js').read_text(encoding='utf-8')
    validator = cut(source, r'\n\s*(const action = `\$\{FAMILY\[kind\]\}.propose`;.*?)\n\s*return async \(\) =>')
    result = node(FAKE_DOM
                  + f"const {{wire,quotaAdjustmentIssues}}=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
                  + f"const {{previewBulk}}=await import({json.dumps((client_modules / 'bulk_change.js').as_uri())});"
                  + r"""
const FAMILY={workload:'person.workload'},kind='workload',p={id:'person'},e={id:'workload_limit',catalogue_version:2};
const enabled={input:{checked:true}},f=null,goal=null,cap=null;
const base={id:'line',measure:'duties',settings:{},numbers:{target:{level:'medium',value:4}}};
let period,existing=false;
const reads=[()=>{base.period=period;}],sent=[];
globalThis.fetch=async(path,options)=>{
  const {kind,payload}=JSON.parse(options.body),[{payload:fact}]=payload.items;
  const {period,settings}=fact.line;
  sent.push([path,kind,payload.item_kind,fact.person_id,period.kind,settings.block_quota.reference_days]);
  const problem=existing||(period.days&&settings.block_quota.prorate_department_days);
  return Response.json({items:[problem?{result:'problem',issues:[{code:'SOLVER_RULE_INCOMPATIBLE'}]}:{result:'waiting',issues:[]}]});};
""" + validator + r"""
const outcomes=[];
for(const kind of ['fixed','rolling','block']){
  period={kind,...(kind==='block'?{}:{days:7})};
  for(const on of [true,false]){
    const issues=await validateQuota({block_quota:{prorate_department_days:on,reference_days:17}});
    outcomes.push(issues.map(x=>x.field));}}
existing=true;
const prior=await validateQuota({block_quota:{prorate_department_days:true,reference_days:17}});
console.log(JSON.stringify({outcomes,sent,prior,settings:base.settings}));
""")
    conflict = ['block_quota.prorate_department_days']
    assert result['outcomes'] == [conflict, [], conflict, [], [], []]
    assert result['prior'] == [] and result['settings'] == {}
    assert {tuple(row[:4]) for row in result['sent']} == {
        ('/api/commands/preview', 'bulk.apply', 'person.workload.propose', 'person')}
    assert {tuple(row[4:]) for row in result['sent']} == {('fixed', 17), ('rolling', 17), ('block', 17)}


def test_quota_explanation_keeps_the_exact_fte_when_rounding_masks_the_reduction(client_modules):
    row = {'configured_amount': 1, 'amount': 1, 'status': 'prorated', 'numerator': 4, 'denominator': 5,
           'fte_factor': '4/5', 'working_days': 5, 'full_working_days': 5, 'window': {'required_now': 1}}
    assert _run(client_modules, '[fi.prorated(p),fi.prorationCalculation(p)]', row) == [
        ' (4/5 FTE, 1 required now)', '1 prorated at 4/5 FTE to 4/5 → 1']


def test_quota_calculation_shows_the_recorded_rounding_before_the_duty_offset(client_modules):
    row = {'configured_amount': 9, 'amount': 4, 'status': 'prorated', 'numerator': 9, 'denominator': 2,
           'fte_factor': '1/2', 'working_days': 5, 'full_working_days': 5}
    assert _run(client_modules, "fi.prorationCalculation(p,{mode:'offset',amount_before:5})", row) == (
        '9 prorated at 1/2 FTE to 9/2 → 5 · adjusted to 4 for other duties')
