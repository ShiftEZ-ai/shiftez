"""Typed solver exclusion reasons and open-place explanations from the real compiled findings.ts in Node."""
import json
import subprocess
import typing

from packages.contracts import schemas
from packages.domain import solver_summary


def _run(client_modules, body, data):
    script = (
        f"const m=await import({json.dumps((client_modules / 'findings.js').as_uri())});"
        "const i=JSON.parse(process.argv[1]);" + body
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(data)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(out.stdout)


def test_reason_text_explains_typed_solver_codes_and_preserves_fallbacks(client_modules):
    cases = [
        {'kind': 'RULE', 'code': 'ATTACHMENT_PAIRING', 'rule': 'Attachment pairing'},
        {'kind': 'RULE', 'code': 'SUPERVISION_RANK', 'rule': None},
        {'kind': 'RULE', 'code': 'SUPERVISOR_CAPACITY', 'rule': 'Clinic ratio'},
        {'kind': 'RULE', 'code': 'SUPERVISOR_SCOPED_CAPACITY', 'rule': None},
        {'kind': 'RULE', 'code': 'EXTERNAL_CLASSIFICATION_UNKNOWN', 'rule': None},
        {'kind': 'NOT ELIGIBLE', 'code': 'SUPERVISION_UNAVAILABLE', 'rule': None},
        {'kind': 'NOT ELIGIBLE', 'code': 'DUTY_NOT_EDITABLE', 'rule': None},
        {'kind': 'NOT ELIGIBLE', 'code': 'OUTSIDE_GENERATION_POPULATION', 'rule': None},
        {'kind': 'NOT ELIGIBLE', 'code': 'USUAL_ASSIGNEES_FIXED', 'rule': None},
        {'kind': 'NOT ELIGIBLE', 'code': 'ELIGIBILITY_ENDED', 'rule': None},
        {'kind': 'LEAVE', 'code': 'UNAVAILABLE', 'rule': 'Private leave type'},
        {'kind': 'REST', 'code': 'MIN_REST', 'rule': '12h rest'},
        {'kind': 'RULE', 'code': 'UNLISTED_FUTURE_CODE', 'rule': 'Custom rule'},
        {},
    ]
    got = _run(client_modules, 'console.log(JSON.stringify(i.map(m.reasonText)));', cases)
    assert got == [
        'not paired with their attached supervisor (Attachment pairing)',
        'would leave supervision rank requirements unmet',
        'would exceed supervision capacity (Clinic ratio)',
        'would exceed supervision capacity for a group',
        'needs external duty classification',
        'no eligible supervisor',
        'session outside this run',
        'outside the selected group',
        'session keeps its usual assignees',
        'clinic eligibility ended',
        'on leave',
        'would break rest (12h rest)',
        'would break a rule (Custom rule)',
        'would break a rule',
    ]


def test_every_unmapped_planning_exclusion_code_has_plain_wording(client_modules):
    """Any PlanningExclusionCode absent from solver_summary.NOT_USABLE must still explain itself via findings.ts."""
    unmapped = sorted(set(typing.get_args(schemas.PlanningExclusionCode)) - set(solver_summary.NOT_USABLE))
    assert unmapped
    got = _run(
        client_modules,
        "console.log(JSON.stringify(i.map(code=>[code,m.reasonText({kind:'NOT ELIGIBLE',code})])));",
        unmapped,
    )
    for code, wording in got:
        assert wording not in {'', 'not eligible', 'would break a rule'}, (code, wording)


def test_place_reason_and_open_place_issue_explain_code_specific_people_blockers(client_modules):
    single = {
        'people': [{'person_id': 'p1', 'kind': 'RULE', 'code': 'ATTACHMENT_PAIRING', 'rule_id': 'r1', 'rule': 'Consultant pairing'}],
        'unusable': {},
    }
    several = {
        'people': [
            {'person_id': 'p1', 'kind': 'RULE', 'code': 'SUPERVISOR_CAPACITY', 'rule_id': 'r2', 'rule': 'Supervision cap'},
            {'person_id': 'p2', 'kind': 'RULE', 'code': 'SUPERVISOR_CAPACITY', 'rule_id': 'r2', 'rule': 'Supervision cap'},
            {'person_id': 'p3', 'kind': 'RULE', 'code': 'SUPERVISION_RANK', 'rule_id': None, 'rule': None},
        ],
        'unusable': {},
    }
    got = _run(
        client_modules,
        "const who=id=>({p1:'Dr Alpha',p2:'Dr Beta',p3:'Dr Gamma'}[id]||id);"
        "console.log(JSON.stringify(i.map(p=>({reason:m.placeReason(p,who),issue:m.openPlaceIssue(p,who,'Clinic','AM')}))));",
        [single, several],
    )
    assert got[0]['reason'] == {
        'text': 'The only person who could work it, Dr Alpha, is not paired with their attached supervisor (Consultant pairing)',
        'fix': 'exception',
    }
    assert got[0]['issue']['why'] == [
        {'who': 'Dr Alpha', 'reason': 'not paired with their attached supervisor (Consultant pairing)'},
    ]
    assert got[1]['reason'] == {
        'text': 'Nobody who could work it is free: 2 would exceed supervision capacity (Supervision cap), 1 would leave supervision rank requirements unmet',
        'fix': 'exception',
    }
    assert got[1]['issue']['why'] == [
        {'who': 'Dr Alpha', 'reason': 'would exceed supervision capacity (Supervision cap)'},
        {'who': 'Dr Beta', 'reason': 'would exceed supervision capacity (Supervision cap)'},
        {'who': 'Dr Gamma', 'reason': 'would leave supervision rank requirements unmet'},
    ]


def test_exclusion_counts_reconcile_generic_unusable_without_double_counting_or_mutation(client_modules):
    full_replace = {
        'people': [],
        'unusable': {'not eligible for this session': 3},
        'exclusion_counts': [
            {'code': 'ELIGIBILITY_ENDED', 'service_id': 'svc-1', 'rule_id': None, 'people': 2},
            {'code': 'ELIGIBILITY_ENDED', 'service_id': 'svc-2', 'rule_id': None, 'people': 1},
            {'code': 'DUTY_NOT_EDITABLE', 'service_id': None, 'rule_id': None, 'people': 0},
        ],
    }
    partial_with_skill = {
        'people': [],
        'unusable': {'not eligible for this session': 4, 'missing required skill: ICU': 1},
        'exclusion_counts': [
            {'code': 'SUPERVISION_UNAVAILABLE', 'service_id': None, 'rule_id': None, 'people': 2},
            {'code': 'USUAL_ASSIGNEES_FIXED', 'service_id': None, 'rule_id': None, 'people': 1},
            {'code': 'CAPABILITY_NOT_GRANTED', 'service_id': None, 'rule_id': None, 'people': 1},
        ],
    }
    already_named = {
        'people': [],
        'unusable': {'clinic eligibility ended': 2},
        'exclusion_counts': [{'code': 'ELIGIBILITY_ENDED', 'service_id': 'svc-1', 'rule_id': None, 'people': 2}],
    }
    counts_only = {
        'exclusion_counts': [{'code': 'OUTSIDE_GENERATION_POPULATION', 'service_id': None, 'rule_id': None, 'people': 4}],
        'message': 'fallback message',
    }
    got = _run(
        client_modules,
        "const who=id=>id;"
        "const snapshot=JSON.stringify(i);"
        "const results=i.map(p=>({reason:m.placeReason(p,who),issue:m.openPlaceIssue(p,who,'Ward','AM')}));"
        "console.log(JSON.stringify({results,unchanged:JSON.stringify(i)===snapshot}));",
        [full_replace, partial_with_skill, already_named, counts_only],
    )
    assert got['unchanged'] is True
    r_full, r_partial, r_named, r_only = got['results']

    assert r_full['reason'] == {'text': 'Nobody can work it: 3 people clinic eligibility ended', 'fix': ''}
    assert r_full['issue']['more'] == ['3 people clinic eligibility ended']

    assert r_partial['reason'] == {'text': 'Nobody who can work here has the skill ICU', 'fix': 'skill'}
    assert r_partial['issue']['more'] == [
        '1 person not eligible for this session',
        '1 person missing required skill: ICU',
        '2 people no eligible supervisor',
        '1 person session keeps its usual assignees',
    ]

    assert r_named['reason'] == {'text': 'Nobody can work it: 2 people clinic eligibility ended', 'fix': ''}
    assert r_named['issue']['more'] == ['2 people clinic eligibility ended']

    assert r_only['reason'] == {'text': 'Nobody can work it: 4 people outside the selected group', 'fix': ''}
    assert r_only['issue']['reason'] == 'Nobody can work it: 4 people outside the selected group'
    assert r_only['issue']['more'] == ['4 people outside the selected group']
