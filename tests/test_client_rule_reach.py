"""A rule told outside the catalogue says who, where and when it applies beside its sentence: a limit for one person must
never read as a limit for everyone. Runs the compiled web module in Node (no browser)."""
import pytest

from tests.test_client_zero_max_ban_wording import _run_node

SCOPE = """
  const names={p1:'Staff One',p2:'Staff Two',p3:'Staff Three',s1:'Clinic A',t1:'Day duty',c1:'Senior'},name=(_,id)=>names[id]||id;
  const any=(field,...values)=>({field,op:'any',values}),all=(...conditions)=>({conditions:{match:'all',conditions}});
  const cap={kind:'max_duties',maximum:5,window:'week'},say=(scope,more={},rule=cap)=>view.reachShort({rule,scope,per_person:[],...more},name);
  console.log(JSON.stringify(EXPR));
"""


@pytest.mark.parametrize('expr,said', [
    ("say({})", ''),
    ("say(all(any('person_ids','p1')))", 'Staff One'),
    ("say(all(any('person_ids','p1','p2','p3')))", 'Staff One, Staff Two +1'),
    ("say({...all(any('person_ids','p1'),any('service_ids','s1')),weekdays:[0,1],start_time:'08:00',end_time:'16:00'})", 'Staff One · Clinic A · Mon, Tue · 08:00–16:00'),
    # Its sentence already names the clinic.
    ("say(all(any('service_ids','s1')),{},{kind:'minimum_cover',minimum:2})", ''),
    # Lines with their own numbers: the number in the sentence is not everyone's.
    ("say({},{per_person:[{person_id:'p1',amount:3}]})", 'with 1 line of its own (≤ 3–5)'),
    ("say({},{listed_only:true,per_person:[{person_id:'p1',amount:3},{person_id:'p2',amount:4}]})", 'only its 2 lines (≤ 3–4)'),
])
def test_a_rule_says_who_and_where_it_applies(client_modules, expr, said):
    assert _run_node(client_modules, SCOPE.replace('EXPR', expr)) == said


def test_conditions_that_are_not_plain_lists_are_read_in_full(client_modules):
    said = _run_node(client_modules, SCOPE.replace('EXPR', "say(all({field:'category_ids',op:'none',values:['c1']},any('service_ids','s1')))"))
    assert 'Senior' in said and 'Clinic A' in said, said
