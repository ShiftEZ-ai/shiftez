"""#4798: a rest, next-day or overlap finding about a duty of another rota names it, its times and that rota's days. Real compiled client in Node."""
from tests.test_client_read_recovery import run


def test_a_finding_names_the_duty_of_the_other_rota(client_modules):
    run(client_modules, r"""
const {findingNumbers}=await mod('findings.js');
const zone=dom.departmentTimeZone(),start='2026-10-10T18:00:00+00:00',end='2026-10-11T06:00:00+00:00';
const other={rota:'Rota A',workspace_id:'w1',duty:'Night',starts_on:'2026-10-04',ends_on:'2026-10-11',start,end};
const words=`with Night, ${dom.formatDay(start,zone)} ${dom.formatTime(start,zone)}–${dom.formatTime(end,zone)}, in Rota A (4–10 Oct 2026)`;
const rest={code:'MIN_REST',detail:{required_hours:11,actual_hours:10}};
assert.equal(findingNumbers(rest),'10 h rest (needs 11 h)');
assert.equal(findingNumbers({...rest,detail:{...rest.detail,other_duty:other}}),'10 h rest (needs 11 h) · '+words);
assert.equal(findingNumbers({code:'FORBIDDEN_TRANSITION',detail:{from_shift_id:'a',to_shift_id:'b',other_duty:other}}),words);
assert.equal(findingNumbers({code:'TIME_OVERLAP',detail:{other_duty:other}}),words);
""")
