"""Issue 4640: a workload rule in force beside a rule of an older form is edited on its own page, like any other: from the
line a finding names to the usual proposal. The compiled client in Node with the API's own answers."""
from .test_block_limit_dates import WEEK
from .test_client_rule_proposals import LINE, screen  # noqa: F401
from .test_rule_catalogue_api import approve, line, propose
from .test_waiting_rule_beside_older_rule import WEEKLY_CAP, version, waiting_rest

PAGE = LINE + r"""
ctx.me.catalogue_version=1;ctx.catalogues.policies=given.policies;const went=[],sheets=[];
const open=async parts=>{main.replaceChildren();await ruleCataloguePage(ctx,main,{parts,openTag(){},navigate:v=>went.push(v),openSheet:p=>sheets.push(p.id)});await settle();};
"""


def group_and_person(h):
    """A group owes two duties a week, one person may have none; an older rule makes the department's page the first list."""
    rotation = h.configure('rotation_types', {'name': 'Synthetic placement', 'starts_on': '2026-01-01'})['record']
    shape = {**WEEK}
    minimum = line(numbers={'min': {'value': 2, 'level': 'mandatory'}}, **shape)
    limit = line(numbers={'max': {'value': 0, 'level': 'mandatory'}}, who={'conditions': [{'field': 'person_ids', 'values': [h.seed['people'][0]]}]}, **shape)
    rule = approve(h, propose(h, 'workload_limit', [minimum, limit], catalogue_version=2)['record'])
    h.policy(WEEKLY_CAP)
    assert version(h) == 1
    return rule, rotation


def reads(h, role, line_id):
    listed = h.get(role, '/api/rules/catalogue')
    assert listed['catalogue_version'] == 1 and 'workload_limit' not in {e['id'] for e in listed['entries']}
    return {'policies': h.get(role, '/api/catalogues?include=policies')['policies'],
            'reads': {'/catalogue/workload_limit/detail': h.get(role, f'/api/rules/catalogue/workload_limit/detail?version=2&line_id={line_id}'),
                      '/api/policies/capabilities': h.get(role, '/api/policies/capabilities'),
                      '/api/rules/catalogue': listed}}


def test_the_line_a_finding_names_opens_in_the_editor_and_its_change_is_proposed(screen, h):  # noqa: F811
    rule, _ = group_and_person(h)
    first, second = rule['definition']['rule']['lines']
    [command] = screen(PAGE + r"""
await open(['workload_limit',given.line]);
assert.ok(panel(),main.textContent);assert.ok(!/here: /.test(main.textContent));
fill(panel(),'Minimum','1');await proposeOne('One duty a week is enough');
done(await commands());
""", 'coordinator', line=first['id'], **reads(h, 'coordinator', first['id']))
    saved = h.command('coordinator', command['kind'], command['payload'])['record']
    assert saved['status'] == 'proposed'  # an approver still decides
    changed, kept = saved['definition']['rule']['lines']
    assert changed['numbers']['min']['value'] == 1 and kept == second
    assert {k: v for k, v in changed.items() if k != 'numbers'} == {k: v for k, v in first.items() if k != 'numbers'}
    assert next(p for p in h.get('coordinator', '/api/catalogues')['policies'] if p['id'] == rule['id'])['status'] == 'active'


def test_a_rotation_is_taken_out_of_the_minimum_only(h):
    rule, rotation = group_and_person(h)
    first, second = rule['definition']['rule']['lines']
    without = {**first, 'who': {'match': 'all', 'conditions': [{'field': 'rotation_type_ids', 'op': 'none', 'values': [rotation['id']]}]}}
    proposal = propose(h, 'workload_limit', [without, second], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record']
    minimum, limit = approve(h, proposal)['definition']['rule']['lines']
    assert limit == second
    assert minimum['who']['conditions'][0]['op'] == 'none' and minimum['who']['conditions'][0]['values'] == [rotation['id']]
    assert {k: v for k, v in minimum.items() if k != 'who'} == {k: v for k, v in first.items() if k != 'who'}


def test_an_approver_reads_who_edits_and_the_list_says_what_else_is_in_force(screen, h):  # noqa: F811
    waiting = waiting_rest(h)
    rule, _ = group_and_person(h)
    first = rule['definition']['rule']['lines'][0]
    said = screen(PAGE + r"""
await open(['workload_limit',given.line]);const text=main.textContent,edits=main.querySelectorAll('button').some(b=>/^Propose/.test(b.textContent));
await open([]);const note=main.querySelectorAll('.notice').find(n=>/in force/.test(n.textContent));
const [rule,waiting]=note.querySelectorAll('button');rule.click();waiting.click();
done({page:text,edits,note:note.textContent,went,sheets});
""", 'approver', **reads(h, 'approver', first['id']), line=first['id'])
    assert 'a coordinator proposes changes, an approver decides' in said['page'] and said['edits'] is False
    assert said['note'] == '1 more rule in force: Workload limit. Open this rule here: Rest between duties (waiting for approval).'
    assert said['went'] == ['rules/workload_limit'] and said['sheets'] == [waiting['id']]


def test_an_older_version_leads_to_the_line_in_force(screen, h):  # noqa: F811
    rule, _ = group_and_person(h)
    first, second = rule['definition']['rule']['lines']
    new = approve(h, propose(h, 'workload_limit', [first], 200, rule['revision'], policy_id=rule['id'], catalogue_version=2)['record'])
    old = {**rule, 'status': 'retired'}
    said = screen(LINE + r"""
const {ruleInForce,inForcePath}=await mod('rule_catalogue.js');const at=(r,l)=>{const x=ruleInForce(given.policies,r);return x&&[x.id,inForcePath(x,l)];};
done({kept:at(given.old,given.first),gone:at(given.old,given.second),one:at({...given.old,definition:{...given.old.definition,workspace_id:'w'}},given.first)||null});
""", 'coordinator', old=old, first=first['id'], second=second['id'], policies=h.get('coordinator', '/api/catalogues')['policies'])
    assert said == {'kept': [new['id'], f"rules/workload_limit/{first['id']}"], 'gone': [new['id'], 'rules/workload_limit'], 'one': None}
