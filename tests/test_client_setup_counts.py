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
              "globalThis.fetch=async(url)=>{asked.push(String(url));return new Response(JSON.stringify({counts:{operating_calendars:1,policies:3}}),"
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
    assert got['a'] == {'operating_calendars': 1, 'policies': 3} and got['same'] is True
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
    return {'mandatory': bool(mandatory), 'advised': bool(advised), 'people': people, 'without': without, 'partly': partly}


def test_rules_leave_the_step_open_until_everyone_has_a_rest_or_hours_limit(client_modules):
    cases = [limits(0), limits(0, 1), limits(1, 1), limits(people=44, without=12), limits(people=44, without=1, partly=5),
             limits(people=44, partly=5), limits(people=1, without=1), limits(people=44), None]
    got = run(client_modules, {**BOOT, 'policies': [{'id': 'r'}]}, "Promise.resolve(" + json.dumps(cases) + ".map(limits=>{"
              "const s=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,{},limits).find(s=>s.id==='rules');"
              "return [m.stepDone(s),s.missing||'',!!s.calm];}))")
    assert got == [
        [False, 'no rest or hours limit yet', True], [False, 'rest and hours limits are advice only', True], [True, '', False],
        [False, '12 of 44 people have no rest or hours limit', True],
        [False, '1 of 44 people has no rest or hours limit, 5 may miss one on some days or duties', True],
        [False, '5 of 44 people may miss a rest or hours limit on some days or duties', True],
        [False, '1 of 1 person has no rest or hours limit', True], [True, '', False],
        [False, 'rest and hours limits could not be counted', True]]


def test_only_the_guide_reads_who_has_a_limit(client_modules):
    """Every list is held: the Configuration badge and Home read nothing; the guide reads the limits once, and says so where
    they could not be counted, never the answer from before."""
    held = {**BOOT, '_versions': {**BOOT['_versions'], 'policies': 'p', 'operating_calendars': 'o'}, 'policies': [{'id': 'r'}]}
    got = run(client_modules, held, "(async()=>{const said=[],reply=(status,body)=>{globalThis.fetch=async url=>{asked.push(String(url));"
              "return new Response(JSON.stringify(body),{status,headers:{'content-type':'application/json'}});};};"
              "const words=limits=>m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,{},limits).find(s=>s.id==='rules').missing||'';"
              "const badge=await m.setupCounts(ctx),before=asked.length;"
              "for(const [status,body] of [[200,{work_limits:" + json.dumps(limits(people=44)) + "}],[500,{error:{code:'INTERNAL_ERROR',message:'Synthetic'}}],"
              "[200,{work_limits:null}],[200,{}]]){reply(status,body);said.push(words(await m.readWorkLimits()));}"
              "return [badge,before,said,[...new Set(asked)],asked.length];})()")
    unread = 'rest and hours limits could not be counted'
    assert got == [{}, 0, ['', unread, unread, ''], ['/api/catalogues?counts_only=true&include=policies&limits=true'], 4]


def test_a_missing_limit_never_calls_the_department_unfinished(client_modules):
    held = {**BOOT, 'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
            'policies': [{'id': 'fair'}]}
    body = ("Promise.resolve((()=>{const s=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{},weekend:()=>{}},%s,{},{mandatory:false,advised:false,people:0,without:0,partly:0});"
            "return [m.setupFooterText(s),s.filter(x=>x.ask).map(x=>x.id)];})())")
    # Only the limit is missing: the count says nothing is left. The weekend was asked before the first hours.
    assert run(client_modules, held, body % 1) == ['9 of 9 steps done', []]
    # The same count as the menu's while something else is left: a limit worth adding is never a step.
    assert run(client_modules, held, body % 0) == ['8 of 9 steps done', []]
    # A department without any rule still has its Rules step to do, as before.
    assert run(client_modules, {**held, 'policies': []}, body % 1)[0] == '8 of 9 steps done'
    fresh = {**held, 'services': [], 'operating_calendars': []}
    assert run(client_modules, fresh, body.replace('x=>x.ask', 'x=>x.id==="hours"&&!!x.ask') % 1)[1] == ['hours']


def test_hours_open_on_a_weekday_a_day_of_its_own_or_a_date_set(client_modules):
    module = (client_modules / 'setup_guide.js').as_uri()
    window = [{'start_time': '08:00', 'end_time': '16:00'}]
    shut = {'week': [{'weekday': 0, 'windows': []}], 'overrides': [{'on': '2026-12-25', 'windows': []}], 'date_set_rules': []}
    cases = [shut, {}, {**shut, 'week': [{'weekday': 0, 'windows': window}]},
             {**shut, 'overrides': [{'on': '2026-12-26', 'windows': window}]}, {**shut, 'date_set_rules': [{'windows': window}]}]
    got = run(client_modules, {'cases': cases}, f"import({json.dumps(module)}).then(r=>i.cases.map(d=>!!r.everOpen(d)))")
    assert got == [False, False, True, True, True]
