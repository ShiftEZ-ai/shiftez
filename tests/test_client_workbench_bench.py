"""The people panel's order and words (the real compiled wb_bench.ts in Node): who fits first, then who would add a
warning, then who a rule stops, each with the server's own reason."""
import json
import subprocess


def run(client_modules, expr, value):
    script = (f"const m=await import({json.dumps((client_modules / 'wb_bench.js').as_uri())});"
              f"const v=JSON.parse(process.argv[1]);console.log(JSON.stringify({expr}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(value)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_order_keeps_the_servers_within_each_answer(client_modules):
    people = [{'person_id': p, 'status': s} for p, s in
              (('a', 'blocked'), ('b', 'ok'), ('c', 'warn'), ('d', 'ok'), ('e', 'blocked'))]
    ids = "(({fits,warned,stopped})=>[fits,warned,stopped].map(l=>l.map(c=>c.person_id)))(m.benchOrder(v))"
    assert run(client_modules, ids, people) == [['b', 'd'], ['c'], ['a', 'e']]


def test_someone_who_fits_says_their_rest(client_modules):
    line = 'v.map(m.candidateLine)'
    assert run(client_modules, line, [
        {'status': 'ok', 'rest_before_hours': None}, {'status': 'ok', 'rest_before_hours': 20.2},
        {'status': 'ok', 'rest_before_hours': 96, 'can_lead': True},
    ]) == ['No earlier duty', 'Rested 20 h', 'Off 4 days before · Can lead']


def test_someone_a_rule_stops_always_says_why(client_modules):
    words = run(client_modules, 'v.map(m.candidateLine)', [
        {'status': 'blocked', 'findings': [{'code': 'REST', 'message': 'Needs 11 hours of rest'}]},
        {'status': 'blocked', 'findings': []},
    ])
    assert words[0] and words[0] != words[1]
    assert words[1] == 'Would break a rule'


def test_a_stand_in_leaves_the_lead_and_the_trainees_to_choose(client_modules):
    script = (f"const m=await import({json.dumps((client_modules / 'wb_cover.js').as_uri())});"
              "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(s=>m.leftToChoose(s,'away'))));")
    sessions = [
        {'participants': [{'person_id': 'away'}, {'person_id': 'b'}]},
        {'participants': [{'person_id': 'away', 'team_lead': True}, {'person_id': 'b'}]},
        {'participants': [{'person_id': 'away', 'team_lead': True}, {'person_id': 'b', 'team_lead': True}]},
        {'participants': [{'person_id': 'away'}, {'person_id': 'b', 'supervisor_person_id': 'away'}]},
    ]
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(sessions)],
                         capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == [[], ['a team lead'], [], ['a supervisor']]
