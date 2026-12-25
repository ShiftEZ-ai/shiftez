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
