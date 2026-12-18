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
