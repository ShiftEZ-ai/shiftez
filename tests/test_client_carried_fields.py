"""What a record's form does not show is no part of the comparison when two people edit one record (issue 4626).

Found by a rule, not by a list: each kind's real form is opened with two records that differ in one setting. When no
control and no word of the form differs, the form has no control for that setting; it must then be named in CARRIED
(two_editors.ts), so that it never asks and its latest stored value is what is sent. The settings come from the server's
contract: a new one fails here until it has a second value below, and then until its form shows it or CARRIED names it."""
import json
import types
import typing

import pytest
from pydantic import BaseModel

from packages.contracts.schemas import CATALOGUE_SCHEMAS
from tests.test_client_read_recovery import run

# A record of every kind with a second value for each of its settings.
A, B = '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'
DATES = {'starts_on': '2026-02-01', 'ends_on': '2026-09-01', 'active': False}
BASE = {'id': 'r1', 'revision': 3, 'name': 'First', 'description': 'Words', 'starts_on': '2026-01-01', 'ends_on': '2026-07-01',
    'active': True}
NAMED = {'name': 'Second', 'description': 'Others', **DATES}
# The older audience with its lists: the form reads them as conditions while there is no `where`.
AUDIENCE = {'everyone': False, 'where': None, 'roles': ['staff'], **{k: [] for k in ('person_ids', 'category_ids', 'service_ids', 'programme_ids', 'capability_ids')}, 'tags': []}
OTHER_AUDIENCE = {'everyone': True, 'where': {'match': 'all', 'conditions': [{'field': 'roles', 'op': 'in', 'values': ['admin']}]}, 'roles': ['admin'],
                  **{k: [B] for k in ('person_ids', 'category_ids', 'service_ids', 'programme_ids', 'capability_ids')}, 'tags': ['b']}
KINDS = {
 'people': ({**{k: v for k, v in BASE.items() if k != 'name'}, 'display_name': 'First', 'title': 'T', 'directory_section': 'S',
     'directory_order': 5, 'staff_number': '1', 'short_code': 'AB', 'tags': ['Record 0'], 'colour': 'teal', 'is_test': False,
     'work_phone': '100', 'work_extension': '1', 'pager': '5', 'rota_name': 'F', 'rota_aliases': ['x'], 'active': False,
     'configured_active': False, 'inactive_from': '2026-05-01'},
   {'display_name': 'Second', 'title': 'U', 'directory_section': 'R', 'directory_order': 6, 'staff_number': '2', 'short_code': 'CD',
       'tags': ['Record 1'], 'colour': 'blue', 'is_test': True, 'work_phone': '200', 'work_extension': '2', 'pager': '6', 'rota_name': 'G',
       'rota_aliases': ['y'], 'inactive_from': '2026-06-01', 'active': True}),
 'programmes': (BASE, NAMED), 'rotation_types': (BASE, NAMED), 'capabilities': (BASE, NAMED), 'location_types': (BASE, NAMED),
 'categories': ({**BASE, 'colour': 'teal'}, {**NAMED, 'colour': 'blue'}),
 'services': ({**BASE, 'mode': 'physical', 'calendar_id': A, 'colour': 'teal', 'short_code': 'AB'}, {**NAMED, 'mode': 'virtual',
     'calendar_id': B, 'colour': 'blue', 'short_code': 'CD'}),
 'locations': ({**BASE, 'location_type_id': A, 'parent_id': A, 'capacity': 1, 'calendar_id': A,
     'short_code': 'AB'}, {'name': 'Second', **DATES, 'location_type_id': B, 'parent_id': B, 'capacity': 2, 'calendar_id': B,
     'short_code': 'CD'}),
 'resource_pools': ({**BASE, 'capacity': 1, 'location_id': A, 'calendar_id': A}, {**NAMED, 'capacity': 2, 'location_id': B,
     'calendar_id': B}),
 'programme_calendar_entries': ({**BASE, 'programme_id': A, 'kind': 'break'}, {'name': 'Second', 'description': 'Others',
     'starts_on': '2026-02-01', 'ends_on': '2026-09-01', 'programme_id': B, 'kind': 'notice'}),
 'mentorships': ({**BASE, 'person_id': A, 'mentor_id': A, 'programme_id': A, 'assignment_type_ids': [A], 'service_ids': [A],
     'strength': 'required'}, {'person_id': B, 'mentor_id': B, 'programme_id': B, 'assignment_type_ids': [B], 'service_ids': [B],
     'strength': 'preferred', 'starts_on': '2026-02-01', 'ends_on': '2026-09-01'}),
 'programme_memberships': ({**BASE, 'person_id': A, 'programme_id': A, 'external': True, 'home_programme': 'H',
     'training_years': [{'year': 1, 'starts_on': '2026-02-01', 'ends_on': '2026-05-01'}]},
     {'person_id': B, 'training_years.0.year': 2, 'training_years.0.starts_on': '2026-03-01', 'training_years.0.ends_on': '2026-06-01',
     'programme_id': B, 'external': False, 'home_programme': 'I', 'starts_on': '2026-02-01', 'ends_on': '2026-09-01'}),
 'rotations': ({**BASE, 'person_id': A, 'cohort_id': A, 'rotation_type_id': A, 'service_id': A, 'include_service_ids': [],
     'exclude_service_ids': [], 'mentor_id': A, 'department_available': True}, {'person_id': B, 'cohort_id': B,
     'rotation_type_id': B, 'service_id': B, 'include_service_ids': [B], 'exclude_service_ids': [B], 'mentor_id': B,
     'department_available': False, 'starts_on': '2026-02-01', 'ends_on': '2026-09-01'}),
 'rotation_templates': ({**BASE, 'programme_id': A, 'blocks': [{'rotation_type_id': A, 'service_id': A, 'include_service_ids': [],
     'exclude_service_ids': [], 'length': 4, 'unit': 'weeks', 'department_available': True}]}, {'name': 'Second',
     'description': 'Others', 'active': False, 'programme_id': B, 'blocks.0.rotation_type_id': B, 'blocks.0.service_id': B,
     'blocks.0.include_service_ids': [B], 'blocks.0.exclude_service_ids': [B], 'blocks.0.length': 5, 'blocks.0.unit': 'months',
     'blocks.0.department_available': False}),
 'cohorts': ({**BASE, 'programme_id': A}, {'name': 'Second', 'programme_id': B, 'starts_on': '2026-02-01', 'ends_on': '2026-09-01'}),
 'leave_types': ({**BASE, 'short_code': 'AB', 'sort_order': 1, 'colour': 'teal', 'counts_as_unavailable': True}, {'name': 'Second',
     'active': False, 'short_code': 'CD', 'sort_order': 2, 'colour': 'blue', 'counts_as_unavailable': False}),
 'contact_types': ({**BASE, 'kind': 'pager', 'icon': 'phone', 'sort_order': 1, 'required': False, 'one_tap': False,
     'edited_by': 'admins', 'person_may_change': False, 'visibility': {'mode': 'roles', 'roles': ['admin']}, 'format': {'pattern': 'a',
     'max_length': 5}, 'dial': {'line': '+1', 'join': 'wait'}},
   {'name': 'Second', **DATES, 'kind': 'extension', 'icon': 'mail', 'sort_order': 2, 'required': True, 'one_tap': True,
       'edited_by': 'person_and_admins', 'person_may_change': True, 'visibility.mode': 'staff', 'visibility.roles': ['staff'],
       'format.pattern': 'b', 'format.max_length': 6, 'dial.line': '+2', 'dial.join': 'pause'}),
 'date_sets': ({**BASE, 'entries': [{'id': 'e1', 'name': 'E', 'repeat': 'yearly_gregorian', 'first_day': '2026-02-22',
     'last_day': '2026-02-23', 'last_day_of_month': False, 'start_year': 2020, 'fixed_duration': False, 'overrides': [{'year': 2027,
     'first_day': '2027-02-22', 'last_day': '2027-02-23'}]}]},
   {'name': 'Second', 'active': False, 'entries.0.name': 'F', 'entries.0.repeat': 'once', 'entries.0.first_day': '2026-02-21',
       'entries.0.last_day': '2026-02-24', 'entries.0.last_day_of_month': True, 'entries.0.start_year': None,
       'entries.0.fixed_duration': True, 'entries.0.overrides.0.year': 2028, 'entries.0.overrides.0.first_day': '2027-02-21',
       'entries.0.overrides.0.last_day': '2027-02-24', 'entries.0.overrides.0.cancelled': True}),
 'department_content': ({**BASE, 'kind': 'announcement', 'url': 'https://a.example', 'audience': AUDIENCE,
     'importance': 'normal'}, {**NAMED, 'kind': 'link', 'url': 'https://b.example', **{'audience.' + k: v for k, v in OTHER_AUDIENCE.items()},
     'importance': 'important'}),
 'event_types': ({**BASE, 'colour': 'teal', 'default_start_time': '09:00', 'default_length_minutes': 60, 'default_audience': AUDIENCE,
     'attendance': 'expected', 'calendar': 'everyone', 'default_tag_ids': [A], 'blocks_duties': False, 'rsvp': False, 'notify_inbox': True,
     'also_email': False},
   {**NAMED, 'colour': 'blue', 'default_start_time': '10:00', 'default_length_minutes': 90, **{'default_audience.' + k: v for k, v in OTHER_AUDIENCE.items()}, 'attendance': 'optional', 'calendar': 'none', 'default_tag_ids': [B], 'blocks_duties': True,
       'rsvp': True, 'notify_inbox': False, 'also_email': True}),
 'operating_calendars': ({**BASE, 'definition': {'schema_version': 1, 'timezone': 'UTC', 'week': [{'weekday': 0,
     'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}], 'overrides': [{'on': '2026-03-01', 'label': 'O',
     'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}], 'date_set_rules': [{'date_set_id': A, 'entry_names': ['E'],
     'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}]}},
   {**NAMED, 'definition.schema_version': 2, 'definition.timezone': 'Asia/Tokyo', 'definition.week.0.weekday': 1,
       'definition.week.0.windows.0.start_time': '09:00', 'definition.week.0.windows.0.end_time': '13:00',
       'definition.overrides.0.on': '2026-03-02', 'definition.overrides.0.label': 'P',
       'definition.overrides.0.windows.0.start_time': '09:00', 'definition.overrides.0.windows.0.end_time': '13:00',
       'definition.date_set_rules.0.date_set_id': B, 'definition.date_set_rules.0.entry_names': ['F'],
       'definition.date_set_rules.0.windows.0.start_time': '09:00', 'definition.date_set_rules.0.windows.0.end_time': '13:00'}),
 'assignment_types': ({**BASE, 'short_code': 'AB', 'definition': {'schema_version': 1, 'purpose': 'staffed', 'extra_cover': True,
     'extra_cover_unfilled': 'open', 'colour': 'teal', 'maximum_duration_minutes': 720, 'default_timing': {'start_time': '08:00',
     'end_time': '16:00'}, 'allowed_category_ids': [A], 'allowed_location_type_ids': [A], 'allow_shared_services': True,
     'shared_duty_reason': 'Common',
     'requirements': [{'from_minute': 0, 'to_minute': 60, 'minimum': 1, 'target': 2, 'maximum': 3, 'capabilities': [{'capability_id': A,
         'minimum': 1}, {'capability_id': B, 'minimum': 1}], 'distinct_capability_seats': False}], 'resources': [{'resource_pool_id': A,
         'units': 1, 'from_minute': 0, 'to_minute': 60}],
     'supervision': {'trainee_category_ids': [A], 'capability_id': A, 'trainees_per_supervisor': 2, 'require_pairing': False,
         'programme_required': False},
     'lead': {'minimum': 1, 'maximum': 2, 'capability_ids': [], 'category_ids': [], 'conditions': {'match': 'all',
         'conditions': [{'field': 'category_ids', 'op': 'in', 'values': [A]}]}, 'most_turns': 2, 'most_turns_per': 'month'},
     'workload_credit_per_hour': 1, 'session_units': 1, 'session_unit_basis': 'fixed', 'training_credit_per_hour': 0,
         'fields': [{'key': 'k', 'label': 'L', 'kind': 'number', 'required': False, 'required_when': None, 'minimum': 1, 'maximum': 5,
         'options': [], 'help_text': 'H', 'visibility': 'staff', 'export': False}]}},
   {**NAMED, 'short_code': 'CD', **{'definition.' + k: v for k, v in {'schema_version': 2, 'purpose': 'group', 'extra_cover': False,
       'extra_cover_unfilled': 'gap', 'colour': 'blue', 'maximum_duration_minutes': 600, 'default_timing.start_time': '09:00',
       'default_timing.end_time': '15:00', 'allowed_category_ids': [B], 'allowed_location_type_ids': [B],
       'allow_shared_services': False, 'shared_duty_reason': 'Other',
     'requirements.0.from_minute': 30, 'requirements.0.to_minute': 90, 'requirements.0.minimum': 2, 'requirements.0.target': 3,
         'requirements.0.maximum': 4, 'requirements.0.capabilities.0.capability_id': B, 'requirements.0.capabilities.0.minimum': 2,
         'requirements.0.distinct_capability_seats': True,
     'resources.0.resource_pool_id': B, 'resources.0.units': 2, 'resources.0.from_minute': 30, 'resources.0.to_minute': 90,
     'supervision.trainee_category_ids': [B], 'supervision.capability_id': B, 'supervision.trainees_per_supervisor': 3,
         'supervision.require_pairing': True, 'supervision.programme_required': True,
     'lead.minimum': 2, 'lead.maximum': 3, 'lead.capability_ids': [B], 'lead.category_ids': [B], 'lead.conditions.conditions.0.values': [B], 'lead.most_turns': 3,
         'lead.most_turns_per': 'week', 'workload_credit_per_hour': 2, 'session_units': 2, 'session_unit_basis': 'proportional',
         'training_credit_per_hour': 1,
     'fields.0.key': 'm', 'fields.0.label': 'M', 'fields.0.kind': 'text', 'fields.0.required': True, 'fields.0.minimum': 2,
         'fields.0.maximum': 6, 'fields.0.help_text': 'I', 'fields.0.visibility': 'planners', 'fields.0.export': True,
         'fields.0.options': ['a'], 'fields.0.required_when': {'field': 'k', 'equals': 1}}.items()}}),
 'recurring_series': ({**BASE, 'assignment_type_id': A, 'location_id': A, 'definition': {'schema_version': 1, 'attributes': {'k': 1},
     'timezone': 'UTC', 'anchor': '2026-01-04', 'interval_weeks': 1, 'month_occurrence': None, 'days': [{'weekday': 0,
     'start_time': '08:00', 'end_time': '12:00'}], 'excluded_dates': ['2026-03-01'], 'service_ids': [A], 'default_person_ids': [A],
     'excluded_date_set_ids': [A], 'suspend_default_date_set_ids': [A],
     'usual_assignees_fixed': True, 'close_when_all_usual_unavailable': False, 'time_overrides': {'2026-03-02': {'start': '08:00',
     'end': None}}}},
   {**NAMED, 'assignment_type_id': B, 'location_id': B, **{'definition.' + k: v for k, v in {'schema_version': 2, 'attributes.k': 2,
       'timezone': 'Asia/Tokyo', 'anchor': '2026-01-11', 'interval_weeks': 2, 'month_occurrence': 1, 'days.0.weekday': 1,
       'days.0.start_time': '09:00', 'days.0.end_time': '13:00', 'excluded_dates': ['2026-03-08'], 'service_ids': [B],
       'excluded_date_set_ids': [B], 'suspend_default_date_set_ids': [B],
       'default_person_ids': [B], 'usual_assignees_fixed': False, 'close_when_all_usual_unavailable': True,
       'time_overrides.2026-03-02.start': '09:00'}.items()}}),
 'tags': ({**BASE, 'colour': 'teal', 'labels': ['people']}, {'name': 'Second', 'description': 'Others', 'active': False,
     'colour': 'blue', 'labels': ['services']}),
}

# Said by the form without a control of their own, so they stay in the comparison.
SAID = {
    # "Times are local to …" above the times, which mean something only with it.
    ('recurring_series', 'definition.timezone'),
}
# What a form leaves out and the server then keeps as stored (or refuses, or fills in): no form sends them, so nothing of
# them can be lost. A new setting of the contract is named here, or gets a second value above.
KEPT = {
    'people': ['given_name', 'family_name', 'work_email'],
    'rotation_types': ['short_name', 'leave_policy'],
    'categories': ['sort_order', 'short_code'],
    'leave_types': ['short_name'],
    'contact_types': ['action_off'],
    'department_content': ['also_email', 'email_sender', 'email_sender_identity_id'],
    'assignment_types': ['definition.programme_required', 'definition.required_programme_ids',
                         'definition.mandatory_compensation.date_set_id', 'definition.mandatory_compensation.participation',
                         'definition.mandatory_compensation.overtime_rate_bps'],
    'recurring_series': ['definition.capacity_slot_absence_closure'],
    'tags': ['short_name'],
}
# Asked on each save, never stored.
ASKED = {('department_content', 'notify')}
# Events saves by itself; rotation_type_service_grants has no form in forms.ts.
OWN_FORM = {'events', 'rotation_type_service_grants'}
# A tree of conditions and a free map have no fixed settings.
OPEN_ENDED = ('conditions', 'where')


def settings(annotation, path=''):
    """Every setting below a contract type: lists as their first item, as in the records above."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        for name, field in annotation.model_fields.items():
            yield from [path + name] if name in OPEN_ENDED else settings(field.annotation, path + name + '.')
        return
    origin, inner = typing.get_origin(annotation), [a for a in typing.get_args(annotation) if a is not type(None)]
    models = [a for a in inner if list(settings(a, '.')) != ['']] if origin in (list, typing.Union, types.UnionType, typing.Annotated) else []
    if not models:
        yield path[:-1]
        return
    for model in models:
        yield from settings(model, path + ('0.' if origin is list else ''))


OPEN = r"""
const [kind,row,others]=__CASE__,m=await mod('two_editors.js'),{catalogueForm}=await mod('forms.js'),{tagEditor}=await mod('tags.js');
const two=['11111111-1111-4111-8111-111111111111','22222222-2222-4222-8222-222222222222'].map((id,i)=>({id,name:'Record '+i,display_name:'Record '+i,active:true,
  starts_on:'2020-01-01',definition:{purpose:'staffed',fields:[{key:'k',label:'K',kind:'number'}]},entries:[{id:'e1',name:'E'},{id:'e2',name:'F'}],person_id:id,programme_id:id,labels:['people']}));
Object.assign(ctx,{permits:()=>true,catalogues:new Proxy({},{get:(_,k)=>k==='tag_members'?[]:two,has:()=>true})});
let saved=null;
globalThis.fetch=async(url,o)=>{if(url.includes('/resolved'))return json([]);const b=o?.body&&JSON.parse(o.body),v=b?.payload?.value??b?.commands?.[0]?.payload?.value??b?.value;if(v)saved=v;return json({conflicts:[],protections:[],impacts:[],workspaces:[],senders:[]});};
// What the controls hold: a picker's choices are named by its buttons. Words beside the controls don't count.
const open=r=>{
  for(const f of document.querySelectorAll('form'))(f.closest('dialog')||f).remove();
  if(kind==='tags')tagEditor(ctx,r);else catalogueForm(ctx,kind,r);
  const form=document.querySelectorAll('form').at(-1),of=t=>form.querySelectorAll(t);
  return {form,shows:JSON.stringify([of('button').map(b=>[b.textContent,b.getAttribute('aria-label')]),[...of('input'),...of('textarea')].map(c=>[c.value,!!c.checked]),of('select').map(s=>s.value)])};
};
const sent=async r=>{const {form}=open(r);saved=null;if(kind==='tags')form.querySelector('textarea').value='Typed';form.dispatchEvent(new Event('submit',{cancelable:true}));await until(()=>saved);return saved;};
const has=(v,[k,...rest])=>!!v&&k in v&&(!rest.length||has(v[k],rest)),get=(v,p)=>p.reduce((x,k)=>x?.[k],v);
const put=(paths)=>{const r=structuredClone(row);for(const path of paths){const p=path.split('.');get(r,p.slice(0,-1))[p.at(-1)]=others[path];if(path==='active')r.configured_active=others[path];}return r;};
const carried=path=>(m.CARRIED[kind]||[]).some(c=>(path.replace(/\.\d+/g,'')+'.').startsWith(c+'.'));

const first=await sent(row),was=open(row).shows;
// Every setting of the contract has a second value here, or is named as one that the form leaves to the server.
const top=p=>p.split('.').slice(0,p.startsWith('definition.')?2:1);
const missing=__SETTINGS__.filter(p=>!p.endsWith('.id')&&!Object.keys(others).some(o=>(o+'.').startsWith(p+'.')||(p+'.').startsWith(o+'.')));
assert.deepEqual(missing,__KEPT__,'Give each of these a second value in KINDS, or name it in KEPT when its form leaves it to the server');
assert.deepEqual(missing.filter(p=>has(first,top(p))),[],'The form sends these: they need a second value in KINDS');
const part=Object.keys(others).filter((_,i)=>i%__PARTS__===__PART__);
const hidden=part.filter(p=>has(first,top(p))&&open(put([p])).shows===was);
const said=__SAID__;
assert.deepEqual(hidden.filter(p=>!m.CONSTANT.includes(p)),part.filter(p=>carried(p)||said.includes(p)),
  'The form has no control for the first ones: name each in CARRIED (two_editors.ts), unless a control has come since');

// Nobody is asked about them, and the latest stored value is sent.
const secret=Object.keys(others).filter(carried),later={...put(secret),revision:row.revision+1};
for(const p of m.CONSTANT)if(p in others)Object.assign(later,{definition:{...later.definition,[p.slice(11)]:others[p]}});
assert.deepEqual(m.differences(kind,row,later,first,first),[]);
const typed={...first,...('name' in first?{name:'Typed'}:{})};
const now=m.merged(kind,row,later,first,typed,m.differences(kind,row,later,first,typed),()=>'mine');
for(const p of secret)assert.deepEqual(get(now,p.split('.')),others[p],p);
for(const p of m.CONSTANT)assert.deepEqual(get(now,p.split('.')),get(first,p.split('.')),p);
"""


def test_every_kind_is_opened():
    assert set(KINDS) | OWN_FORM == set(CATALOGUE_SCHEMAS)


# A kind with many settings in parts, so that a busy machine opens them all in time.
@pytest.mark.parametrize('kind, part, parts', [
    pytest.param(kind, part, parts, id=f'{kind}-{part + 1}' if parts > 1 else kind)
    for kind, (_, others) in KINDS.items() for parts in [1 + len(others) // 20] for part in range(parts)])
def test_a_setting_without_a_control_is_carried_along(client_modules, kind, part, parts):
    run(client_modules, OPEN.replace('__CASE__', json.dumps([kind, *KINDS[kind]]))
        .replace('__SETTINGS__', json.dumps([p for p in settings(CATALOGUE_SCHEMAS[kind]) if (kind, p) not in ASKED]))
        .replace('__KEPT__', json.dumps(KEPT.get(kind, []))).replace('__PARTS__', str(parts)).replace('__PART__', str(part))
        .replace('__SAID__', json.dumps([p for k, p in SAID if k == kind])))


@pytest.mark.parametrize('scenario', ['choice', 'description', 'explicit'])
def test_tag_retry_and_preview_use_the_chosen_labels(client_modules, scenario):
    run(client_modules, """
const {tagEditor}=await mod('tags.js'), person={kind:'people',id:'p1'}, clinic={kind:'services',id:'s1'};
const tag={id:'t1',revision:1,name:'Day',labels:['people','services'],active:true};
const scenario=__SCENARIO__;
const latest={...tag,revision:2,labels:scenario==='choice'?[...tag.labels,'locations']:['services']};
ctx.catalogues={people:[{id:'p1',name:'Pat'}],services:[{id:'s1',name:'Clinic'}],
  tag_members:[person,clinic].map(r=>({tag_id:tag.id,kind:r.kind,member_id:r.id}))};
const commands=[],previews=[];
globalThis.fetch=async(url,o)=>{
  if(url.includes('/api/catalogues'))return json({tags:[latest]});
  if(url.includes('/preview')){previews.push(JSON.parse(o.body));return json({rules:[],saved_views:[]});}
  if(url.includes('/api/commands')){
    commands.push(JSON.parse(o.body).payload);
    if(commands.length===1)return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'x'}}),
      {status:409,headers:{'Content-Type':'application/json'}});
  }
  return json({});
};
tagEditor(ctx,tag);
const form=document.querySelectorAll('form').at(-1),submit=()=>form.dispatchEvent(new Event('submit',{cancelable:true}));
const remove=name=>form.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Remove '+name).click();
form.querySelector('textarea').value='Updated';
if(scenario!=='description')remove('Clinic');
if(scenario==='explicit')remove('Pat');
if(scenario==='choice'){
  form.querySelector('.pick-button').click();
  document.querySelectorAll('[role=option]').find(o=>o.textContent.includes('People')).click();
}
await tick(250);submit();
await until(()=>commands.length===1&&!form.querySelector('.two-editors').hidden);
if(scenario==='choice'){
  const radios=()=>form.querySelector('.two-editors').querySelectorAll('input');
  await until(()=>radios().length===2);
  assert.deepEqual(commands[0].members.remove,[clinic,person]);
  const theirs=radios().at(-1);theirs.checked=true;theirs.dispatchEvent(new Event('change',{bubbles:true}));
}
previews.length=0;
await tick(250);submit();await until(()=>commands.length===2);
assert.deepEqual(commands[1].value.labels,latest.labels);
assert.equal(commands[1].value.description,'Updated');
if(scenario==='description'){
  assert.deepEqual(previews,[]);
  assert.equal(commands[1].members,undefined);
}else{
  assert.deepEqual(commands[1].members,{add:[],remove:[clinic]});
  assert.deepEqual(previews,[{...commands[1].members,value:commands[1].value}]);
}
""".replace('__SCENARIO__', json.dumps(scenario)))
