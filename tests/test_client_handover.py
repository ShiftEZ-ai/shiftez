"""Who takes over the lead and the trainees of a person who is replaced: the compiled handover.ts in Node."""
import json
import subprocess


def run(client_modules, body, *values):
    script = f"const m=await import({json.dumps((client_modules/'handover.js').as_uri())});const v=JSON.parse(process.argv[1]);console.log(JSON.stringify({body}));"
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(values)], capture_output=True, text=True,
                         check=True, timeout=15)
    return json.loads(out.stdout)


def person(ident):
    return {'person_id': ident, 'display_name': ident.upper()}


def candidate(lead='new', supervisor='new'):
    return {'person_id': 'new', 'handover': {
        'team_lead': {'choices': [person('new'), person('here')], 'person_id': lead},
        'supervision': [{**person('trainee'), 'choices': [person('new'), person('here')], 'supervisor_person_id': supervisor}]}}


SEATS = [{'person_id': 'new', 'team_lead': False, 'supervisor_person_id': None},
         {'person_id': 'here', 'team_lead': False, 'supervisor_person_id': None},
         {'person_id': 'trainee', 'team_lead': False, 'supervisor_person_id': 'old'},
         {'person_id': 'other', 'team_lead': False, 'supervisor_person_id': 'here'}]


def test_nothing_is_open_once_every_role_has_somebody(client_modules):
    assert run(client_modules, 'v.map(m.handoverOpen)', candidate(), candidate(lead=None), candidate(supervisor=None),
               {'person_id': 'new'}, {'handover': {'team_lead': {'choices': [], 'person_id': None}}}) == [False, True, True, False, False]


def test_the_roles_go_where_they_were_given_and_nobody_else_changes(client_modules):
    after = run(client_modules, 'm.handedOver(v[0],v[1])', SEATS, candidate(lead='here'))
    assert {p['person_id']: (p['team_lead'], p['supervisor_person_id']) for p in after} == {
        'new': (False, None), 'here': (True, None), 'trainee': (False, 'new'), 'other': (False, 'here')}
    assert run(client_modules, 'm.handedOver(v[0],v[1])', SEATS, {'person_id': 'new'}) == SEATS


def test_the_change_names_every_role_and_says_it_in_words(client_modules):
    command = run(client_modules, 'm.handoverCommand(v[0])', candidate(lead='here'))
    assert command == {'team_lead_person_id': 'here', 'supervisors': [{'trainee_person_id': 'trainee', 'supervisor_person_id': 'new'}]}
    words = 'm.handoverWords(v[0],id=>id.toUpperCase(),v[1])'
    assert run(client_modules, words, command, True) == ['Team lead: HERE', 'TRAINEE: supervised by NEW']
    assert run(client_modules, words, command, False) == ['TRAINEE: supervised by NEW']
    assert run(client_modules, words, {'team_lead_person_id': None, 'supervisors': [
        {'trainee_person_id': 'trainee', 'supervisor_person_id': None}]}, True) == ['Team lead: nobody', 'TRAINEE: no named supervisor']
    assert run(client_modules, words, None, True) == []


def test_another_choice_is_not_another_answer_but_other_people_are(client_modules):
    fewer = candidate()
    fewer['handover']['team_lead']['choices'].pop()
    assert run(client_modules, '[m.sameHandover(v[0],v[1]),m.sameHandover(v[0],v[2]),m.sameHandover(v[0],v[3])]',
               candidate(), candidate(lead='here'), fewer, {'person_id': 'new'}) == [True, False, False]
