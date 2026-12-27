"""S7 / F9: Home's setup card and the Configuration badge read setup progress through one helper (setup_guide.ts
setupCounts): lists held since boot count themselves, the deferred ones come from a single counts_only read shared
while in flight, and Opening hours still sees boot's services without a calendar. From the real compiled module."""
import json
import subprocess

BOOT = {'_versions': {'location_types': 'lt', 'locations': 'a', 'services': 'b', 'assignment_types': 'c', 'categories': 'd', 'people': 'e'},
        'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}], 'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}], 'people': [{'id': 'p1'}],
        'services': [{'id': 's1', 'calendar_id': 'cal1'}, {'id': 's2', 'calendar_id': None}]}


def run(client_modules, catalogues, body):
    script = ("const i=JSON.parse(process.argv[1]),asked=[];"
              "globalThis.fetch=async(url)=>{asked.push(String(url));return new Response(JSON.stringify({counts:{operating_calendars:1,policies:3,limit_mandatory:1,limit_advised:0,limit_people:0,limit_without:0,limit_partly:0}}),"
              "{status:200,headers:{'content-type':'application/json'}});};"
              f"const m=await import({json.dumps((client_modules/'setup_guide.js').as_uri())});"
              "const ctx={me:{organisation:{timezone:'UTC'}},catalogues:i};"
              f"console.log(JSON.stringify(await ({body})));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(catalogues)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_one_counts_read_for_the_deferred_steps_shared_while_in_flight(client_modules):
    got = run(client_modules, BOOT, "(async()=>{const [a,b]=await Promise.all([m.setupCounts(ctx),m.setupCounts(ctx)]);"
              "const steps=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,a).filter(s=>!s.optional);"
              "return {a,same:a===b,asked,steps:steps.map(s=>[s.id,s.count,m.stepDone(s)]),words:m.missingSetupWords(ctx)};})()")
    assert got['a'] == {'operating_calendars': 1, 'policies': 3, 'limit_mandatory': 1, 'limit_advised': 0,
                        'limit_people': 0, 'limit_without': 0, 'limit_partly': 0} and got['same'] is True
    # Only the lists boot does not hold are counted, in one read; no list (no `known=`) is fetched.
    assert len(got['asked']) == 1 and 'counts_only=true' in got['asked'][0] and 'known=' not in got['asked'][0]
    assert 'include=operating_calendars' in got['asked'][0] and 'include=policies' in got['asked'][0]
    assert 'include=services' not in got['asked'][0]
    steps = {s[0]: s[1:] for s in got['steps']}
    assert [s[0] for s in got['steps'][:7]] == ['hours', 'location_types', 'locations', 'services', 'roles', 'types', 'people']
    # One calendar exists but s2 has none: Opening hours is not done (boot's services answer it exactly).
    assert steps['hours'] == [1, False]
    assert steps['rules'] == [3, True] and steps['types'] == [1, True] and steps['location_types'] == [1, True]
    assert got['words'] == ''


def test_missing_duty_types_are_said_from_the_boot_lists(client_modules):
    got = run(client_modules, {**BOOT, 'assignment_types': []}, "Promise.resolve({words:m.missingSetupWords(ctx),asked})")
    assert got == {'words': 'No duty types yet', 'asked': []}


def test_missing_location_types_and_services_are_said_from_the_boot_lists(client_modules):
    no_types = run(client_modules, {**BOOT, 'location_types': []}, "Promise.resolve({words:m.missingSetupWords(ctx),asked})")
    assert no_types == {'words': 'No location types yet', 'asked': []}
    no_services = run(client_modules, {**BOOT, 'services': []}, "Promise.resolve({words:m.missingSetupWords(ctx),asked})")
    assert no_services == {'words': 'No services yet', 'asked': []}


def limits(mandatory=1, advised=0, people=0, without=0, partly=0):
    return {'policies': 2, 'limit_mandatory': mandatory, 'limit_advised': advised, 'limit_people': people, 'limit_without': without,
            'limit_partly': partly}


def test_rules_leave_the_step_open_until_everyone_has_a_rest_or_hours_limit(client_modules):
    cases = [limits(0), limits(0, 1), limits(1, 1), limits(people=44, without=12), limits(people=44, without=1, partly=5),
             limits(people=44, partly=5), limits(people=1, without=1), limits(people=44), {'limit_unread': 1}, {'limit_uncounted': 1}]
    got = run(client_modules, {**BOOT, 'policies': [{'id': 'r'}]}, "Promise.resolve(" + json.dumps(cases) + ".map(counts=>{"
              "const s=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,counts).find(s=>s.id==='rules');"
              "return [m.stepDone(s),s.missing||'',!!s.calm];}))")
    assert got == [
        [False, 'no rest or hours limit yet', True], [False, 'rest and hours limits are advice only', True], [True, '', False],
        [False, '12 of 44 people have no rest or hours limit', True],
        [False, '1 of 44 people has no rest or hours limit, 5 may miss one on some days or duties', True],
        [False, '5 of 44 people may miss a rest or hours limit on some days or duties', True],
        [False, '1 of 1 person has no rest or hours limit', True], [True, '', False],
        *[[False, 'rest and hours limits could not be counted', True]] * 2]


def test_only_the_guide_asks_who_has_a_limit_when_every_list_is_held(client_modules):
    """The Configuration badge and Home ask for lists that are not held, and nothing once all are: no page reads more for the limits.
    The guide says them, so it asks once. A badge without a read says nothing of limits, not what the guide heard before."""
    held = {**BOOT, '_versions': {**BOOT['_versions'], 'policies': 'p', 'operating_calendars': 'o'}, 'policies': [{'id': 'r'}]}
    got = run(client_modules, held, "(async()=>{const words=counts=>m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,counts)"
              ".find(s=>s.id==='rules').missing||'';"
              "globalThis.fetch=async url=>{asked.push(String(url));return new Response(JSON.stringify({counts:" + json.dumps(limits(0))
              + "}),{status:200,headers:{'content-type':'application/json'}});};"
              "const badge=await m.setupCounts(ctx),before=asked.length,[guide]=await Promise.all([m.setupCounts(ctx,true),m.setupCounts(ctx,true)]);"
              "return [badge,before,words(guide),asked,words(await m.setupCounts(ctx)),asked.length];})()")
    assert got == [{}, 0, 'no rest or hours limit yet', ['/api/catalogues?counts_only=true&include=policies'], '', 1]


def test_the_badge_and_the_guide_share_one_read_while_the_rules_are_not_held(client_modules):
    """The limits come with the count of rules that the badge asks for anyway."""
    got = run(client_modules, BOOT, "(async()=>{const [badge,guide]=await Promise.all([m.setupCounts(ctx),m.setupCounts(ctx,true)]);"
              "return [badge===guide,badge.limit_mandatory,asked.length];})()")
    assert got == [True, 1, 1]


def test_a_count_that_can_not_be_read_replaces_an_older_answer(client_modules):
    """Everybody had a limit; it is archived, and the next read fails: the guide says so, and never the answer from before."""
    got = run(client_modules, {**BOOT, 'policies': [{'id': 'r'}]}, "(async()=>{const words=counts=>m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,counts)"
              ".find(s=>s.id==='rules').missing||'',said=[];const answer=globalThis.fetch;"
              "const read=async()=>{const counts=await m.setupCounts(ctx,true);said.push([counts===null,words(counts||{limit_unread:1})]);};"
              "await read();"
              "globalThis.fetch=async()=>new Response(JSON.stringify({error:{code:'INTERNAL_ERROR',message:'Synthetic'}}),"
              "{status:500,headers:{'content-type':'application/json'}});await read();"
              "globalThis.fetch=answer;await read();return said;})()")
    assert got == [[False, ''], [True, 'rest and hours limits could not be counted'], [False, '']]


def test_a_missing_limit_never_calls_the_department_unfinished(client_modules):
    held = {**BOOT, 'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
            'policies': [{'id': 'fair'}]}
    body = ("Promise.resolve((()=>{const s=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{},weekend:()=>{}},%s,{limit_mandatory:0,limit_advised:0,limit_people:0,limit_without:0,limit_partly:0});"
            "return [m.setupReady(s),m.setupFooterText(s),s.filter(x=>x.ask).map(x=>x.id)];})())")
    # Only the limit is missing: ready, and the count says nothing is left. The weekend was asked before the first hours.
    assert run(client_modules, held, body % 1) == [True, '8 of 8 steps done', []]
    # While something else is left, the open Rules step is counted with it.
    assert run(client_modules, held, body % 0) == [False, '7 of 9 steps done', []]
    # A department without any rule still has its Rules step to do, as before.
    assert run(client_modules, {**held, 'policies': []}, body % 1)[0] is False
    fresh = {**held, 'services': [], 'operating_calendars': []}
    assert run(client_modules, fresh, body.replace('x=>x.ask', 'x=>x.id==="hours"&&!!x.ask') % 1)[2] == ['hours']


def test_hours_open_on_a_weekday_a_day_of_its_own_or_a_date_set(client_modules):
    module = (client_modules / 'setup_guide.js').as_uri()
    window = [{'start_time': '08:00', 'end_time': '16:00'}]
    shut = {'week': [{'weekday': 0, 'windows': []}], 'overrides': [{'on': '2026-12-25', 'windows': []}], 'date_set_rules': []}
    cases = [shut, {}, {**shut, 'week': [{'weekday': 0, 'windows': window}]},
             {**shut, 'overrides': [{'on': '2026-12-26', 'windows': window}]}, {**shut, 'date_set_rules': [{'windows': window}]}]
    got = run(client_modules, {'cases': cases}, f"import({json.dumps(module)}).then(r=>i.cases.map(d=>!!r.everOpen(d)))")
    assert got == [False, False, True, True, True]
