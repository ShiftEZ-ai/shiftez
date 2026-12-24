"""Ranked fair turns (issue 3851): both editors and review word the turn period and history with the server's own
arithmetic (packages/domain/fairness.turn_periods and turn_history), on the Design fixture week (the real compiled
balance_goal.ts in Node)."""
import json
import subprocess

from .test_client_autoschedule_live import GLOBALS


def test_turn_period_and_history_resolve_like_the_server_on_the_design_fixture(client_modules):
    goal = (client_modules / 'balance_goal.js').as_uri()
    week = {'turn_period': 'week', 'history_length': 28, 'history_unit': 'days'}
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        f"const g=await import({json.dumps(goal)});const W={json.dumps(week)};"
        "const words=(rule,day,start,rota)=>{const r=g.turnRanges(rule,day,start,rota);return r?g.turnRangeWords(r):null;};"
        "console.log(JSON.stringify({"
        # Monday 12 October 2026 and a midweek day of the same week, weeks starting on Monday.
        "monday:words(W,'2026-10-12',0),midweek:words(W,'2026-10-14',0),"
        # A Sunday week start moves the period; no history says None; months clamp like the server.
        "sunday:words(W,'2026-10-14',6),none:words({...W,history_length:0,history_unit:null},'2026-10-14',0),"
        "month:words({turn_period:'month',history_length:1,history_unit:'months'},'2026-03-31',0),"
        "rota:words({turn_period:'rota',history_length:2,history_unit:'weeks'},'2026-10-14',0,{first:'2026-10-14',end:'2026-10-28'}),"
        "unknownRota:words({turn_period:'rota',history_length:0},'2026-10-14',0),"
        "setting:g.turnSettingWords(W),noHistory:g.turnSettingWords({turn_period:'month',history_length:0}),"
        "}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {
        'monday': ['Turn period · 12–18 October', 'History · 14 September–11 October'],
        'midweek': ['Turn period · 12–18 October', 'History · 14 September–11 October'],
        'sunday': ['Turn period · 11–17 October', 'History · 13 September–10 October'],
        'none': ['Turn period · 12–18 October', 'History · None'],
        'month': ['Turn period · 1–31 March', 'History · 1–28 February'],
        'rota': ['Turn period · 14–27 October', 'History · 30 September–13 October'],
        'unknownRota': None,
        'setting': 'Each week, with 28 days of history before it',
        'noHistory': 'Each calendar month, with no history',
    }


def test_a_catalogue_line_keeps_the_rules_turn_period_and_history_until_it_takes_its_own(client_modules):
    """Issue 3851: a line that inherits monthly turns with 28 days of history shows the rule's, and Keep writes nothing
    for them (it still inherits); only an own value is written, and an own value given up is removed (the real
    compiled rule_catalogue.ts in Node)."""
    from .test_client_proration_settings import _run
    monthly = {'turn_period': 'month', 'history_length': 28, 'history_unit': 'days'}
    weekly = {'turn_period': 'week', 'history_length': 0}
    got = _run(client_modules, "(()=>{const keys=rc.TURN_KEYS;const save=(keep,value,now)=>keys.map(k=>{const v=rc.turnValue(keep,value,now,k);return v===undefined?'absent':v;});"
               "const inherits=rc.lineTurns({},p.monthly),own=rc.lineTurns(p.weekly,p.monthly),rule=rc.lineTurns({},undefined);"
               "return {inherits,own,rule,kept:save(true,p.monthly,{}),taken:save(false,p.weekly,{}),"
               "givenUp:save(true,p.monthly,p.weekly),cleared:save(false,{turn_period:'week',history_length:0},p.monthly)};})()",
               {'monthly': monthly, 'weekly': weekly})
    assert got['inherits'] == {'own': False, 'shown': monthly}
    assert got['own'] == {'own': True, 'shown': weekly} and got['rule'] == {'own': False, 'shown': {}}
    assert got['kept'] == ['absent'] * 3  # nothing written: the line keeps inheriting
    assert got['taken'] == ['week', 0, 'absent'] and got['givenUp'] == ['absent'] * 3
    assert got['cleared'] == ['week', 0, None]  # an own history unit given up with No history is cleared (null)


def test_a_refused_ranked_apply_says_its_own_reason(client_modules):
    """Apply replaces a refusal with general guidance only when a record is unavailable: a changed proposal, stale
    evidence and the switched-off order each keep the server's words, which say what to do next."""
    from tests.test_client_read_recovery import run as run_client
    run_client(client_modules, r"""
for(const code of ['PROPOSAL_CHANGED','PROPOSAL_REVIEW_REQUIRED','EVIDENCE_STALE','RANKED_TURNS_READ_ONLY']){
  const refused=new api.ApiError(code,'Synthetic reason for '+code,409);
  assert.equal(api.sessionRefusal(refused,'generation.apply',{}),refused,code);
}
const missing=api.sessionRefusal(new api.ApiError('NOT_FOUND','Private record',404),'generation.apply',{});
assert.ok(missing instanceof api.UnavailableChange);
""")


def test_stage_names_say_what_the_ranked_stages_do():
    from packages.domain.fill_priority import stage_label
    assert stage_label('turn_volume:weighted') == 'places kept for ranked fair turns, schedule score'
    assert stage_label('ranked_tier:2') == 'ranked fair turns, tier 2'
    assert stage_label('ranked_turns:1:3') == 'ranked fair turns, fewest turns in tier 1 turn 3'


def test_a_run_blocked_by_the_switched_off_order_names_the_rule_as_the_way_out(client_modules):
    from tests.test_client_read_recovery import run as run_client
    run_client(client_modules, r"""
const findings=await mod('findings.js');
const shown=findings.runError('RANKED_TURNS_READ_ONLY');
assert.equal(shown.action,'rules');assert.match(shown.body,/Retire it in Rules, then use Refresh draft baseline/);
assert.match(findings.jobErrorWords('RANKED_TURNS_READ_ONLY'),/retire the rule/);
""")
