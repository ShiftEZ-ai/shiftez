"""A rule check and a proposal can answer in a compact form (`reply: compact`). Whom each line reaches reads the same on
the page, the full form stays the default, and a stored receipt answers as it was stored."""
import json
from collections import Counter
from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import duty_relative, rule_catalogue
from packages.contracts import schemas as s
from packages.domain import rule_map
from .test_client_read_recovery import run
from .test_rule_catalogue_api import approve, line, propose
from .test_rule_conditions import line as condition, tree

CHECK = '/api/rules/catalogue/duties_per_week/check'
CHECK_METADATA = {'check_revision', 'check_fingerprint', 'check_inputs'}


def varied(h):
    """Everyone everywhere; one clinic; people through one or both of two filters; each clinic on its own; two numbers."""
    a, b, c = h.seed['people']
    each = {**condition('service_ids', *h.seed['services']), 'count': 'each'}
    lines = [line(numbers={'max': {'value': 9}}),
             line(where=tree(condition('service_ids', h.seed['services'][0])), numbers={'max': {'value': 7}}),
             line(who={'match': 'any', 'conditions': [condition('person_ids', a, b), condition('category_ids', h.seed['category'])]},
                  numbers={'max': {'value': 6}}),
             line(who=tree(condition('person_ids', a)), where=tree(each), numbers={'max': {'value': 5}}),
             line(who=tree(condition('person_ids', c)), where=tree(condition('location_ids', h.seed['locations'][0])),
                  numbers={'max': {'value': 4}, 'target': {'value': 2, 'level': 'medium'}})]
    return lines


def answered(h, path, **body):
    response = h.client('coordinator').post(path, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def union(rows, side, key):
    """{line: {record: (every filter that matched it, whether any counting bucket counts it on its own)}}"""
    found = {}
    for row in rows:
        for item in row[side]:
            paths, each = found.setdefault(row['line_id'], {}).get(item[key], (set(), False))
            found[row['line_id']][item[key]] = (paths | set(item['matched_paths']), each or item.get('count') == 'each')
    return found


def opened(compact):
    return [{'line_id': row['line_id'], **{side: [{key: compact['ids'][n], 'matched_paths': group['matched_paths'], 'count': group['count']}
                                                  for group in row[side] for n in group['at']] for side, key in SIDES}}
            for row in compact['lines']]


SIDES = (('people', 'person_id'), ('clinics', 'service_id'), ('places', 'location_id'))


def test_a_compact_check_holds_the_same_reach_and_findings_as_the_full_one(h):
    lines = varied(h)
    full, compact = answered(h, CHECK, lines=lines), answered(h, CHECK, lines=lines, reply='compact')
    assert full == answered(h, CHECK, lines=lines, reply='full')
    excluded = {'reach_details', *CHECK_METADATA}
    assert {k: v for k, v in full.items() if k not in excluded} == {k: v for k, v in compact.items() if k not in excluded}
    assert not CHECK_METADATA & full.keys()
    assert CHECK_METADATA <= compact.keys()
    reach = compact['reach_details']
    assert s.RuleCompactReach.model_validate(reach).model_dump() == reach
    assert [row['line_id'] for row in reach['lines']] == [one['id'] for one in lines]  # each line once
    assert len(full['reach_details']['lines']) > len(lines)  # a row for each counting bucket and number
    for side, key in SIDES:
        expected = union(full['reach_details']['lines'], side, key)
        assert expected and union(opened(reach), side, key) == expected
    each = union(opened(reach), 'clinics', 'service_id')
    assert all(counted for _, counted in each[lines[3]['id']].values())
    assert not any(counted for _, counted in each[lines[1]['id']].values())


def test_incremental_check_scopes_one_changed_line_and_falls_back_on_stale_base(h):
    """A single-line edit keeps the complete findings but sends one reach row.

    The byte assertion is deliberately a payload budget rather than a timing
    budget. CPU and wall-clock budgets belong in the marked benchmark suites.
    """
    first = date(2026, 10, 4)
    base = [line(starts_on=str(first + timedelta(days=n)), ends_on=str(first + timedelta(days=n + 1)),
                 numbers={'max': {'value': 5}}) for n in range(400)]
    edited = [*base[:-1], {**base[-1], 'numbers': {'max': {'value': 6}}}]
    base_response = h.client('coordinator').post(CHECK, json={'lines': base, 'reply': 'compact'})
    assert base_response.status_code == 200, base_response.text
    base_check = base_response.json()
    full_response = h.client('coordinator').post(CHECK, json={'lines': edited, 'reply': 'compact'})
    assert full_response.status_code == 200, full_response.text
    full = full_response.json()
    incremental_response = h.client('coordinator').post(CHECK, json={
        'lines': edited,
        'reply': 'incremental',
        'incremental_base': {**base_check, 'lines': base, 'checked_lines': base_check['lines'], 'changed_line_ids': [base[-1]['id']]},
    })
    assert incremental_response.status_code == 200, incremental_response.text
    incremental = incremental_response.json()
    assert incremental['incremental'] == {'applied': True, 'changed_line_ids': [base[-1]['id']], 'reason': None}
    assert {row['line_id'] for row in incremental['reach_details']['lines']} <= {base[-1]['id']}
    assert {k: v for k, v in incremental.items() if k not in (
        'reach_details', 'incremental', 'incremental_patch', 'lines', 'reach', 'dated', 'applied_strengths', 'line_specificity', 'inherited', 'line_replaces')
    } == {k: v for k, v in full.items() if k not in (
        'reach_details', 'lines', 'reach', 'dated', 'applied_strengths', 'line_specificity', 'inherited', 'line_replaces')}
    for key in ('reach', 'dated', 'applied_strengths', 'line_specificity', 'inherited', 'line_replaces'):
        assert set(incremental.get(key, {})) <= {base[-1]['id']}
    assert len(incremental_response.content) < len(full_response.content) // 10
    assert len(incremental_response.content) < 100_000

    stale = h.client('coordinator').post(CHECK, json={
        'lines': edited,
        'reply': 'incremental',
        'incremental_base': {**base_check, 'lines': [{**base[0], 'note': 'different base'}, *base[1:]],
                             'changed_line_ids': [base[-1]['id']]},
    })
    assert stale.status_code == 200
    stale_body = stale.json()
    assert stale_body['incremental']['applied'] is False
    assert stale_body['incremental']['reason'] == 'base_mismatch'
    assert len(stale_body['reach_details']['lines']) == 400


def test_incremental_reach_preview_keeps_all_rows_and_cross_line_updates(h):
    """A focused preview still returns every changed reach row, including rows affected by outranking."""
    lines = [
        line(numbers={'max': {'value': 9}}),
        line(who=tree(condition('person_ids', h.seed['people'][0])), numbers={'max': {'value': 7}}),
        line(where=tree(condition('service_ids', h.seed['services'][0])), numbers={'max': {'value': 6}}),
        line(who=tree(condition('person_ids', h.seed['people'][1])), numbers={'max': {'value': 5}}),
        line(who=tree(condition('person_ids', h.seed['people'][2])), numbers={'max': {'value': 4}}),
    ]
    base = answered(h, CHECK, lines=lines, reply='compact')
    edited = [*lines[:3], {**lines[3], 'numbers': {'max': {'value': 3}}}, lines[4]]
    full = answered(h, CHECK, lines=edited, reply='compact')
    incremental = answered(h, CHECK, lines=edited, reply='incremental', reach_preview=True,
                           incremental_base={**base, 'lines': lines, 'checked_lines': base['lines'],
                                             'changed_line_ids': [lines[3]['id']]})

    assert incremental['incremental']['applied'] is True
    patch = incremental['incremental_patch']['maps']['reach_details']
    assert lines[0]['id'] not in patch['cleared']
    changed_reach_ids = {row['line_id'] for row in patch['changed']}
    assert changed_reach_ids <= {line['id'] for line in edited}
    reconstructed = {**base['reach_details'], 'lines': [
        *[row for row in base['reach_details']['lines'] if row['line_id'] not in patch['cleared']
          and row['line_id'] not in {fresh['line_id'] for fresh in patch['changed']}],
        *patch['changed'],
    ]}
    assert reconstructed == full['reach_details']


def test_incremental_base_mismatch_revision_and_day_return_complete_reach(h):
    lines = varied(h)
    base = answered(h, CHECK, lines=lines, reply='compact', day='2026-10-04')
    edited = [*lines[:-1], {**lines[-1], 'numbers': {'max': {'value': 8}}}]
    full = answered(h, CHECK, lines=edited, reply='compact', day='2026-10-04')
    base_request = {**base, 'lines': lines, 'checked_lines': base['lines'], 'changed_line_ids': [lines[-1]['id']]}

    stale_revision = answered(h, CHECK, lines=edited, reply='incremental', day='2026-10-04',
                              incremental_base={**base_request, 'check_revision': {
                                  **base['check_revision'], 'department_revision': base['check_revision']['department_revision'] + 1}})
    stale_day = answered(h, CHECK, lines=edited, reply='incremental', day='2026-10-05',
                         incremental_base=base_request)
    full_next_day = answered(h, CHECK, lines=edited, reply='compact', day='2026-10-05')
    for stale, expected in ((stale_revision, full), (stale_day, full_next_day)):
        assert stale['incremental'] == {'applied': False, 'changed_line_ids': [], 'reason': 'base_mismatch'}
        assert stale['reach_details'] == expected['reach_details']


def test_a_compact_check_is_for_the_same_readers_and_refuses_the_same_lines(h):
    lines = varied(h)
    for role in ('staff', 'auditor'):
        for reply in ('full', 'compact'):
            assert h.client(role).post(CHECK, json={'lines': lines, 'reply': reply}).status_code == 403
    assert h.client('coordinator').post(CHECK, json={'lines': lines, 'reply': 'short'}).status_code == 422
    twice = [lines[0], {**lines[0], 'id': str(uuid4())}]
    found = answered(h, CHECK, lines=twice, reply='compact')
    full = answered(h, CHECK, lines=twice)
    assert found['duplicates'] and {k: v for k, v in found.items() if k not in CHECK_METADATA} == full | {'reach_details': found['reach_details']}
    for side, key in SIDES:
        assert union(opened(found['reach_details']), side, key) == union(full['reach_details']['lines'], side, key)
    refused = {reply: propose(h, 'duties_per_week', twice, status=422, reply=reply)['error'] for reply in ('full', 'compact')}
    assert refused['compact']['code'] == refused['full']['code'] == 'DUPLICATE_LINES'
    assert refused['compact']['details'] == refused['full']['details']


def test_incremental_malformed_lines_and_general_policy_incremental_fail_closed(h):
    malformed = h.client('coordinator').post(CHECK, json={'lines': [line(), None], 'reply': 'incremental'})
    assert malformed.status_code == 422
    policy = h.client('coordinator').post('/api/policies/check', json={
        'reply': 'incremental', 'definition': {'rule': {'kind': 'max_duties', 'maximum': 5},
                                                'scope': {'person_id': h.seed['people'][0]}}})
    assert policy.status_code == 422


def test_a_definition_check_leaves_out_the_reach_only_when_asked(h):
    definition = {'rule': {'kind': 'max_duties', 'maximum': 5}, 'scope': {'person_id': h.seed['people'][0]}}
    full = answered(h, '/api/policies/check', definition=definition)
    compact = answered(h, '/api/policies/check', definition=definition, reply='compact')
    assert full['reach_details']['lines'] and full['people_now'] == 1
    assert compact == {k: v for k, v in full.items() if k != 'reach_details'}


def test_a_proposal_keeps_its_full_reply_unless_the_compact_one_is_asked_for(h, monkeypatch):
    asked, details = [], rule_map.reach_details
    monkeypatch.setattr(rule_map, 'reach_details', lambda *a, **k: asked.append(1) or details(*a, **k))
    payload = {'catalogue_id': 'duties_per_week', 'lines': varied(h), 'reason': 'Synthetic compact reply'}
    saved = {}
    for reply in ('full', 'compact'):
        key = str(uuid4())
        body = payload if reply == 'full' else {**payload, 'reply': 'compact'}
        answer = h.command('coordinator', 'rule.propose', body, key=key)
        assert not asked  # whom each line reaches is the editor's preview, never worked out while saving
        with transaction(h.app.state.engine) as db:
            stored = db.get(m.CommandReceipt, answer['receipt_id']).result
        # Sent again, the same command answers from its receipt: as it was stored, with nothing worked out again.
        assert h.command('coordinator', 'rule.propose', body, key=key) == stored == answer
        saved[reply] = answer
        h.command('coordinator', 'policy.decline', {'reason': 'Synthetic withdrawal'}, answer['record']['id'], answer['record']['revision'])
    assert saved['full']['check']['lines'] and 'check' not in saved['compact']
    assert saved['full'].keys() - saved['compact'].keys() == {'check'}
    assert saved['full']['record']['definition'] == saved['compact']['record']['definition']
    assert 'reply' not in saved['compact']['record']['definition']['rule']


def test_lines_added_in_bulk_are_checked_without_working_out_their_reach(h, monkeypatch):
    policy = approve(h, propose(h, 'duties_per_week', [line(numbers={'max': {'value': 9}})])['record'])
    asked, check = [], rule_catalogue._check
    monkeypatch.setattr(rule_catalogue, '_check', lambda *a, **k: asked.append(k['reach_preview']) or check(*a, **k))
    added = line(who=tree(condition('person_ids', h.seed['people'][0])), numbers={'max': {'value': 4}})
    preview = h.client('coordinator').post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': {
        'reason': 'Synthetic bulk line', 'items': [{'item_kind': 'rule.propose', 'target_id': policy['id'],
                                                    'expected_revision': policy['revision'], 'payload': {'add_lines': [added]}}]}})
    assert preview.status_code == 200, preview.text
    assert len(asked) > 1 and not any(asked)


def test_a_deep_link_reads_the_department_once(h, monkeypatch):
    lines = varied(h)
    approve(h, propose(h, 'duties_per_week', lines)['record'])
    approve(h, propose(h, 'duties_per_month', [line(numbers={'max': {'value': 9}})])['record'])
    path = '/api/rules/catalogue/duties_per_week/detail?day=2026-10-04&line_id=' + lines[0]['id']
    entry = next(e for e in h.get('coordinator', '/api/rules/catalogue?day=2026-10-04')['entries'] if e['id'] == 'duties_per_week')
    calls = Counter()
    for module, name in ((rule_catalogue, '_rows'), (rule_catalogue, '_in_force'), (rule_catalogue, 'draft_findings'),
                         (duty_relative, 'department_notices')):
        monkeypatch.setattr(module, name, lambda *a, _name=name, _real=getattr(module, name), **k: (
            calls.update([_name]) or _real(*a, **k)))
    assert h.get('coordinator', path)['entry'] == entry
    assert calls == {'_rows': 1, '_in_force': 1, 'department_notices': 1}


def test_the_line_panel_reads_the_same_reach_from_either_form(client_modules, h, tmp_path):
    lines = varied(h)
    given = tmp_path / 'given.json'
    given.write_text(json.dumps({'lines': lines, 'full': answered(h, CHECK, lines=lines),
                                 'compact': answered(h, CHECK, lines=lines, reply='compact')}))
    run(client_modules, f"const given=JSON.parse((await import('node:fs')).readFileSync({json.dumps(str(given))},'utf8'));" + r"""
const {checkLines}=await mod('rule_catalogue.js'),{lineReach}=await mod('rule_line_reach.js');
const sent=[];let form='full';
globalThis.fetch=async(path,options)=>{sent.push(JSON.parse(options.body));return json(given[form]);};
const entry={id:'duties_per_week',catalogue_version:1,default_settings:{},rule:null};
const read=async()=>{const out=[];
  for(const [n,line] of given.lines.entries()){
    const r=lineReach(ctx,{day:'2026-10-04',line:()=>line,lines:()=>given.lines,fromSaved:async()=>null,label:(_,v)=>v,
      check:lines=>checkLines(entry,{on:true,lines,settings:{[form]:{}}})});
    await until(()=>r.now());const now=r.now(),by=(a,b)=>a[0]<b[0]?-1:1;
    out.push([n,r.noun('who'),now.clinics.size?r.noun('where'):'',[...now.people].sort(by),[...now.clinics].sort(by),
      [...now.paths].map(([id,set])=>[id,[...set].sort()]).sort(by)]);}
  return out;};
const full=await read();form='compact';const compact=await read();
assert.ok(sent.every(body=>body.reply==='compact'));
assert.ok(new Set(full.map(x=>x[1])).size>1,'the lines reach different people');
assert.deepEqual(compact,full);
""")


def test_client_merges_incremental_reach_without_losing_held_lines(client_modules):
    from .test_client_read_recovery import run
    run(client_modules, r"""
const {mergeIncrementalCheck}=await mod('rule_catalogue.js');
const held={duplicates:[{line_ids:['a','b']}],overlaps:[{line_id:'a'}],warnings:[{line_id:'a'}],issues:[],
  reach:{a:1,b:1},line_specificity:{a:1,b:2},reach_details:{ids:['p1','p2'],lines:[
    {line_id:'a',people:[{person_id:'p1',matched_paths:['who.0']}],clinics:[],places:[]},
    {line_id:'b',people:[{person_id:'p2',matched_paths:['who.1']}],clinics:[],places:[]}]}};
const patch={duplicates:held.duplicates,overlaps:[],warnings:[],issues:held.issues,
  reach:{a:1,b:2},line_specificity:held.line_specificity,incremental:{applied:true,changed_line_ids:['b'],reason:null},
  reach_details:{ids:['p2'],lines:[{line_id:'b',people:[{person_id:'p2',matched_paths:['who.2']}],clinics:[],places:[]}]}};
const merged=mergeIncrementalCheck(held,patch);
assert.deepEqual(merged.duplicates,held.duplicates);assert.deepEqual(merged.overlaps,held.overlaps);assert.deepEqual(merged.warnings,held.warnings);
assert.deepEqual(merged.reach_details.lines.map(x=>x.line_id),['a','b']);
assert.deepEqual(merged.reach_details.lines.find(x=>x.line_id==='a').people[0].matched_paths,['who.0']);
assert.deepEqual(merged.reach_details.lines.find(x=>x.line_id==='b').people[0].matched_paths,['who.2']);
""")


def test_client_incremental_merge_applies_cross_line_replacements_and_clears(client_modules):
    from .test_client_read_recovery import run
    run(client_modules, r"""
const {mergeIncrementalCheck}=await mod('rule_catalogue.js');
const line=id=>({id});
const held={lines:[line('a'),line('b')],duplicates:[],overlaps:[],warnings:[],issues:[],
  reach:{a:2,b:1},inherited:{b:{max:{value:5}}},relations:{b:{line_id:'b'}},line_replaces:{b:[{replaced_line_id:'a',numbers:['max']}]},
  reach_details:{ids:['p1'],lines:[{line_id:'a',people:[],clinics:[],places:[]},{line_id:'b',people:[],clinics:[],places:[]}]}};
const next={lines:[line('b')],duplicates:[],overlaps:[],warnings:[],issues:[],incremental:{applied:true,changed_line_ids:['a'],reason:null},
  reach:{b:1},inherited:{},relations:{},line_replaces:{},reach_details:{ids:[],lines:[]},
  incremental_patch:{lines:{changed:[],cleared:['a']},maps:{
    reach:{changed:{b:1},cleared:['a']},inherited:{changed:{},cleared:['b']},relations:{changed:{},cleared:['b']},line_replaces:{changed:{},cleared:['b']},
    reach_details:{changed:[],cleared:['a','b'],ids:[]}}}};
const merged=mergeIncrementalCheck(held,next);
assert.deepEqual(merged.lines.map(x=>x.id),['b']);assert.deepEqual(merged.reach,{b:1});
assert.deepEqual(merged.inherited,{});assert.deepEqual(merged.relations,{});assert.deepEqual(merged.line_replaces,{});
assert.deepEqual(merged.reach_details,{ids:[],lines:[]});
""")


def test_client_check_lines_merges_reach_preview_rows_like_a_fresh_check(client_modules):
    from .test_client_read_recovery import run
    run(client_modules, r"""
const {checkLines}=await mod('rule_catalogue.js');
const lines=[{id:'a'},{id:'b'}],entry={id:'duties_per_week',catalogue_version:1,default_settings:{},rule:null};
const compact=reach=>({duplicates:[],overlaps:[],warnings:[],issues:[],reach_details:reach});
const fresh=compact({ids:['p1','p2'],lines:[
  {line_id:'a',people:[{matched_paths:['who.0'],count:'all',at:[0]}],clinics:[],places:[]},
  {line_id:'b',people:[{matched_paths:['who.1'],count:'all',at:[1]}],clinics:[],places:[]}]});
const heldCheck=compact({ids:['p1','p2'],lines:[
  {line_id:'a',people:[{matched_paths:['who.0'],count:'all',at:[0]}],clinics:[],places:[]},
  {line_id:'b',people:[{matched_paths:['who.old'],count:'all',at:[1]}],clinics:[],places:[]}]});
const patch={...compact({ids:['p1','p2'],lines:[
  {line_id:'b',people:[{matched_paths:['who.1'],count:'all',at:[1]}],clinics:[],places:[]}]}),
  incremental:{applied:true,changed_line_ids:['b'],reason:null},
  incremental_patch:{lines:{changed:[],cleared:[]},maps:{reach_details:{
    changed:[{line_id:'b',people:[{matched_paths:['who.1'],count:'all',at:[1]}],clinics:[],places:[]}],cleared:[],ids:['p1','p2']}}}};
let mode='full',asked=0;globalThis.fetch=async()=>{asked++;return json(mode==='held'?heldCheck:mode==='full'?fresh:patch);};
// An answer is shared for a second: each of these asks comes later.
let now=Date.now();Date.now=()=>now+=2000;
const freshFullCheck=await checkLines(entry,{on:true,lines,settings:{},reach_preview:true});
mode='held';const heldClient=await checkLines(entry,{on:true,lines,settings:{},reach_preview:true});
mode='incremental';const mergedClient=await checkLines(entry,{on:true,lines,settings:{},reach_preview:true,
  incremental:{baseLines:lines,changedLineIds:['b']},incrementalBase:{...heldClient,lines,checked_lines:heldClient.lines,
    check_revision:{department_revision:1},check_fingerprint:'same',check_inputs:{}}});
assert.equal(asked,3);
const reachOf=check=>check.reach_details.lines.map(row=>[row.line_id,...row.people.map(x=>[
  x.person_id,x.matched_paths,x.count])]);
assert.deepEqual(reachOf(mergedClient),reachOf(freshFullCheck));
assert.ok(reachOf(mergedClient).every(row=>row.every(value=>value!==undefined)));
assert.ok(!JSON.stringify(mergedClient.reach_details).includes('"at"'));
""")


@pytest.mark.parametrize('first', ['incremental', 'compact'])
def test_client_shares_one_check_of_the_same_lines_whatever_reply_each_asks_for(client_modules, first):
    """A kept change is checked once: the page asks for an incremental reply, the open line's panel for a compact one."""
    run(client_modules, f"const first={json.dumps(first)};" + r"""
const {checkLines}=await mod('rule_catalogue.js');
const entry={id:'duties_per_week',catalogue_version:1,default_settings:{},rule:null};
const before=[{id:'a'},{id:'b'}],lines=[{id:'a'},{id:'b',note:'Agreed'}];
const findings={duplicates:[],overlaps:[],warnings:[],issues:[]};
const earlier={...findings,lines:before,reach:{a:1,b:1},check_revision:{},check_fingerprint:'same',check_inputs:{}};
const whole={...findings,lines,reach:{a:1,b:2}};
const patch={...findings,lines:[],incremental:{applied:true,changed_line_ids:['b'],reason:null},
  incremental_patch:{lines:{changed:[lines[1]],cleared:[]},maps:{reach:{changed:{b:2},cleared:[]}}}};
const sent=[];let gate=hold();
globalThis.fetch=async(_,options)=>{const body=JSON.parse(options.body);sent.push(body.reply);await gate.promise;
  return json(body.reply==='incremental'?patch:whole);};
const asks={compact:fresh=>checkLines(entry,{on:true,lines,settings:{},reach_preview:false},undefined,fresh),
  incremental:()=>checkLines(entry,{on:true,lines,settings:{},reach_preview:false,
    incremental:{baseLines:before,changedLineIds:['b']},incrementalBase:earlier})};
const second=first==='compact'?'incremental':'compact',answers=[asks[first](),asks[second]()];
await settle();assert.deepEqual(sent,[first]);
// What gates a proposal joins a whole check on its way, never one built on an earlier check.
const gating=asks.compact(true);
await settle();assert.deepEqual(sent,first==='compact'?['compact']:['incremental','compact']);
gate.send();
for(const answer of await Promise.all([...answers,gating])){
  assert.deepEqual(answer.lines,lines);assert.deepEqual(answer.reach,{a:1,b:2});}
""")


def test_client_incremental_merge_preserves_non_last_line_order(client_modules):
    from .test_client_read_recovery import run
    run(client_modules, r"""
const {mergeIncrementalCheck}=await mod('rule_catalogue.js');
const line=id=>({id});
const held={lines:[line('L0'),line('L1'),line('L2')],duplicates:[],overlaps:[],warnings:[],issues:[],reach:{L0:1,L1:1,L2:1},
  reach_details:{ids:[],lines:[]}};
const next={lines:[line('L0')],duplicates:[],overlaps:[],warnings:[],issues:[],
  incremental:{applied:true,changed_line_ids:['L0'],reason:null},reach:{L0:2},reach_details:{ids:[],lines:[]},
  incremental_patch:{lines:{changed:[line('L0')],cleared:[]},maps:{reach:{changed:{L0:2},cleared:[]},reach_details:{changed:[],cleared:[],ids:[]}}}};
const merged=mergeIncrementalCheck(held,next);
assert.deepEqual(merged.lines.map(l=>l.id),['L0','L1','L2']);
""")


def test_both_forms_resolve_identical_clinics_by_equivalence_class(h):
    """A skill held at one clinic, at any of 15 clinics a duty may share: 14 identical clinics collapse to one class (#4634)
    and both forms return 200 with the exact same people reached as the direct 2-clinic rule."""
    with transaction(h.app.state.engine, write=True) as db:
        base = db.get(m.Service, h.seed['services'][0])
        kept = {c.key: getattr(base, c.key) for c in m.Service.__table__.columns if c.key not in ('id', 'seq')}
        clinics = [m.Service(id=str(uuid4()), **{**kept, 'name': f'Synthetic clinic {n}'}) for n in range(13)]
        db.add_all(clinics)
        services = [*h.seed['services'], *(clinic.id for clinic in clinics)]
        for kind in db.scalars(select(m.AssignmentType)):
            kind.definition = {**kind.definition, 'allow_shared_services': True}
        grants = list(db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.capability_id == h.seed['capability'])))
        holders = {grant.person_id for grant in grants}
        for grant in grants:
            grant.service_id = h.seed['services'][0]
    who = condition('capability_ids', h.seed['capability'])
    many_where, direct_where = condition('service_ids', *services), condition('service_ids', *services[:2])
    many_lines = [line(who=tree(who), where=tree(many_where), numbers={'max': {'value': 5}})]
    direct_lines = [{**many_lines[0], 'where': tree(direct_where)}]
    direct = answered(h, CHECK, lines=direct_lines, reply='full')
    expected_people = union(direct['reach_details']['lines'], 'people', 'person_id')
    assert set(expected_people[many_lines[0]['id']]) == holders
    full_check = answered(h, CHECK, lines=many_lines, reply='full')
    compact_check = answered(h, CHECK, lines=many_lines, reply='compact')
    excluded = {'reach_details', *CHECK_METADATA}
    assert {k: v for k, v in full_check.items() if k not in excluded} == {
        k: v for k, v in compact_check.items() if k not in excluded}
    assert union(full_check['reach_details']['lines'], 'people', 'person_id') == expected_people
    assert union(opened(compact_check['reach_details']), 'people', 'person_id') == expected_people
    assert set(union(full_check['reach_details']['lines'], 'clinics', 'service_id')[many_lines[0]['id']]) == set(services)
    many_def = {'rule': {'kind': 'max_duties', 'maximum': 5}, 'scope': {'conditions': tree(who, many_where)}}
    direct_def = {'rule': {'kind': 'max_duties', 'maximum': 5}, 'scope': {'conditions': tree(who, direct_where)}}
    full_policy = answered(h, '/api/policies/check', definition=many_def, reply='full')
    compact_policy = answered(h, '/api/policies/check', definition=many_def, reply='compact')
    assert full_policy['people_now'] == answered(h, '/api/policies/check', definition=direct_def, reply='full')['people_now'] == len(holders)
    assert compact_policy == {k: v for k, v in full_policy.items() if k != 'reach_details'}


def test_both_forms_refuse_a_line_whose_reach_cannot_be_worked_out(h):
    """15 clinics each holding a distinct referenced skill on a shared duty: none can collapse, so both forms refuse with 422."""
    with transaction(h.app.state.engine, write=True) as db:
        base = db.get(m.Service, h.seed['services'][0])
        kept = {c.key: getattr(base, c.key) for c in m.Service.__table__.columns if c.key not in ('id', 'seq')}
        clinics = [m.Service(id=str(uuid4()), **{**kept, 'name': f'Synthetic clinic {n}'}) for n in range(13)]
        db.add_all(clinics)
        services = [*h.seed['services'], *(clinic.id for clinic in clinics)]
        for kind in db.scalars(select(m.AssignmentType)):
            kind.definition = {**kind.definition, 'allow_shared_services': True}
        base_cap = db.get(m.Capability, h.seed['capability'])
        cap_kept = {c.key: getattr(base_cap, c.key) for c in m.Capability.__table__.columns if c.key not in ('id', 'seq')}
        extra_caps = [m.Capability(id=str(uuid4()), **{**cap_kept, 'name': f'Synthetic skill {n}'}) for n in range(1, len(services))]
        db.add_all(extra_caps)
        skills = [h.seed['capability'], *(cap.id for cap in extra_caps)]
        grants = list(db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.capability_id == h.seed['capability'])))
        assert grants
        for grant in grants:
            grant.service_id = services[0]
        holder = grants[0]
        grant_kept = {c.key: getattr(holder, c.key) for c in m.CapabilityGrant.__table__.columns if c.key not in ('id', 'seq')}
        for skill_id, service_id in zip(skills[1:], services[1:]):
            db.add(m.CapabilityGrant(id=str(uuid4()), **{**grant_kept, 'capability_id': skill_id, 'service_id': service_id}))
    who, where = condition('capability_ids', *skills), condition('service_ids', *services)
    lines = [line(who=tree(who), where=tree(where), numbers={'max': {'value': 5}})]
    definition = {'rule': {'kind': 'max_duties', 'maximum': 5}, 'scope': {'conditions': tree(who, where)}}
    for path, body in ((CHECK, {'lines': lines}), ('/api/policies/check', {'definition': definition})):
        replies = [h.client('coordinator').post(path, json={**body, 'reply': reply}) for reply in ('full', 'compact')]
        assert [reply.status_code for reply in replies] == [422, 422], (path, [reply.text for reply in replies])
        assert replies[0].json()['error']['code'] == replies[1].json()['error']['code']
    refused = [propose(h, 'duties_per_week', lines, status=422, reply=reply)['error'] for reply in ('full', 'compact')]
    assert refused[0]['code'] == refused[1]['code'] and refused[0]['message'] == refused[1]['message']
