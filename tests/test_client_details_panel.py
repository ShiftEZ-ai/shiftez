"""The details panel's address and what it counts (details.ts, details_records.ts), from the compiled client in Node."""
import json
import subprocess


def run(client_modules, body, data=None):
    urls = {n: (client_modules / f'{n}.js').as_uri() for n in ('details', 'details_records')}
    script = (f"const i=JSON.parse(process.argv[1]),d=await import({json.dumps(urls['details'])}),r=await import({json.dumps(urls['details_records'])});"
              f"console.log(JSON.stringify(({body})??null));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_an_address_names_one_thing_and_keeps_the_rest_of_the_page(client_modules):
    assert run(client_modules, "['clinic:c1','day:2026-10-05:away','nonsense:x','toString:x','clinic:',null].map(d.parseDetails)") == [
        {'kind': 'clinic', 'id': 'c1'}, {'kind': 'day', 'id': '2026-10-05', 'tab': 'away'}, None, None, None, None]
    link = run(client_modules, "d.detailsLink({kind:'clinic',id:'c1',tab:'people'},'https://rota.test/#schedule/week/2026-10-05?edit=w1')")
    assert link == 'https://rota.test/#schedule/week/2026-10-05?edit=w1&details=clinic%3Ac1%3Apeople'


def source():
    person = lambda p: {'id': 'a-' + p, 'person_id': p}
    return {'ctx': {'me': {'organisation': {'timezone': 'UTC', 'week_start': 0}}, 'catalogues': {
        'services': [{'id': 'c1'}, {'id': 'c2'}], 'locations': [{'id': 'site'}, {'id': 'room', 'parent_id': 'site'}, {'id': 'other'}],
        'eligibilities': [{'service_id': 'c1', 'person_id': 'p3', 'starts_on': '2020-01-01'}, {'service_id': 'c1', 'person_id': 'p4', 'starts_on': '2020-01-01', 'ends_on': '2020-02-01'}],
        'tag_members': [{'tag_id': 't1', 'kind': 'people', 'member_id': 'p2'}]}},
        'from': '2026-10-04', 'to': '2026-10-10', 'shifts': [
            {'id': 's2', 'start': '2026-10-06T08:00:00Z', 'service_ids': ['c1'], 'location_id': 'room', 'participants': [person('p2')]},
            {'id': 's1', 'start': '2026-10-05T08:00:00Z', 'service_ids': ['c1', 'c2'], 'location_id': 'other', 'participants': [person('p1'), person('p2')]}]}


def test_sessions_and_people_of_a_record(client_modules):
    facts = lambda kind, id: run(client_modules, f"(f=>({{s:f.sessions.map(x=>x.id),p:f.people.map(x=>x.id+x.n).sort()}}))(r.recordFacts(i,'{kind}','{id}'))", source())
    # In time order; who may work there now (p3), never someone whose dates have ended (p4), and who does.
    assert facts('clinic', 'c1') == {'s': ['s1', 's2'], 'p': ['p11', 'p22', 'p30']}
    # A place counts everything inside it.
    assert facts('place', 'site') == {'s': ['s2'], 'p': ['p21']}
    # A tag of people: their sessions, and only its members.
    assert facts('tag', 't1') == {'s': ['s1', 's2'], 'p': ['p22']}


def test_who_a_person_works_with_and_who_supervises_whom(client_modules):
    data = source()
    data['shifts'][1]['participants'][0]['supervisor_person_id'] = 'p2'
    data['shifts'].append({**data['shifts'][1], 'id': 's3', 'cancelled': True})  # a closed session counts for nobody
    assert run(client_modules, "[r.workedWith(i.shifts,'p2'),r.workedWith(i.shifts,'p1')]", data) == [
        [{'id': 'p1', 'n': 1, 'supervises': True, 'supervised': False}], [{'id': 'p2', 'n': 1, 'supervises': False, 'supervised': True}]]


def test_the_same_session_on_other_days(client_modules):
    url = (client_modules / 'session_tabs.js').as_uri()
    at = lambda id, day, hour='08', place='room': {'id': id, 'start': f'2026-10-{day}T{hour}:00:00Z', 'assignment_type_id': 't', 'location_id': place, 'service_ids': ['c1']}
    script = f"const i=JSON.parse(process.argv[1]),m=await import({json.dumps(url)});console.log(JSON.stringify(m.sameOnOtherDays(i,i[0],'UTC').map(s=>s.id)))"
    rows = [at('a', '06'), at('later', '08'), at('sooner', '05'), at('night', '07', '20'), at('elsewhere', '07', place='other')]
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(rows)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and json.loads(out.stdout) == ['sooner', 'later'], out.stderr


def test_a_problem_says_whose_it_is_and_a_leave_only_as_disclosed(client_modules):
    name = "id=>({p1:'Staff One'})[id]||'Someone'"
    say = lambda f: run(client_modules, f"r.problemWords(i,{name})", f)
    away = {'code': 'UNAVAILABLE', 'person_id': 'p1', 'message': 'On leave or away at this time'}
    assert say(away) == 'Staff One is away'
    assert say({**away, 'leave': {'type': 'Annual', 'starts_on': '2026-10-05', 'ends_on': '2026-10-08'}}).startswith('Staff One is away · Annual · ')
    assert say({'code': 'CUSTOM', 'person_id': 'p1', 'message': 'Too many nights'}) == 'Staff One: Too many nights'
    assert say({'code': 'CUSTOM', 'message': 'No team lead'}) == 'No team lead'


def test_people_are_read_on_a_day_the_page_shows(client_modules):
    assert run(client_modules, "r.shownDay({from:'2031-03-01',to:'2031-03-07'})") == '2031-03-01'
    data = source()
    data['ctx']['catalogues']['rotations'] = [{'cohort_id': 'k', 'person_id': 'p1', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}]
    assert run(client_modules, "r.tiedPeople(i.ctx,'cohort','k',r.shownDay({from:'2026-10-04',to:'2026-10-04'}))", data) == ['p1']
