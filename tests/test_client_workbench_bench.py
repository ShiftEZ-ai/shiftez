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
    line = 'v.map(c=>m.candidateLine(c))'
    assert run(client_modules, line, [
        {'status': 'ok', 'rest_before_hours': None}, {'status': 'ok', 'rest_before_hours': 20.2},
        {'status': 'ok', 'rest_before_hours': 96, 'can_lead': True},
    ]) == ['No earlier duty', 'Rested 20 h', 'Off 4 days before · Can lead']


def test_someone_a_rule_stops_always_says_why(client_modules):
    words = run(client_modules, 'v.map(c=>m.candidateLine(c))', [
        {'status': 'blocked', 'findings': [{'code': 'REST', 'message': 'Needs 11 hours of rest'}]},
        {'status': 'blocked', 'findings': []},
    ])
    assert words[0] and words[0] != words[1]
    assert words[1] == 'Would break a rule'


def test_a_missing_team_lead_puts_those_who_can_lead_first(client_modules):
    people = [{'person_id': 'a', 'status': 'ok'}, {'person_id': 'b', 'status': 'ok', 'can_lead': True},
              {'person_id': 'c', 'status': 'ok', 'can_lead': True}, {'person_id': 'd', 'status': 'blocked', 'can_lead': True}]
    ids = "(({fits,stopped})=>[fits,stopped].map(l=>l.map(c=>c.person_id)))(m.benchOrder(v,true))"
    assert run(client_modules, ids, people) == [['b', 'c', 'a'], ['d']]


def test_the_plan_says_what_the_stand_in_takes_over_and_what_is_left(client_modules):
    script = (f"const m=await import({json.dumps((client_modules / 'findings.js').as_uri())});"
              "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(r=>[m.leftToChoose(r),m.takesOver(r)])));")
    rows = [{}, {'team_lead': True, 'trainee_ids': ['a', 'b']}, {'trainee_ids': ['a']}, {'left': ['team_lead']},
            {'left': ['team_lead', 'trainee_ids']}]
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(rows)],
                         capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == [
        [[], ''], [[], 'leads the team · supervises 2 trainees'], [[], 'supervises 1 trainee'],
        [['the team lead'], 'nobody free can be the team lead'],
        [['the team lead', 'the supervisor'], 'nobody free can be the team lead or the supervisor']]


PAIR = {'proposal': {'supervisor_person_id': 's'}, 'choices': [{'supervisor_person_id': 's', 'display_name': 'Dr Sample'}]}


def test_a_short_break_the_supervisor_and_an_open_gap_are_said(client_modules):
    people = [{'status': 'ok', 'rest_before_hours': 9.2, 'fills': True},
              {'status': 'ok', 'rest_before_hours': 11, 'fills': False, 'supervision': PAIR},
              {'status': 'warn', 'findings': [{'code': 'X', 'message': 'Fourth night'}], 'supervision': PAIR}]
    assert run(client_modules, 'v.map(c=>m.candidateLine(c,true))', people) == [
        'Rested 9 h (short)', 'Rested 11 h · With Dr Sample · Does not close the gap alone', 'Fourth night · With Dr Sample']
    # Where nobody closes it alone the row does not repeat it.
    assert run(client_modules, 'm.candidateLine(v)', people[1]) == 'Rested 11 h · With Dr Sample'


def test_the_button_that_chooses_says_the_hours_and_the_short_break(client_modules):
    person = {'status': 'ok', 'rest_before_hours': 9, 'week_hours': 30, 'rota_hours': 120, 'fills': False}
    tip = run(client_modules, 'm.candidateTip(v,true)', person)
    assert tip.startswith('Rested 9 h · 30 h this week · 120 h this rota · Does not close the gap alone · Short break')
    assert 'gap' not in run(client_modules, 'm.candidateTip(v)', person)


def test_a_full_day_is_quiet_and_one_over_says_so(client_modules):
    script = ("globalThis.Node=class{};globalThis.document={createElement:t=>({t,a:{},c:[],setAttribute(k,v){this.a[k]=v},append(...x){this.c.push(...x)}}),createTextNode:x=>x};"
              f"const m=await import({json.dumps((client_modules / 'wb_grid.js').as_uri())});"
              "const o=(state,have)=>m.summaryNodes({shut:false,sessions:[],have,need:4,state,note:state})[0];"
              "console.log(JSON.stringify([o('ok',4),o('short',3),o('over',5)].map(n=>n.c.join(''))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ['4/4', '3/4 short', '5/4 over']
