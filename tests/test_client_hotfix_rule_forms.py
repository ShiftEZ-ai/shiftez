"""Editor form controls for continuity, alternation, companion pairing, order scope, quota partial-period basis/weekdays,
and balance-goal controls (forms.ts and balance_goal.ts), run through the real compiled client in Node and validated
against the canonical Pydantic contracts."""
import json
import subprocess

from packages.contracts.schemas import AllocationPreference, BalanceGoal, PolicyDefinition
from tests.test_client_form_answers import FORM_DOM

ALL_KINDS = [
    'restriction', 'min_rest', 'minimum_cover', 'maximum_participants', 'supervision_limit',
    'spread_evenly', 'supervision_continuity', 'duty_alternation', 'allocation_preference',
    'allocation_overtime', 'block_quota', 'balance_goal', 'absence_closure',
]


def _run_node(client_modules, body):
    script = (
        FORM_DOM
        + body
        .replace('FORMS_URI', json.dumps((client_modules / 'forms.js').as_uri()))
        .replace('GOAL_URI', json.dumps((client_modules / 'balance_goal.js').as_uri()))
        .replace('DATE_URI', json.dumps((client_modules / 'date_picker.js').as_uri()))
        .replace('ALL_KINDS_JSON', json.dumps(ALL_KINDS))
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_policy_form_supervision_continuity_controls_and_schema(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const checked=[];
globalThis.fetch=(path,opts)=>{
  path=String(path);
  if(path.includes('/api/policies/capabilities'))return Promise.resolve(json({rule_kinds:ALL_KINDS_JSON,always_mandatory_kinds:['minimum_cover','min_rest']}));
  if(path.includes('/api/policies/check')){checked.push(JSON.parse(opts.body).definition);return Promise.resolve(json({compatible:true,issues:[],people_now:2}));}
  return Promise.resolve(json({workspaces:[]}));
};
const f=await import(FORMS_URI);
const c={...ctx,catalogues:{categories:[{id:'cat-sup',name:'Lead Rank'}],people:[{id:'p1',display_name:'Dr Alpha'}],services:[],locations:[],assignment_types:[],programmes:[],cohorts:[],rotation_types:[],capabilities:[],date_sets:[],policies:[],tags:[]}};
await f.policyForm(c,'',{kind:'supervision_continuity',starts_on:'2026-10-01',rule:{kind:'supervision_continuity',minimum_pairings:2,period_days:21,same_supervisor:true,chain_rotations:false,supervisor_conditions:{match:'all',conditions:[{field:'category_ids',op:'any',values:['cat-sup']}]}}});
await settle();
const dlg=[...document.querySelectorAll('dialog')].at(-1);
const hasUnsupported=dlg.textContent.includes('This rule type has no settings here');
const minInput=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Minimum pairings');
const daysInput=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Window length (days)');
const sameBox=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Same supervisor across rotation');
const chainBox=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Chain contiguous rotations');
const sev=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Classification');
const before={min:minInput.value,days:daysInput.value,same:Boolean(sameBox.checked),chain:Boolean(chainBox.checked),sev:sev.value,sevDisabled:!!sev.disabled};
minInput.value='3';daysInput.value='14';sameBox.checked=false;chainBox.checked=true;
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const mandatoryDef=checked.at(-1);
sev.value='advisory';sev.dispatchEvent(new Event('change',{bubbles:true}));await settle();
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const advisoryDef=checked.at(-1);
console.log(JSON.stringify({hasUnsupported,before,mandatoryDef,advisoryDef,failures}));process.exit(0);
""")
    assert got['failures'] == [], got
    assert not got['hasUnsupported']
    assert got['before'] == {'min': '2', 'days': '21', 'same': True, 'chain': False, 'sev': 'mandatory', 'sevDisabled': False}
    for defn, expected_sev in [(got['mandatoryDef'], 'mandatory'), (got['advisoryDef'], 'advisory')]:
        parsed = PolicyDefinition.model_validate(defn)
        assert parsed.severity == expected_sev
        assert parsed.rule.kind == 'supervision_continuity'
        assert parsed.rule.minimum_pairings == 3
        assert parsed.rule.period_days == 14
        assert parsed.rule.same_supervisor is False
        assert parsed.rule.chain_rotations is True
        assert parsed.rule.supervisor_conditions is not None
        assert parsed.rule.supervisor_conditions.conditions[0].values == ['cat-sup']


def test_policy_form_duty_alternation_controls_priority_groups_and_schema(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const checked=[];
globalThis.fetch=(path,opts)=>{
  path=String(path);
  if(path.includes('/api/policies/capabilities'))return Promise.resolve(json({rule_kinds:ALL_KINDS_JSON,always_mandatory_kinds:['minimum_cover','min_rest']}));
  if(path.includes('/api/policies/check')){checked.push(JSON.parse(opts.body).definition);return Promise.resolve(json({compatible:true,issues:[],people_now:4}));}
  return Promise.resolve(json({workspaces:[]}));
};
const f=await import(FORMS_URI);
const dp=await import(DATE_URI);
const c={...ctx,catalogues:{categories:[{id:'cat-1',name:'Tier A'},{id:'cat-2',name:'Tier B'}],people:[],services:[],locations:[],assignment_types:[],programmes:[],cohorts:[],rotation_types:[],capabilities:[],date_sets:[],policies:[],tags:[]}};
await f.policyForm(c,'',{kind:'duty_alternation',starts_on:'2026-10-01',rule:{
  kind:'duty_alternation',alternation_unit:'day',sequence_starts_on:'2026-10-05',
  tolerance_percent:15,tolerance_units:1,lead_only:true,
  priority_groups:[
    {match:'all',conditions:[{field:'category_ids',op:'any',values:['cat-1']}]},
    {match:'all',conditions:[{field:'category_ids',op:'any',values:['cat-2']}]},
  ],
}});
await settle();
const dlg=[...document.querySelectorAll('dialog')].at(-1);
const hasUnsupported=dlg.textContent.includes('This rule type has no settings here');
const sev=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Classification');
const unit=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Alternation unit');
const seqStart=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Sequence starts on');
const tolPct=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Fair rotation tolerance (%)');
const tolUnits=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Fair rotation tolerance (turns)');
const leadOnly=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Team lead opportunities only');
// Reorder priority groups: move Tier 2 up to Priority 1.
const upButtons=dlg.querySelectorAll('button').filter(b=>b.attrs['data-tier-up']!==undefined);
upButtons[1].click();await settle();
unit.value='session';dp.setDateValue(seqStart,'2026-10-12');tolPct.value='20';tolUnits.value='2';leadOnly.checked=false;
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const defn=checked.at(-1);
console.log(JSON.stringify({hasUnsupported,sev:sev.value,sevDisabled:!!sev.disabled,defn,failures}));process.exit(0);
""")
    assert got['failures'] == [], got
    assert not got['hasUnsupported']
    assert got['sev'] == 'advisory' and got['sevDisabled'] is True
    parsed = PolicyDefinition.model_validate(got['defn'])
    assert parsed.severity == 'advisory'
    assert parsed.rule.kind == 'duty_alternation'
    assert parsed.rule.alternation_unit == 'session'
    assert str(parsed.rule.sequence_starts_on) == '2026-10-12'
    assert parsed.rule.tolerance_percent == 20
    assert parsed.rule.tolerance_units == 2
    assert parsed.rule.lead_only is False
    assert [g.conditions[0].values for g in parsed.rule.priority_groups] == [['cat-2'], ['cat-1']]


def test_policy_form_minimum_cover_companion_count_and_trigger_conditions(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const checked=[];
globalThis.fetch=(path,opts)=>{
  path=String(path);
  if(path.includes('/api/policies/capabilities'))return Promise.resolve(json({rule_kinds:ALL_KINDS_JSON,always_mandatory_kinds:['minimum_cover','min_rest']}));
  if(path.includes('/api/policies/check')){checked.push(JSON.parse(opts.body).definition);return Promise.resolve(json({compatible:true,issues:[],people_now:3}));}
  return Promise.resolve(json({workspaces:[]}));
};
const f=await import(FORMS_URI);
const c={...ctx,catalogues:{categories:[{id:'cat-1',name:'Rank A'}],people:[{id:'p1',display_name:'Dr One'}],services:[],locations:[],assignment_types:[],programmes:[],cohorts:[],rotation_types:[],capabilities:[],date_sets:[],policies:[],tags:[]}};

// 1. Default form leaves companion_count optional (required=false) and omits it when blank.
await f.policyForm(c,'',{kind:'minimum_cover',starts_on:'2026-10-01'});
await settle();
const dlg1=[...document.querySelectorAll('dialog')].at(-1);
const comp1=dlg1.querySelectorAll('select').find(s=>s.attrs.name==='Count companions');
const compRequired=Boolean(comp1.attrs.required);
dlg1.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const defaultDef=checked.at(-1);

// 2. Per-supervisor pairing with trigger conditions forces assignment aggregation and validates cleanly.
await f.policyForm(c,'',{kind:'minimum_cover',starts_on:'2026-10-01',rule:{
  kind:'minimum_cover',minimum:1,aggregation:'service_group',companion_count:'supervisor',
  when_conditions:{match:'all',conditions:[{field:'roles',op:'any',values:['credentialer']}]},
}});
await settle();
const dlg2=[...document.querySelectorAll('dialog')].at(-1);
const agg2=dlg2.querySelectorAll('select').find(s=>s.attrs.name==='Count coverage across');
const comp2=dlg2.querySelectorAll('select').find(s=>s.attrs.name==='Count companions');
comp2.dispatchEvent(new Event('change',{bubbles:true}));await settle();
dlg2.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const supDef=checked.at(-1);
console.log(JSON.stringify({compRequired,defaultDef,supAgg:agg2.value,supDef,failures}));process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['compRequired'] is False
    assert 'companion_count' not in got['defaultDef']['rule']
    parsed_default = PolicyDefinition.model_validate(got['defaultDef'])
    assert parsed_default.rule.companion_count == 'session'

    assert got['supAgg'] == 'assignment'
    assert got['supDef']['rule']['companion_count'] == 'supervisor'
    parsed_sup = PolicyDefinition.model_validate(got['supDef'])
    assert parsed_sup.rule.companion_count == 'supervisor'
    assert parsed_sup.rule.aggregation == 'assignment'
    assert parsed_sup.rule.when_conditions is not None


def test_policy_form_allocation_preference_order_scope_severity_and_lead_priority(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const checked=[];
globalThis.fetch=(path,opts)=>{
  path=String(path);
  if(path.includes('/api/policies/capabilities'))return Promise.resolve(json({rule_kinds:ALL_KINDS_JSON,always_mandatory_kinds:['minimum_cover','min_rest']}));
  if(path.includes('/api/policies/check')){checked.push(JSON.parse(opts.body).definition);return Promise.resolve(json({compatible:true,issues:[],people_now:3}));}
  return Promise.resolve(json({workspaces:[]}));
};
const f=await import(FORMS_URI);
const c={...ctx,catalogues:{categories:[],people:[],services:[],locations:[],assignment_types:[],programmes:[],cohorts:[],rotation_types:[],capabilities:[],date_sets:[],policies:[],tags:[]}};

// 1. New allocation_preference defaults to advisory, keeps severity enabled, and leaves order_scope optional.
await f.policyForm(c,'',{kind:'allocation_preference',starts_on:'2026-10-01',rule:{kind:'allocation_preference',priority:2,session_priority:10,lead_priority:5}});
await settle();
const dlg=[...document.querySelectorAll('dialog')].at(-1);
const sev=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Classification');
const orderScope=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Mandatory order scope');
const leadPriority=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Team lead priority');
const initial={sev:sev.value,sevDisabled:!!sev.disabled,orderRequired:Boolean(orderScope.attrs.required),leadPriority:leadPriority.value};
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const advisoryDef=checked.at(-1);

// 2. Switch to department order_scope and mandatory severity.
orderScope.value='department';orderScope.dispatchEvent(new Event('change',{bubbles:true}));
sev.value='mandatory';sev.dispatchEvent(new Event('change',{bubbles:true}));
leadPriority.value='8';
await settle();
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const mandatoryDef=checked.at(-1);

// 3. allocation_overtime remains advisory and disabled.
const overtimeRadio=dlg.querySelectorAll('input').find(i=>i.value==='allocation_overtime');
overtimeRadio.checked=true;overtimeRadio.dispatchEvent(new Event('change',{bubbles:true}));await settle();
const overtimeSev={sev:sev.value,sevDisabled:!!sev.disabled};
console.log(JSON.stringify({initial,advisoryDef,mandatoryDef,overtimeSev,failures}));process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['initial'] == {'sev': 'advisory', 'sevDisabled': False, 'orderRequired': False, 'leadPriority': '5'}
    assert 'order_scope' not in got['advisoryDef']['rule']
    assert got['advisoryDef']['rule']['lead_priority'] == 5
    PolicyDefinition.model_validate(got['advisoryDef'])

    assert got['mandatoryDef']['severity'] == 'mandatory'
    assert got['mandatoryDef']['rule']['order_scope'] == 'department'
    assert got['mandatoryDef']['rule']['lead_priority'] == 8
    rule_parsed = AllocationPreference.model_validate(got['mandatoryDef']['rule'])
    assert rule_parsed.order_scope == 'department' and rule_parsed.lead_priority == 8
    PolicyDefinition.model_validate(got['mandatoryDef'], context={'resolved_catalogue_line': True})
    assert got['overtimeSev'] == {'sev': 'advisory', 'sevDisabled': True}


def test_policy_form_block_quota_proration_basis_and_weekdays_optional_plain_words(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const checked=[];
globalThis.fetch=(path,opts)=>{
  path=String(path);
  if(path.includes('/api/policies/capabilities'))return Promise.resolve(json({rule_kinds:ALL_KINDS_JSON,always_mandatory_kinds:['minimum_cover','min_rest']}));
  if(path.includes('/api/policies/check')){checked.push(JSON.parse(opts.body).definition);return Promise.resolve(json({compatible:true,issues:[],people_now:3}));}
  return Promise.resolve(json({workspaces:[]}));
};
const f=await import(FORMS_URI);
const dp=await import(DATE_URI);
const c={...ctx,catalogues:{categories:[],people:[],services:[],locations:[],assignment_types:[],programmes:[],cohorts:[],rotation_types:[],capabilities:[],date_sets:[{id:'10000000-0000-4000-8000-000000000001',name:'Shared dates'}],policies:[],tags:[]}};

// 1. Default quota proposal leaves partial-period basis & weekdays optional and omitted when blank.
await f.policyForm(c,'',{kind:'block_quota',starts_on:'2026-10-01',rule:{kind:'block_quota',metric:'duties',comparison:'maximum',amount:6,starts_on:'2026-10-01',ends_on:'2026-11-01',window_alignment:'calendar_week'}});
await settle();
const dlg1=[...document.querySelectorAll('dialog')].at(-1);
const basis1=dlg1.querySelectorAll('select').find(s=>s.attrs.name==='Days counted for partial periods');
const bounds1=dlg1.querySelectorAll('select').find(s=>s.attrs.name==='Adjust bounds for partial periods');
const mode1=dlg1.querySelectorAll('select').find(s=>s.attrs.name==='Workload mode');
const quotaText=dlg1.querySelector('.quota-period').textContent;
const optionalFlags={basisReq:Boolean(basis1.attrs.required),boundsReq:Boolean(bounds1.attrs.required),modeReq:Boolean(mode1.attrs.required)};
dlg1.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const blankDef=checked.at(-1);

// 2. Configured partial-period basis, weekdays, exact workload mode, and bounds validate cleanly.
await f.policyForm(c,'',{kind:'block_quota',starts_on:'2026-10-01',rule:{
  kind:'block_quota',metric:'duties',comparison:'range',amount:5,maximum_amount:5,overtime:'exclude',
  starts_on:'2026-10-01',ends_on:'2026-11-01',window_alignment:'calendar_week',
  workload_mode:'exact',proration_bounds:'both',proration_basis:'eligible_duty_days',proration_weekdays:[0,3],rounding:'nearest',
}});
await settle();
const dlg2=[...document.querySelectorAll('dialog')].at(-1);
const basis2=dlg2.querySelectorAll('select').find(s=>s.attrs.name==='Days counted for partial periods');
const prefilledBasis=basis2.value;
dlg2.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const fullDef=checked.at(-1);
const relief=dlg2.querySelectorAll('select').find(s=>s.attrs.name==='Regular workload exemption dates');
basis2.value='department_days';basis2.dispatchEvent(new Event('change',{bubbles:true}));
relief.value='10000000-0000-4000-8000-000000000001';relief.dispatchEvent(new Event('change',{bubbles:true}));
dlg2.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const relieved=checked.at(-1);
console.log(JSON.stringify({optionalFlags,quotaText,blankDef,prefilledBasis,fullDef,relieved,failures}));process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['optionalFlags'] == {'basisReq': False, 'boundsReq': False, 'modeReq': False}
    for banned in ('prorate', 'prorated', 'blocking'):
        assert banned not in got['quotaText'].lower(), got['quotaText']
    assert 'proration_basis' not in got['blankDef']['rule']
    assert 'proration_weekdays' not in got['blankDef']['rule']
    PolicyDefinition.model_validate(got['blankDef'])

    assert got['prefilledBasis'] == 'eligible_duty_days'
    assert got['fullDef']['rule']['proration_basis'] == 'eligible_duty_days'
    assert got['fullDef']['rule']['proration_weekdays'] == [0, 3]
    assert got['fullDef']['rule']['workload_mode'] == 'exact'
    assert got['fullDef']['rule']['proration_bounds'] == 'both'
    parsed = PolicyDefinition.model_validate(got['fullDef'])
    assert parsed.rule.proration_basis == 'eligible_duty_days'
    assert parsed.rule.proration_weekdays == [0, 3]
    assert 'relief_date_set_id' not in got['blankDef']['rule']
    assert 'relief_date_set_id' not in got['fullDef']['rule']
    assert PolicyDefinition.model_validate(got['relieved']).rule.relief_date_set_id == '10000000-0000-4000-8000-000000000001'


def test_goal_builder_exclude_fixed_alternation_tolerance_and_share_distribution(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const bg=await import(GOAL_URI);
const dp=await import(DATE_URI);
const makeStrength=()=>{const s=document.createElement('select');s.value='medium';return s;};
const noPerPerson=()=>({wrap:document.createElement('div'),read:()=>[]});
const partnerFields=[{key:'category_ids',label:'Rank',choices:[{value:'cat-1',label:'Senior'}]}];
const withinFields=[...partnerFields,{key:'service_ids',label:'Clinic',choices:[{value:'svc-virtual',label:'Virtual Clinic'},{value:'svc-phys',label:'Physical Clinic'}]}];

// 1. Default balance_goal omits all optional new fields for backward compatibility.
const gDefault=bg.goalBuilder({},{types:[],services:[],partners:partnerFields,within:withinFields},makeStrength(),noPerPerson);
const outDefault=gDefault.read();

// 2. Least-used lead with whole-day alternation, sequence start date, tolerance, and exclude_fixed_schedule.
const gLead=bg.goalBuilder({metric:'lead_turns',aim:'least_used_lead'},{types:[],services:[],partners:partnerFields,within:withinFields},makeStrength(),noPerPerson);
const altSel=gLead.root.querySelectorAll('select').find(s=>s.attrs.name==='Alternation unit');
const seqInput=gLead.root.querySelectorAll('input').find(i=>i.attrs.name==='Sequence starts on');
const tolPct=gLead.root.querySelectorAll('input').find(i=>i.attrs.name==='Leeway around the aim (%)');
const tolUnits=gLead.root.querySelectorAll('input').find(i=>i.attrs.name==='Minimum leeway (units)');
const exFixed=gLead.root.querySelectorAll('input').find(i=>i.attrs.name==='Exclude people on fixed schedules');
altSel.value='day';dp.setDateValue(seqInput,'2026-10-05');tolPct.value='0';tolUnits.value='1';exFixed.checked=true;
const outLead=gLead.read();

// 3. Share-based goal (distribution='share' with within + target_share + exclude_fixed_schedule).
const gShare=bg.goalBuilder({
  metric:'duties',aim:'equal_share',distribution:'share',
  within:{match:'all',conditions:[{field:'service_ids',op:'any',values:['svc-virtual']}]},
  target_share:0.35,exclude_fixed_schedule:true,tolerance_percent:5,tolerance_units:1,
},{types:[],services:[],partners:partnerFields,within:withinFields},makeStrength(),noPerPerson);
const outShare=gShare.read();
const targetShareInput=gShare.root.querySelectorAll('input').find(i=>i.attrs.name==='Target share (%)');
const shareInputValue=targetShareInput.value;
targetShareInput.value='40';
const outShareEdited=gShare.read();

console.log(JSON.stringify({outDefault,outLead,outShare,shareInputValue,outShareEdited,failures}));process.exit(0);
""")
    assert got['failures'] == [], got

    # 1. Backward compatibility: defaults omitted.
    for key in ('exclude_fixed_schedule', 'alternation_unit', 'sequence_starts_on', 'tolerance_percent', 'tolerance_units', 'distribution', 'within', 'target_share'):
        assert key not in got['outDefault'], (key, got['outDefault'])
    BalanceGoal.model_validate(got['outDefault'])

    # 2. Least-used lead alternation + start date + tolerance + exclude_fixed_schedule.
    assert got['outLead']['alternation_unit'] == 'day'
    assert got['outLead']['sequence_starts_on'] == '2026-10-05'
    assert got['outLead']['tolerance_percent'] == 0
    assert got['outLead']['tolerance_units'] == 1
    assert got['outLead']['exclude_fixed_schedule'] is True
    lead_parsed = BalanceGoal.model_validate(got['outLead'])
    assert lead_parsed.alternation_unit == 'day'
    assert str(lead_parsed.sequence_starts_on) == '2026-10-05'
    assert lead_parsed.tolerance_percent == 0
    assert lead_parsed.tolerance_units == 1
    assert lead_parsed.exclude_fixed_schedule is True
    PolicyDefinition.model_validate({'schema_version': 1, 'severity': 'advisory', 'exception_allowed': False, 'scope': {}, 'rule': got['outLead']})

    # 3. Share distribution (within + target_share).
    assert got['shareInputValue'] == '35'
    assert got['outShare']['distribution'] == 'share'
    assert got['outShare']['target_share'] == 0.35
    assert got['outShare']['within'] == {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['svc-virtual']}]}
    assert got['outShare']['exclude_fixed_schedule'] is True
    assert got['outShare']['tolerance_percent'] == 5
    assert got['outShare']['tolerance_units'] == 1
    share_parsed = BalanceGoal.model_validate(got['outShare'])
    assert share_parsed.distribution == 'share' and share_parsed.target_share == 0.35
    PolicyDefinition.model_validate({'schema_version': 1, 'severity': 'advisory', 'exception_allowed': False, 'scope': {}, 'rule': got['outShare']})

    assert got['outShareEdited']['target_share'] == 0.4
    BalanceGoal.model_validate(got['outShareEdited'])


def test_goal_builder_and_policy_form_preserve_share_bound_maximum(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
const checked=[];
globalThis.fetch=(path,opts)=>{
  path=String(path);
  if(path.includes('/api/policies/capabilities'))return Promise.resolve(json({rule_kinds:ALL_KINDS_JSON,always_mandatory_kinds:['minimum_cover','min_rest']}));
  if(path.includes('/api/policies/check')){checked.push(JSON.parse(opts.body).definition);return Promise.resolve(json({compatible:true,issues:[],people_now:2}));}
  return Promise.resolve(json({workspaces:[]}));
};
const bg=await import(GOAL_URI);
const f=await import(FORMS_URI);
const makeStrength=()=>{const s=document.createElement('select');s.value='medium';return s;};
const noPerPerson=()=>({wrap:document.createElement('div'),read:()=>[]});
const partnerFields=[{key:'category_ids',label:'Rank',choices:[{value:'cat-1',label:'Senior'}]}];
const withinFields=[...partnerFields,{key:'service_ids',label:'Clinic',choices:[{value:'svc-virtual',label:'Virtual Clinic'}]}];

// 1. goalBuilder round-trips share_bound='maximum' and omits it when switched back to 'target'.
const g=bg.goalBuilder({
  metric:'duties',aim:'equal_share',distribution:'share',share_bound:'maximum',
  within:{match:'all',conditions:[{field:'service_ids',op:'any',values:['svc-virtual']}]},
  target_share:0.4,
},{types:[],services:[],partners:partnerFields,within:withinFields},makeStrength(),noPerPerson);
const boundSel=g.root.querySelectorAll('select').find(s=>s.attrs.name==='Share bound');
const initialBound=boundSel.value;
const outMax=g.read();
boundSel.value='target';
boundSel.dispatchEvent(new Event('change',{bubbles:true}));
const outTarget=g.read();

// 2. policyForm keeps mandatory severity enabled for share_bound='maximum' and resets to advisory on 'target'.
const c={...ctx,catalogues:{categories:[],people:[],services:[{id:'svc-virtual',name:'Virtual Clinic'}],locations:[],assignment_types:[],programmes:[],cohorts:[],rotation_types:[],capabilities:[],date_sets:[],policies:[],tags:[]}};
await f.policyForm(c,'',{
  kind:'balance_goal',severity:'mandatory',starts_on:'2026-10-01',
  rule:{
    kind:'balance_goal',metric:'duties',aim:'equal_share',distribution:'share',share_bound:'maximum',
    within:{match:'all',conditions:[{field:'service_ids',op:'any',values:['svc-virtual']}]},
    target_share:0.5,period:'rota',
  },
});
await settle();
const dlg=[...document.querySelectorAll('dialog')].at(-1);
const sev=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Classification');
const formBound=dlg.querySelectorAll('select').find(s=>s.attrs.name==='Share bound');
const beforeForm={sev:sev.value,sevDisabled:!!sev.disabled,bound:formBound.value};
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const savedMandatory=checked.at(-1);
formBound.value='target';
formBound.dispatchEvent(new Event('change',{bubbles:true}));
await settle();
const afterTarget={sev:sev.value,sevDisabled:!!sev.disabled,bound:formBound.value};
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();
await settle();
const savedAdvisory=checked.at(-1);

console.log(JSON.stringify({initialBound,outMax,outTarget,beforeForm,savedMandatory,afterTarget,savedAdvisory,failures}));process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['initialBound'] == 'maximum'
    assert got['outMax']['share_bound'] == 'maximum'
    assert 'share_bound' not in got['outTarget']
    BalanceGoal.model_validate(got['outMax'])
    BalanceGoal.model_validate(got['outTarget'])

    assert got['beforeForm'] == {'sev': 'mandatory', 'sevDisabled': False, 'bound': 'maximum'}
    assert got['savedMandatory']['severity'] == 'mandatory'
    assert got['savedMandatory']['rule']['share_bound'] == 'maximum'
    PolicyDefinition.model_validate(got['savedMandatory'])

    assert got['afterTarget'] == {'sev': 'advisory', 'sevDisabled': True, 'bound': 'target'}
    assert got['savedAdvisory']['severity'] == 'advisory'
    assert 'share_bound' not in got['savedAdvisory']['rule']
    PolicyDefinition.model_validate(got['savedAdvisory'])
