"""The new Rules page says above its list that older rules wait for "Simplify rules", to those who may propose it, until it
is proposed, and why when it cannot be done yet. The compiled client in Node draws what the API answered."""
import pytest

from .test_browser_rule_catalogue import flag
from .test_client_rule_proposals import screen  # noqa: F401

PLAN, MANY = '/api/rules/catalogue/migration?version=2', '/api/rules/catalogue/conversions'
LINE = r"""
const {simplifyButton}=await mod('rule_simplify.js');ctx.me.catalogue_version=given.version;const asked=[],answer=globalThis.fetch;
globalThis.fetch=async(path,options)=>{asked.push(path);if(given.unread&&path.includes('migration'))return new Response('{}',{status:503,headers:{'content-type':'application/json'}});return answer(path,options);};
const b=simplifyButton(ctx,async()=>{}),line=b?.line()||null;if(line)main.append(line);await settle();
const says=()=>line&&!line.hidden?line.textContent:null;
"""
SAYS = LINE + "done({says:says(),reads:asked.filter(p=>p.includes('migration'))});"
WORDS = 'Older rules: Simplify rules…'


def older(h):
    flag(h, legacy=False)
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    h.policy({'kind': 'min_rest', 'hours': 11})


def reads(h):
    return {'/migration': h.get('coordinator', PLAN), MANY: h.get('coordinator', MANY + '?include_history=true')}


def test_it_is_said_until_the_move_is_proposed_and_names_what_stops_it(screen, h):  # noqa: F811
    older(h)
    assert h.get('coordinator', '/api/me')['catalogue_version'] == 1
    assert screen(SAYS, 'coordinator', version=1, reads=reads(h))['says'] == WORDS
    waiting = h.command('coordinator', 'policy.create', {'name': 'Waiting rule', 'owner': 'Department', 'source': 'Synthetic', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, 'scope': {}, 'severity': 'mandatory', 'exception_allowed': False}})['record']
    assert screen(SAYS, 'coordinator', version=1, reads=reads(h))['says'] == WORDS + ' Not possible yet: rule changes are waiting for approval'
    h.command('approver', 'policy.decline', {'reason': 'Synthetic'}, waiting['id'], waiting['revision'])
    plan = h.get('coordinator', PLAN + '&proof=true')
    h.command('coordinator', 'rule.migrate_to_catalogue', {'version': 2, 'plan_hash': plan['plan_hash'], 'reason': 'Synthetic complete proposal'})
    assert screen(SAYS, 'coordinator', version=1, reads=reads(h))['says'] is None


MOVES, NONE = {'bindings': [{'source_policy_id': 'a'}], 'blocked': []}, {'records': []}


@pytest.mark.parametrize('role,version,said', [('coordinator', 1, WORDS), ('admin', 1, WORDS), ('approver', 1, None), ('auditor', 1, None),
                                               ('programme_lead', 1, None), ('staff', 1, None), ('coordinator', 2, None)])
def test_only_those_who_may_propose_it_are_told(screen, role, version, said):  # noqa: F811
    got = screen(SAYS, role, version=version, reads={'/migration': MOVES, MANY: NONE})
    assert got['says'] == said and bool(got['reads']) == bool(said), got  # nobody else's page asks for the plan


def test_it_names_the_first_of_several_reasons_and_an_unread_one_never_hides_it(screen):  # noqa: F811
    stops = [{'kind': 'max_hours', 'name': 'Night hours', 'reason': 'Not in the catalogue yet: its settings cannot be read'}, {'kind': 'proposal'}]
    got = screen(SAYS, 'coordinator', version=1, reads={'/migration': {'bindings': [], 'blocked': stops}, MANY: NONE})
    assert got['says'] == WORDS + ' Not possible yet: Night hours: its settings cannot be read, and 1 more'
    assert screen(SAYS, 'coordinator', version=1, unread=True, reads={MANY: NONE})['says'] == WORDS
    assert screen(SAYS, 'coordinator', version=1, reads={'/migration': {'bindings': [], 'blocked': []}, MANY: NONE})['says'] is None


def test_it_waits_while_changes_are_drafted_and_opens_the_same_panel(screen):  # noqa: F811
    got = screen(LINE + r"""
b.drafting(true);const drafting=says();b.drafting(false);const again=says();
await press(line,'Simplify rules…');done({drafting,again,panel:!!document.querySelector('.rs-panel')});
""", 'coordinator', version=1, reads={'/migration': MOVES, MANY: NONE})
    assert got == {'drafting': None, 'again': WORDS, 'panel': True}
