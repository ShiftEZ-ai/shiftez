"""A rule line's one sentence (rule_catalogue.ts lineStatement), run in the real client for every catalogue entry: it is
built from the line's own numbers, who, where, when and settings; a stored setting the sentence does not say is listed
beside it, never dropped; exceptions sit under the line the server says they change; always-mandatory safety kinds are
locked."""
import json

import pytest

from apps.api.services.rule_catalogue import _safety_reason
from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import _MODELS, RULE_CATALOGUE_V2, kind_defaults

from .test_client_rule_line_note import _run_node

NAMES = {
    'categories': {'c-con': 'Consultant', 'c-res': 'Resident', 'c-nur': 'Nurse', 'c-spe': 'Specialist', 'c-int': 'Intern'},
    'services': {'s-ent': 'ENT', 's-ped': 'Paediatrics'},
    'locations': {'l-main': 'Main Building', 'l-east': 'East Wing'},
    'assignment_types': {'t-am': 'Morning', 't-day': 'Day on-call', 't-night': 'Night on-call'},
    'people': {'p-ana': 'Ana Sá', 'p-bo': 'Bo Ek', 'p-kit': 'Kit Vale', 'p-odd': 'Kit (test) or Kay'},
}


def any_of(field, *values, op='any'):
    return {'field': field, 'op': op, 'values': list(values)}


def tree(*conditions, match='all'):
    return {'match': match, 'conditions': list(conditions)}


RANK = tree(any_of('category_ids', 'c-res'))
NIGHT = tree(any_of('assignment_type_ids', 't-night'))


def n(value=None, level='mandatory'):
    return {'value': value, 'level': level}


# entry → [(line, sentence, facts)]: the owner's own words, "Everyone: at least 11 hours' rest between duties".
CASES = {
    'team_leads': [({'numbers': {'min': n(1), 'max': n(2)}, 'who': tree(any_of('category_ids', 'c-con')),
                     'settings': {'team_lead_requirement': {'continuity': 'continuous'}}},
                    'Every session: between 1 and 2 team leads from Consultant',
                    [['Continuity', 'A lead at every moment (may hand over)']])],
    'handover_overlap': [({'numbers': {'min': n(15)}, 'where': tree(any_of('location_ids', 'l-main')), 'settings': {'handover_overlap': {
        'service_id': 's-ent', 'from_type_id': 't-day', 'from_start': '08:00', 'to_type_id': 't-night', 'to_start': '20:00'}}},
        'Main Building: at least 15 minutes together for handover at ENT from Day on-call 08:00 to Night on-call 20:00', [])],
    'people_per_session': [
        ({'numbers': {'min': n(1), 'max': n(4)}}, 'Every session: between 1 and 4 people per session', []),
        ({'numbers': {'min': n(2), 'max': n(2)}}, 'Every session: exactly 2 people per session', []),
        ({'numbers': {'min': n(2)}, 'where': tree(any_of('usual_assignee_ids', 'p-ana', 'p-bo'))},
         'Every session with usual assignee Ana Sá, Bo Ek: at least 2 people per session', []),
        ({'numbers': {'min': n(2)}, 'where': tree(any_of('service_ids', 's-ent'), any_of('usual_assignee_ids', 'p-ana'))},
         'ENT · usual assignee Ana Sá: at least 2 people per session', []),
        ({'numbers': {'target': n(3, 'high')}, 'who': RANK, 'where': NIGHT}, 'Night on-call: aim for 3 people per session from Resident', []),
        ({'numbers': {'apply': n(level='medium')}, 'settings': {'staffing_combinations': {
            'groups': [RANK, tree(any_of('category_ids', 'c-nur'))], 'combinations': [[1, 2], [0, 3]]}}},
         'Every session: staffed, best first: 1 from Resident + 2 from Nurse, then 3 from Nurse', [])],
    'supervision': [
        ({'numbers': {'max': n(2)}, 'who': tree(any_of('category_ids', 'c-con'))}, 'Consultant: at most 2 trainees per supervisor', []),
        ({'numbers': {'apply': n()}, 'settings': {'supervision_limit': {'trainee_category_ids': ['c-res']}}},
         'Everyone: supervisors supervise only Resident', [])],
    'spread_evenly': [({'numbers': {'max': n(1, 'medium')}, 'who': RANK},
                       'Resident: spread evenly across supervisors in each session, at most 1 apart', [])],
    'supervision_continuity': [({'numbers': {'min': n(2, 'medium')}, 'who': RANK, 'settings': {'supervision_continuity': {'chain_rotations': False}}},
                                'Resident: at least 2 pairings with the same eligible supervisor every 28 days', [['Chain contiguous rotations', 'No']])],
    'absence_closure': [
        ({'numbers': {'apply': n()}, 'where': tree(any_of('service_ids', 's-ent')), 'settings': {'absence_closure': {'auto_close': True}}},
         'ENT: sessions may close when every usual assignee is away', [['Automatically close eligible draft sessions', 'Yes']]),
        ({'numbers': {'apply': n()}, 'settings': {'absence_closure': {'allow_closure': False}}},
         'Every session: sessions stay open when every usual assignee is away', [])],
    'workload_limit': [
        ({'numbers': {'max': n(5)}, 'measure': 'duties', 'period': {'kind': 'calendar_week'}}, 'Everyone: at most 5 duties per calendar week', []),
        ({'numbers': {'max': n(48)}, 'who': RANK, 'measure': 'scheduled_hours', 'period': {'kind': 'rolling', 'days': 7}},
         'Resident: at most 48 scheduled hours in any 7 days', []),
        ({'numbers': {'max': n(0)}, 'where': NIGHT, 'measure': 'duties', 'period': {'kind': 'calendar_week'}},
         'Everyone: no duties per calendar week at Night on-call', []),
        ({'numbers': {'apply': n()}, 'who': RANK, 'weekdays': [2], 'start_time': '09:00', 'end_time': '13:00'}, 'Resident: no duties, Wed 09:00–13:00', []),
        ({'numbers': {'max': n(None)}, 'who': tree(any_of('person_ids', 'p-ana')), 'measure': 'duties', 'period': {'kind': 'calendar_week'}},
         'Ana Sá: no maximum', []),
        ({'numbers': {'max': n(3)}, 'who': tree(any_of('category_ids', 'c-res', op='none')), 'where': tree(any_of('service_ids', 's-ent', op='none')),
          'measure': 'duties', 'period': {'kind': 'calendar_month', 'starts_on': '2027-01-01'}},
         'Everyone except Resident: at most 3 duties per calendar month everywhere except ENT', [['Counting starts', '1 Jan 2027']]),
        ({'numbers': {'max': n(6)}, 'where': {**tree(any_of('service_ids', 's-ent', 's-ped')), 'count': 'each'}, 'measure': 'duties',
          'period': {'kind': 'calendar_week'}},
         'Everyone: at most 6 duties per calendar week at ENT, Paediatrics — 6 at each of ENT and Paediatrics', [])],
    'days_in_a_row': [
        ({'numbers': {'max': n(6)}}, 'Everyone: at most 6 days in a row', []),
        # A comparison reads as a condition, never as somebody's name.
        ({'numbers': {'max': n(6)}, 'who': tree({'field': 'tags', 'op': 'empty', 'values': []}), 'start_time': '08:00', 'end_time': '12:00'},
         'Everyone where Tag is empty: at most 6 days in a row, every day 08:00–12:00', []),
        ({'numbers': {'max': n(6)}, 'where': tree({'field': 'date', 'op': 'on_or_after', 'values': [], 'value': '2027-01-18'})},
         'Everyone: at most 6 days in a row when Duty date is on or after Mon 18 Jan 2027', [])],
    'days_off_together': [({'numbers': {'min': n(2, 'medium')}}, 'Everyone: at least 2 days off together', [])],
    'weekends_in_a_row': [({'numbers': {'max': n(1)}, 'settings': {'max_consecutive_weekends': {'weekend_start': 5, 'weekend_days': 2}}},
                           'Everyone: at most 1 weekend in a row', [['Weekend starts on', 'Saturday']])],
    'weekend_shape': [
        # The contract's default shape, not a guess: no shape stored is whole weekends.
        ({'numbers': {'apply': n(level='medium')}}, 'Everyone: prefer whole weekends on or off', []),
        ({'numbers': {'apply': n(level='medium')}, 'settings': {'weekend_shape': {'shape': 'identical_types'}}},
         'Everyone: prefer the same duty on each weekend day', [])],
    'shift_order': [({'numbers': {'apply': n(level='low')}, 'settings': {'shift_succession': {'type_order': ['t-am', 't-day', 't-night']}}},
                     'Everyone: the next day’s duty is not earlier in this order: Morning → Day on-call → Night on-call', [])],
    'duty_spacing': [
        ({'numbers': {'min': n(11)}}, 'Everyone: at least 11 hours’ rest between duties', []),
        ({'numbers': {'min': n(1)}}, 'Everyone: at least 1 hour’s rest between duties', []),
        ({'numbers': {'apply': n()}, 'settings': {'forbidden_transition': {'from_type_ids': ['t-night'], 'to_type_ids': ['t-am', 't-day']}}},
         'Everyone: no Morning or Day on-call the day after Night on-call', []),
        ({'numbers': {'apply': n(level='high')}, 'settings': {'shift_succession': {'from_type_ids': ['t-day'], 'to_type_ids': ['t-night'], 'within_days': 2}}},
         'Everyone: avoid Night on-call within 2 days after Day on-call', [])],
    'consecutive_duty_days': [
        ({'numbers': {'max': n(3)}, 'settings': {'max_consecutive_duty_days': {'assignment_type_ids': ['t-day', 't-night']}}},
         'Everyone: at most 3 days in a row on Day on-call or Night on-call', []),
        ({'numbers': {'max': n(3)}, 'settings': {'max_consecutive_duty_days': {'assignment_type_ids': ['t-night']}}},
                               'Everyone: at most 3 days in a row on Night on-call', [])],
    'rest_after_duty_run': [({'numbers': {'min': n(46)}, 'settings': {'rest_after_duty_run': {'assignment_type_ids': ['t-night'], 'run_days': 3}}},
                             'Everyone: at least 46 hours off after 3 or more days in a row of Night on-call', [])],
    'rest_after_series': [({'numbers': {'apply': n(level='medium')}, 'settings': {'shift_succession': {'from_type_ids': ['t-night'], 'series_length': 3, 'rest_days': 2}}},
                           'Everyone: prefer 2 days off after 3 or more days in a row of Night on-call', [])],
    'travel_between_places': [({'numbers': {'min': n(30)}, 'settings': {'travel_buffer': {'from_location_id': 'l-main', 'to_location_id': 'l-east'}}},
                               'Everyone: at least 30 minutes to travel from Main Building to East Wing', [])],
    'together_apart': [
        ({'numbers': {'apply': n(level='medium')}, 'settings': {'together_apart': {'mode': 'apart', 'level': 'session', 'person_ids': ['p-ana', 'p-bo']}}},
         'Ana Sá and Bo Ek: kept apart, not on duty in the same session', []),
        ({'numbers': {'apply': n(level='medium')}, 'settings': {'together_apart': {'mode': 'together', 'person_ids': ['p-ana', 'p-bo']}}},
         'Ana Sá and Bo Ek: on duty together on the same day', [])],
    'duty_alternation': [({'numbers': {'apply': n(level='medium')}, 'who': tree(any_of('person_ids', 'p-ana', 'p-bo')), 'where': NIGHT},
                          'Ana Sá, Bo Ek: take turns by whole day at Night on-call', [])],
    'companion_cover': [
        ({'numbers': {'min': n(2)}, 'where': NIGHT, 'settings': {'minimum_cover': {'when_person_ids': ['p-kit']}}},
                         'Night on-call: at least 2 people when Kit Vale is on duty', []),
        ({'numbers': {'min': n(1)}, 'who': RANK, 'where': tree(any_of('service_ids', 's-ent', op='none')),
          'settings': {'minimum_cover': {'when_person_ids': ['p-ana', 'p-bo', 'p-kit']}}},
         'Every session except ENT: at least 1 person when Ana Sá, Bo Ek or Kit Vale is on duty from Resident', [])],
    'allocation_order': [({'numbers': {'session_priority': n(3, 'medium')}, 'where': NIGHT}, 'Night on-call: filled with priority 3 (higher comes first)', [])],
    'preferences': [({'numbers': {'priority': n(4, 'high')}, 'who': tree(any_of('person_ids', 'p-ana')), 'where': NIGHT},
                     'Ana Sá: chosen with priority 4 (higher comes first) at Night on-call', [])],
    'fair_share': [({'numbers': {'apply': n(level='medium')}, 'settings': {'balance_goal': {'metric': 'workload', 'aim': 'workload_spread', 'period': 'rota',
                                                                                         'share_by': 'equal', 'tolerance_percent': 0}}},
                    'Everyone: share workload over this rota, aiming for an even workload spread',
                    [['Share by', 'Equally'], ['Leeway around the aim (%)', '0']])],
}

SCRIPT = r"""
const ctx={catalogues:Object.fromEntries(Object.entries(payload.names).map(([k,v])=>[k,Object.entries(v).map(([id,name])=>({id,name,display_name:name}))])),
  me:{identity_id:'i',roles:['coordinator'],department:{id:'d'},organisation:{id:'o',week_start:0,timezone:'UTC'}},permits:()=>true};
const names=ruleCatalogue.namer(ctx);
const entry=id=>({...contracts.RULE_CATALOGUE_V2.find(e=>e.id===id),...(payload.numbers?.[id]?{numbers:payload.numbers[id]}:{})});
const full=l=>({id:l.id||'l1',who:null,where:null,weekdays:[0,1,2,3,4,5,6],start_time:'00:00',end_time:'24:00',settings:{},starts_on:null,ends_on:null,note:'',...l});
const say=(id,l,rule={})=>{const line=full(l),st=ruleCatalogue.lineStatement(ctx,entry(id),line,names,rule);return {text:ruleCatalogue.statementText(st,line,names),facts:st.facts,
  drawn:clientDom.el('p',{},...ruleCatalogue.statementNodes(st,line,names)).textContent,levels:st.levels};};
"""


def say(client_modules, cases):
    return _run_node(client_modules, SCRIPT + "console.log(JSON.stringify(payload.cases.map(([id,l,rule])=>say(id,l,rule||{}))));",
                     {'names': NAMES, 'cases': cases})


def test_every_catalogue_entry_reads_as_a_sentence_of_its_real_numbers(client_modules):
    """The expected words are written out for every entry; an entry added to the catalogue fails here until it has some."""
    assert set(CASES) == {e['id'] for e in RULE_CATALOGUE_V2}
    flat = [(entry, line, text, facts) for entry, cases in CASES.items() for line, text, facts in cases]
    got = say(client_modules, [[entry, line] for entry, line, _, _ in flat])
    assert [(entry, r['text'], r['facts']) for (entry, *_), r in zip(flat, got)] == [(entry, text, facts) for entry, _, text, facts in flat]
    # What is drawn is what search, print and assistive technology read.
    assert [r['drawn'] for r in got] == [r['text'] for r in got]


def sample(kind, field):
    """A stored value for a setting that is not its contract default (None: a shape this sweep does not build)."""
    info = _MODELS[kind].model_json_schema()['properties'][field]
    options = [info, *info.get('anyOf', [])]
    default = kind_defaults()[kind].get(field)
    for o in options:
        if 'enum' in o:
            return next(v for v in o['enum'] if v != default)
        if 'const' in o and o['const'] != default:
            return o['const']
        if o.get('type') == 'boolean':
            return not default
        if o.get('type') in ('integer', 'number'):
            return 3 if default != 3 else 4
        if o.get('type') == 'string':
            return '2027-02-01' if o.get('format') == 'date' else 't-night' if 'type' in field else 's-ent' if 'service' in field else 'l-main' if 'location' in field else '06:00'
        if str(o.get('$ref', '')).endswith('/Conditions'):
            return RANK
        if o.get('type') == 'array':
            item = o.get('items', {})
            if str(item.get('$ref', '')).endswith('/Conditions'):
                return [RANK]
            if 'enum' in item:
                return item['enum'][:1]
            if item.get('type') == 'integer':
                return [1, 2]
            return ['p-ana' if 'person' in field or 'supervisor' in field else 'c-res' if 'category' in field else 's-ped' if 'service' in field else 't-am']
        if o.get('type') == 'object':
            return {'p-ana': 2}
        if o.get('$ref'):
            return {'mode': 'percent', 'value': 50}
    return None


def test_no_stored_setting_is_ever_left_unsaid(client_modules):
    """Exact or explicit: whatever a line stores for a kind it uses changes its sentence or is listed as its own fact."""
    carried = {'kind', 'amount', 'maximum_amount', 'target_amount', 'minimum', 'maximum', 'hours', 'minutes', 'maximum_gap', 'minimum_pairings',
               'priority', 'session_priority', 'lead_priority'}  # a line's numbers
    counted = {'metric', 'window', 'window_days', 'window_alignment', 'window_anchor_on', 'prorate_partial_windows', 'repeat', 'starts_on', 'ends_on'}
    cases, labels, unbuilt = [], [], []
    for entry in RULE_CATALOGUE_V2:
        for key, slots in entry['numbers'].items():
            for slot in slots:
                kind = slot['kind']
                for field in _MODELS[kind].model_fields:
                    # The slot fixes it, a number carries it, or a workload line's measure and period stand for it.
                    if field in carried or field in slot['fixed'] or entry.get('measures') and field in counted or kind == 'staffing_combinations':
                        continue
                    value = sample(kind, field)
                    if value is None:
                        unbuilt.append((entry['id'], kind, field))
                        continue
                    base = {'numbers': {key: n(None if key == 'apply' else 2)}, 'settings': {kind: {}}}
                    if kind == 'balance_goal' and field != 'metric':
                        base['settings'][kind] = {'metric': 'duties'}
                    if entry.get('measures') and key != 'apply':
                        base.update(measure='duties', period={'kind': 'calendar_week'})
                    changed = {**base, 'settings': {kind: {**base['settings'][kind], field: value}}}
                    cases += [[entry['id'], base], [entry['id'], changed]]
                    labels.append((entry['id'], key, kind, field, value))
    assert not unbuilt, unbuilt
    # Compared there: thousands of sentences are more than one pipe write.
    same = _run_node(client_modules, SCRIPT + """const said=payload.cases.map(([id,l])=>{const r=say(id,l);return JSON.stringify([r.text,r.facts]);});
        console.log(JSON.stringify(said.flatMap((x,i)=>i%2&&x===said[i-1]?[(i-1)/2]:[])));""", {'names': NAMES, 'cases': cases})
    silent = [labels[i] for i in same]
    assert not silent, silent
    assert len(labels) > 80


def test_a_line_setting_that_undoes_the_rules_own_is_said_though_it_is_the_default(client_modules):
    rule = {'max_consecutive_weekends': {'weekend_start': 5}}
    line = {'numbers': {'max': n(1)}, 'settings': {'max_consecutive_weekends': {'weekend_start': 4}}}
    same = {'numbers': {'max': n(1)}, 'settings': {'max_consecutive_weekends': {'weekend_start': 4}}}
    over, plain = say(client_modules, [['weekends_in_a_row', line, rule], ['weekends_in_a_row', same]])
    assert over['facts'] == [['Weekend starts on', 'Friday']] and plain['facts'] == []


def test_exceptions_sit_under_the_line_the_server_says_they_change(client_modules):
    """Everyone › Resident › one resident; a line that replaces nothing stands alone; none is ever lost or repeated."""
    lines = [{'id': i, 'numbers': {'max': n(v)}, 'who': who} for i, v, who in (
        ('person', 2, tree(any_of('person_ids', 'p-ana'))), ('all', 5, None), ('rank', 4, RANK), ('hours', 48, tree(any_of('category_ids', 'c-nur'))))]
    replaces = {'person': [{'replaced_line_id': 'all', 'numbers': ['max']}, {'replaced_line_id': 'rank', 'numbers': ['max']}],
                'rank': [{'replaced_line_id': 'all', 'numbers': ['max']}]}
    loop = {'person': [{'replaced_line_id': 'rank', 'numbers': ['max']}], 'rank': [{'replaced_line_id': 'person', 'numbers': ['max']}]}
    got = _run_node(client_modules, SCRIPT + r"""
      ruleCatalogue.learnSpecificity(payload.lines,{person:3,all:1,rank:2,hours:2});
      const at=(r,keep)=>ruleCatalogue.placedLines(payload.lines.map(full),r,keep&&new Set(keep)).map(p=>[p.line.id,p.depth,p.except,p.n]);
      console.log(JSON.stringify([at(payload.replaces),at(undefined),at(payload.loop),at(payload.replaces,['person','all'])]));""",
                    {'names': NAMES, 'lines': lines, 'replaces': replaces, 'loop': loop})
    assert got[0] == [['all', 0, False, 1], ['rank', 1, True, 2], ['person', 2, True, 0], ['hours', 0, False, 3]]
    # The server said nothing (a changed draft not checked yet): no line claims to be an exception.
    assert all(row[1:3] == [0, False] for row in got[1]) and len(got[1]) == 4
    assert sorted(row[0] for row in got[2]) == ['all', 'hours', 'person', 'rank']
    # A line hidden by a search: its exception moves to the next line it changes that is shown.
    assert got[3] == [['all', 0, False, 1], ['person', 1, True, 0]]


def locked_cases():
    for entry in RULE_CATALOGUE_V2:
        for key, slots in entry['numbers'].items():
            for slot in slots:
                yield entry['id'], key, slot['kind']


def test_always_mandatory_kinds_are_locked_and_nothing_else_is(client_modules):
    """Invariant 1: a line of an ALWAYS_MANDATORY kind has no strength to choose and its rule no off switch here; a cover
    target alone stays a preference and says so."""
    # As the server sends the entries: each slot of a safety kind with its reason.
    numbers = {e['id']: {k: [{**slot, 'mandatory_reason': reason} if (reason := _safety_reason(slot)) else slot for slot in slots]
                         for k, slots in e['numbers'].items()} for e in RULE_CATALOGUE_V2}
    cases = list(locked_cases())
    got = _run_node(client_modules, SCRIPT + r"""
      console.log(JSON.stringify(payload.cases.map(([id,key,kind])=>{const e=entry(id),l=full({numbers:{[key]:{value:key==='apply'?null:2,level:null}},settings:{[kind]:{}}});
        const read=[],f=ruleCatalogue.numberFields({...e,numbers:{[key]:e.numbers[key]}},l,true,read,undefined,()=>'');for(const r of read)r();
        const inForce=on=>({...e,rule:{id:'r',revision:1,definition:{rule:{on,lines:[l]}}},proposed:null});
        return [ruleCatalogue.lockedLine(e,l),ruleCatalogue.lockedRule(inForce(true)),ruleCatalogue.lockedRule(inForce(false)),f.node.querySelectorAll('button.rc-strength').length,l.numbers[key]?.level??null,
          ['','mandatory','medium','inherit'].map(c=>ruleCatalogue.bulkNumberLevel(e,key,'mandatory',c,l))];})));""",
                    {'names': NAMES, 'numbers': numbers, 'cases': cases})
    for (entry, key, kind), (line, rule, off, choices, level, bulk) in zip(cases, got):
        slot = next(x for x in numbers[entry][key] if x['kind'] == kind)
        hard = kind in s.ALWAYS_MANDATORY_KINDS and not slot['advisory']
        assert (line, rule) == (hard, hard), (entry, key, kind)
        assert off is False, 'a rule that is off can be turned on'
        if hard:
            assert choices == 0 and level == 'mandatory' and bulk == ['mandatory'] * 4, (entry, key, kind, choices, level, bulk)
    assert any(r[0] for r in got) and not all(r[0] for r in got)


def test_a_line_not_filled_in_yet_says_what_is_missing_and_nothing_else(client_modules):
    """Never "any duty" where the duty types must be chosen, and never an unreadable record nobody has picked."""
    minutes = {'numbers': {'min': n(20)}}
    cases = {
        'consecutive_duty_days': ({'numbers': {'max': n(1)}}, 'Everyone: at most 1 day in a row on duty types not chosen yet'),
        'rest_after_duty_run': ({'numbers': {'min': n(48)}}, 'Everyone: at least 48 hours off after a run of days (length not chosen yet) of duty types not chosen yet'),
        'rest_after_series': ({'numbers': {'apply': n(level='medium')}}, 'Everyone: prefer 2 days off after 1 or more days in a row of duty types not chosen yet'),
        'travel_between_places': (minutes, 'Everyone: at least 20 minutes to travel (starting place, destination not chosen yet)'),
    }
    said = sentences(client_modules, {entry: line for entry, (line, _) in cases.items()})
    assert said == {entry: words for entry, (_, words) in cases.items()}
    handover = sentences(client_modules, {'handover_overlap': minutes})['handover_overlap']
    assert handover.startswith('Every session: at least 20 minutes together for handover (') and handover.endswith(' not chosen yet)')
    assert 'Unavailable' not in handover and 'undefined' not in handover
    # Half chosen: what is there is said beside what is missing.
    half = _run_node(client_modules, SCRIPT + "console.log(JSON.stringify(say('travel_between_places',payload.line)));",
                     {'names': NAMES, 'line': {**minutes, 'settings': {'travel_buffer': {'from_location_id': 'l-main'}}}})
    assert half['text'] == 'Everyone: at least 20 minutes to travel (destination not chosen yet)' and half['facts'] == [['Starting place', 'Main Building']]


def sentences(client_modules, lines):
    return dict(_run_node(client_modules, SCRIPT + r"""
      console.log(JSON.stringify(payload.lines.map(([id,l])=>[id,ruleCatalogue.statementText(ruleCatalogue.lineStatement(ctx,entry(id),full(l),names),full(l),names)])));""",
                          {'names': NAMES, 'lines': list(lines.items())}))
