"""What the approver's panel says of a changed line: the old value beside the new one (rule_catalogue.ts wasNow)."""
import pytest

from .test_client_read_recovery import run


@pytest.mark.parametrize('was,now,said', [
    ('{numbers:{max:{value:3,level:"mandatory"}}}', '{numbers:{max:{value:4,level:"mandatory"}}}',
     ['Was at most 3 days in a row, now at most 4 days in a row|at most 3 → 4 days in a row']),
    # More than the number differs: both are said in full.
    ('{numbers:{max:{value:1,level:"mandatory"}}}', '{numbers:{max:{value:2,level:"mandatory"}}}',
     ['Was at most 1 day in a row, now at most 2 days in a row|at most 1 day in a row → at most 2 days in a row']),
    ('{numbers:{max:{value:3,level:"mandatory"}}}', '{numbers:{max:{value:3,level:"mandatory"}},weekdays:[0,1]}',
     ['Days: |Was Sun–Sat, now Mon, Tue|Sun–Sat → Mon, Tue']),
    ('{numbers:{max:{value:3,level:"mandatory"}},note:"a"}', '{numbers:{max:{value:3,level:"mandatory"}},note:"b"}',
     ['Only its note or its settings change']),
    # Only the fifth person changes: a shortened list would say the same on both sides.
    ('{who:PEOPLE("ABCDE"),numbers:{max:{value:3,level:"mandatory"}}}', '{who:PEOPLE("ABCDF"),numbers:{max:{value:3,level:"mandatory"}}}',
     ['Who: |Was A, B, C, D, E, now A, B, C, D, F|A, B, C, D, E → A, B, C, D, F']),
    ('{numbers:{max:{value:3,level:"medium"}}}', '{numbers:{max:{value:4,level:"mandatory"}}}',
     ['Was at most 3 days in a row, now at most 4 days in a row|at most 3 → 4 days in a row',
      'Strength: |Was advisory · medium, now mandatory|advisory · medium → mandatory']),
], ids=['one number', 'a plural', 'the days', 'its note', 'the fifth person', 'number and strength'])
def test_the_panel_says_what_a_changed_line_said_before(client_modules, was, now, said):
    run(client_modules, r"""
const {wasNow}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const e={...RULE_CATALOGUE_V2.find(x=>x.id==='days_in_a_row'),rule:null,proposed:null},names={label:(_,v)=>String(v),tag:()=>undefined};
const PEOPLE=x=>({match:'all',conditions:[{field:'person_ids',op:'any',values:[...x]}]});
const line=x=>({id:'l1',...x}),words=(was,now)=>wasNow(e,{kind:'changed',line:line(now),was:line(was)},names,{}).map(p=>p.children.length?p.children.map(c=>c.textContent).join('|'):p.textContent);
assert.deepEqual(words(WAS,NOW),SAID);
assert.deepEqual(wasNow(e,{kind:'added',line:line(NOW)},names,{}),[],'a new line has nothing before it');
""".replace('SAID', repr(said)).replace('WAS', was).replace('NOW', now))
