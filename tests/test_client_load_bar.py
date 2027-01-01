"""What a person works, as a number and against its target: one source for the app and the exported page (load_bar.ts)."""
import json

from .test_client_ready_views import node


def test_the_number_says_what_is_asked_and_never_invents_a_target(client_modules):
    got = node(client_modules, 'load_bar.js', """const x=(have,target)=>({name:'Hours',unit:'h',have,parts:[],...(target?{target}:{})}),say=l=>['of','total','left'].map(k=>m.loadText(l,k));
      console.log(JSON.stringify([say(x(32)),say(x(32,{amount:40,over:false})),say(x(44.25,{amount:40,over:true})),say(x(40,{amount:40,over:false})),
        m.loadWords(x(32,{amount:40,over:false,period:'1–30 Apr',note:'Reduced from 48'}))]));""")
    assert got == [['32 h', '32 h', '32 h'], ['32 / 40 h', '32 h', '8 h left'], ['44.3 / 40 h', '44.3 h', '4.3 h over'], ['40 / 40 h', '40 h', '0 h left'],
                   'Hours: 32 h of 40 · 8 h left · 1–30 Apr · Reduced from 48']


def test_a_lowered_target_says_by_how_many_days_and_never_why(client_modules):
    days = {'configured_amount': 48, 'amount': 36, 'working_days': 18, 'full_working_days': 24}
    why = {'excluded_dates': [{'date': '2026-12-07', 'reason': 'leave'}]}
    rows = [{'amount': 36, 'proration': {**days, **why}}, {'amount': 36, 'proration': {**days, 'counted_days': 10}}, {'amount': 30, 'proration': days},
            {'amount': 48, 'proration': {**days, 'amount': 48}}, {'amount': 48}, {'amount': 160, 'target_calculation': {'default_amount': 40, 'reference_days': 5, 'department_days': 20, 'calculated_amount': 160}}]
    got = node(client_modules, 'load_bar.js', f'console.log(JSON.stringify({json.dumps(rows)}.map(m.targetNote)));')
    assert got == [{'full': 48, 'note': 'Reduced from 48 · 18 of 24 days'}, {'full': 48, 'note': 'Reduced from 48'}, {}, {}, {}, {'note': '40 per 5 days · 20 days'}]
