"""#4620: a rest or overlap finding about a duty of another rota says which rota, day and time. Real compiled client in Node."""
from tests.test_client_read_recovery import run


def test_a_finding_names_the_duty_of_the_other_rota(client_modules):
    run(client_modules, r"""
const {findingNumbers}=await mod('findings.js');
const zone=dom.departmentTimeZone(),start='2026-10-10T18:00:00+00:00',end='2026-10-11T06:00:00+00:00';
const other={rota:'Rota A',workspace_id:'w1',start,end};
const words=`other duty in Rota A, ${dom.formatDay(start,zone)} ${dom.formatTime(start,zone)}–${dom.formatTime(end,zone)}`;
const rest={code:'MIN_REST',detail:{required_hours:11,actual_hours:10}};
assert.equal(findingNumbers(rest),'10 h rest (needs 11 h)');
assert.equal(findingNumbers({...rest,detail:{...rest.detail,other_duty:other}}),'10 h rest (needs 11 h) · '+words);
assert.equal(findingNumbers({code:'TIME_OVERLAP',detail:{other_duty:other}}),words);
""")
