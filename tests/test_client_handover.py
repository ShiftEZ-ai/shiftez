"""Who takes over the lead and the trainees of a person who is replaced: the compiled handover.ts in Node."""
import json
import subprocess
from pathlib import Path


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


def test_nothing_is_open_once_every_role_has_somebody(client_modules):
    assert run(client_modules, 'v.map(m.handoverOpen)', candidate(), candidate(lead=None), candidate(supervisor=None),
               {'person_id': 'new'}, {'handover': {'team_lead': {'choices': [], 'person_id': None}}}) == [False, True, True, False, False]


def test_a_lead_that_no_rule_asks_for_is_never_waited_for(client_modules):
    free = {'person_id': 'new', 'handover': {'team_lead': {'choices': [person('new'), person('here')], 'person_id': None, 'optional': True}}}
    assert run(client_modules, '[m.handoverOpen(v[0]),m.handoverCommand(v[0])]', free) == [
        False, {'team_lead_person_id': None, 'supervisors': []}]
    assert run(client_modules, 'm.handoverWords(m.handoverCommand(v[0]),id=>id,true)', free) == ['Team lead: nobody']


def test_the_change_names_every_role_and_says_it_in_words(client_modules):
    command = run(client_modules, 'm.handoverCommand(v[0])', candidate(lead='here'))
    assert command == {'team_lead_person_id': 'here', 'supervisors': [{'trainee_person_id': 'trainee', 'supervisor_person_id': 'new'}]}
    words = 'm.handoverWords(v[0],id=>id.toUpperCase(),v[1])'
    assert run(client_modules, words, command, True) == ['Team lead: HERE', 'TRAINEE: supervised by NEW']
    assert run(client_modules, words, command, False) == ['Team lead: HERE', 'TRAINEE: supervised by NEW']
    assert run(client_modules, words, {'team_lead_person_id': None, 'supervisors': [
        {'trainee_person_id': 'trainee', 'supervisor_person_id': None}]}, True) == ['Team lead: nobody', 'TRAINEE: no named supervisor']
    assert run(client_modules, words, None, True) == []
    # Another lead stayed (no word about it), or did not suffice and somebody was named.
    assert run(client_modules, words, {**command, 'team_lead_person_id': None}, False) == ['TRAINEE: supervised by NEW']


def test_a_draft_session_is_saved_without_a_word_about_a_handover():
    """The list of people is shared with the drafts; only a change to a published rota sends who takes over a role."""
    source = (Path(__file__).resolve().parents[1] / 'apps/web/src/planner_week.ts').read_text(encoding='utf-8')
    body = source[source.index('export async function assignCandidate'):source.index('export function removeAssignment')]
    assert 'handover' not in body and 'handedOver' not in body


def test_everybody_who_hears_of_the_change_is_named_once(client_modules):
    said = 'm.toldWords(v[0],id=>id.toUpperCase())'
    assert run(client_modules, said, ['new']) == 'NEW is told once it is approved.'
    assert run(client_modules, said, ['new', 'old', None, 'trainee', 'new']) == 'NEW, OLD and TRAINEE are told once it is approved.'


def test_the_choice_for_one_trainee_is_followed_by_the_others(client_modules):
    """Two trainees, one place at each supervisor: whoever is given to one leaves the other supervisor for the other one."""
    two = {'supervision': [{**person(t), 'choices': [person('aaa'), person('bbb')], 'supervisor_person_id': None} for t in ('first', 'second')],
           'pairs': [['aaa', 'bbb'], ['bbb', 'aaa']]}
    after = '(()=>{for(const [at,id] of v[1])m.chooseSupervisorOf({handover:v[0]},at,id);return v[0].supervision.map(t=>t.supervisor_person_id);})()'
    assert run(client_modules, after, two, [[0, 'aaa']]) == ['aaa', 'bbb']
    assert run(client_modules, after, two, [[0, 'bbb']]) == ['bbb', 'aaa']
    assert run(client_modules, after, two, [[1, 'bbb'], [1, 'aaa']]) == ['bbb', 'aaa']
    assert run(client_modules, after, two, [[0, 'aaa'], [0, 'bbb']]) == ['bbb', 'aaa']


def test_the_supervisor_of_a_trainee_who_comes_counts_for_those_who_stay(client_modules):
    """One place at each supervisor: whoever is chosen for the one who comes is no longer left for the one who stays."""
    card = {'status': 'ok', 'findings': [], 'supervision': {'choice_required': True, 'proposal': None, 'choices': [
                {'supervisor_person_id': s, 'display_name': s, 'proposal': {'supervisor_person_id': s}} for s in ('aaa', 'bbb')]},
            'handover': {'supervision': [{**person('stays'), 'choices': [person('aaa'), person('bbb')], 'supervisor_person_id': None}],
                         'pairs': [['aaa', 'bbb'], ['bbb', 'aaa']]}}
    changes = json.dumps((client_modules/'published_changes.js').as_uri())
    after = '''await (async()=>{const h=v[0].handover,changes=await import(''' + changes + ''');for(const [at,id] of v[1]){if(at<0)changes.withSupervisor(v[0],id);else m.chooseSupervisorOf(v[0],at,id);}
      return [h.supervision[0].supervisor_person_id,v[0].supervision.proposal?.supervisor_person_id??null];})()'''
    assert run(client_modules, after, card, [[-1, 'aaa']]) == ['bbb', 'aaa']
    assert run(client_modules, after, card, [[0, 'aaa'], [-1, 'aaa']]) == ['bbb', 'aaa']
    assert run(client_modules, after, card, [[0, 'aaa'], [-1, 'bbb']]) == ['aaa', 'bbb']
    # The other way round: the one who comes is asked about again, and never named silently.
    assert run(client_modules, after, card, [[-1, 'aaa'], [0, 'aaa']]) == ['aaa', None]
    assert run(client_modules, after, card, [[-1, 'aaa'], [0, 'aaa'], [-1, 'bbb']]) == ['aaa', 'bbb']


def test_a_choice_that_no_longer_fits_is_asked_for_again(client_modules):
    three = {'supervision': [{**person(t), 'choices': [person(s) for s in 'abc'], 'supervisor_person_id': None} for t in ('one', 'two', 'three')],
             'pairs': [list(p) for p in ('abc', 'acb', 'bac', 'bca', 'cab', 'cba')]}
    after = '(()=>{for(const [at,id] of v[1])m.chooseSupervisorOf({handover:v[0]},at,id);return [v[0].supervision.map(t=>t.supervisor_person_id),m.handoverOpen({handover:v[0]})];})()'
    assert run(client_modules, after, three, [[0, 'a']]) == [['a', None, None], True]
    assert run(client_modules, after, three, [[0, 'a'], [1, 'b']]) == [['a', 'b', 'c'], False]
    assert run(client_modules, after, three, [[0, 'a'], [1, 'b'], [0, 'b']])[0][0] == 'b'
    assert run(client_modules, after, {**three, 'pairs': None}, [[0, 'a'], [1, 'a']]) == [['a', 'a', None], True]


def test_a_role_that_somebody_takes_can_only_go_to_somebody_else(client_modules):
    """Before the choice the field asks for one; afterwards it has no empty entry, which would change nothing."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('handover.js');
const two=[{person_id:'a',display_name:'Anna'},{person_id:'b',display_name:'Ben'}];
const offered=lead=>[...m.handoverFields({handover:{team_lead:{choices:two,person_id:lead},supervision:[
  {person_id:'t',display_name:'Trainee',choices:two,supervisor_person_id:lead}]}},()=>{}).querySelectorAll('select')]
  .map(s=>[...s.querySelectorAll('option')].map(o=>o.textContent));
assert.deepEqual(offered(null),[['Choose…','Anna','Ben'],['Choose…','Anna','Ben']]);
assert.deepEqual(offered('a'),[['Anna','Ben'],['Anna','Ben']]);
""")
