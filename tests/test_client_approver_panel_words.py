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


@pytest.mark.parametrize('entry,was,now,said', [
    ('days_in_a_row', '{who:PEOPLE("A"),numbers:MOST(3),starts_on:"2027-03-01",ends_on:"2027-03-15"}', '{who:PEOPLE("A"),numbers:MOST(4),starts_on:"2027-03-01",ends_on:"2027-03-15"}',
     'A · all clinics · 1 Mar 2027 → 14 Mar 2027 · Mandatory'),
    ('days_in_a_row', '{numbers:MOST(3),weekdays:[0,1]}', '{numbers:MOST(4),weekdays:[0,1]}', 'Everyone · all clinics · Mon, Tue · Mandatory'),
    # Said whole: both numbers in full, a night that counts on both days, no number, and a new line.
    ('days_in_a_row', '{numbers:MOST(1)}', '{numbers:MOST(2)}', None),
    ('workload_limit', '{numbers:MOST(8),measure:"scheduled_hours",period:{kind:"day"}}', '{numbers:MOST(9),measure:"scheduled_hours",period:{kind:"day"}}', None),
    ('days_in_a_row', '{numbers:MOST(3)}', '{numbers:MOST(3),weekdays:[0]}', None),
    ('days_in_a_row', None, '{numbers:MOST(3)}', None),
], ids=['a person and dates', 'two days', 'a plural', 'a night', 'the number stays', 'a new line'])
def test_beside_the_number_nothing_the_line_says_drops_out(client_modules, entry, was, now, said):
    """The short line stands only where number, who, where, when and strength are all the sentence holds."""
    run(client_modules, r"""
const {besideNumber}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const PEOPLE=x=>({match:'all',conditions:[{field:'person_ids',op:'any',values:[...x]}]}),MOST=n=>({max:{value:n,level:'mandatory'}}),was=WAS;
const e={...RULE_CATALOGUE_V2.find(x=>x.id==='ENTRY'),rule:null,proposed:null},names={label:(_,v)=>String(v),tag:()=>undefined};
assert.equal(besideNumber(e,{kind:was?'changed':'added',line:{id:'l1',...NOW},was:was?{id:'l1',...was}:undefined},names,{}),SAID);
""".replace('ENTRY', entry).replace('SAID', repr(said) if said else 'null').replace('WAS', was or 'null').replace('NOW', now))
