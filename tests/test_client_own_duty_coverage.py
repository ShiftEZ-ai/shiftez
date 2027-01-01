"""The Schedule List's Status for a staff member's own published duties: the cover the server sends them (GET
/api/publications/{id}/coverage: rows for their duties, rule findings withheld), and Unknown without a current one or when only a rule could explain it."""
import json

import pytest

from .test_client_app_fragments import cut, node

FULL = {'shift_id': 's', 'status': 'covered', 'required': 1, 'available_eligible': 1, 'places_open': 0}
SHORT = {'shift_id': 's', 'status': 'gap', 'required': 3, 'available_eligible': 1, 'places_open': 2}
ONE = {'shift_id': 's', 'status': 'gap', 'required': 2, 'available_eligible': 1, 'places_open': 1}
ROLE = {'shift_id': 's', 'status': 'gap', 'required': 1, 'available_eligible': 1, 'places_open': 0}


def status_lines(source):
    """The List's own lines for a session's Status: what an error counts for, and from the check's state to the colour."""
    return cut(source, r'\n( *const failed = [^\n]*\n *const facts = [^\n]*\n *const current = !!v && .*?\n *const toneOf = [^\n]*\n)')


@pytest.mark.parametrize(('case', 'coverage', 'session', 'fresh', 'shown', 'tone'), [
    ('covered', [FULL], {}, True, 'Covered', 'ok'),
    ('short', [SHORT], {}, True, '2 places open', 'warn'),
    ('one short', [ONE], {}, True, '1 place open', 'warn'),
    ('worst part of the duty', [FULL, ONE], {}, True, '1 place open', 'warn'),
    ('a gap with every place filled: a rule or a colleague, not theirs to read', [ROLE], {}, True, 'Unknown', ''),
    ('missing: nothing read', None, {}, True, 'Unknown', ''),
    ('missing: no row for this duty', [{**FULL, 'shift_id': 'other'}], {}, True, 'Unknown', ''),
    ('out of date', [FULL], {}, False, 'Unknown', ''),
    ('closed', [SHORT], {'cancelled': True}, True, 'Closed', ''),
])
def test_a_staff_member_sees_the_cover_the_server_sends(client_modules, case, coverage, session, fresh, shown, tone):
    source = (client_modules / 'planner_tools.js').read_text(encoding='utf-8')
    got = node(f"const {{coverageProjection,coverageRowsOf,coverageText,ownDutyCoverage}}=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())});"
               f"const v={json.dumps(None if coverage is None else {'coverage': coverage, 'findings': []})},week={json.dumps({'checks': False, 'fresh': fresh})};"
               "const zone='UTC',scheduleFacts=()=>{throw Error('Staff status must not read planner facts')};"
               "const data={workspace:{id:'w',validation:v}},findingsOf=new Map(),sessionNow=()=>'',absentOf=()=>new Set(),old=new Set(),WAITS=' · ',LEVEL_WORDS={must:'Must fix'};\n"
               + status_lines(source)
               + f"const s={json.dumps({'id': 's', **session})};console.log(JSON.stringify([state(s),toneOf(state(s))]));")
    assert got == [shown, tone], case


def test_a_planner_still_reads_the_rule_findings_and_staff_never_do(client_modules):
    """The same rows with a rule finding: the planner's Status keeps its words; a reader without the checks sees cover only."""
    source = (client_modules / 'planner_tools.js').read_text(encoding='utf-8')
    got = node(f"const {{coverageProjection,coverageRowsOf,coverageText,ownDutyCoverage}}=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())});"
               f"const v={json.dumps({'coverage': [FULL]})},out={{}};"
               f"const {{SESSION_STATE_LABELS}}=await import({json.dumps((client_modules / 'generated.js').as_uri())});"
               "const zone='UTC',scheduleFacts=()=>({of:()=>({troubles:[{kind:'rule'}],away:new Set()})});"
               "const data={workspace:{id:'w',validation:v}},sessionNow=()=>'',absentOf=()=>new Set(),old=new Set(),WAITS=' · ',LEVEL_WORDS={must:'Must fix'};"
               "const findingsOf=new Map([['s',[{code:'REST_GAP',severity:'error'}]]]);\n"
               "for(const checks of [true,false]){const week={checks,fresh:true};\n"
               + status_lines(source)
               + "out[checks]=state({id:'s'});}console.log(JSON.stringify(out));")
    assert got == {'true': 'Must fix', 'false': 'Covered'}
