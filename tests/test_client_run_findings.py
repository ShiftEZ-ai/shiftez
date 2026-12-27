"""A run's review reads one snapshot (issue 4548): every number, cause, session and person comes from that run's own
stored result, so it adds up before Apply, after Apply and after a later edit of the draft (run_findings.ts, from the
real compiled client in Node; the run is the real worker's)."""
import json
import subprocess
from dataclasses import replace
from functools import partial

from apps.api.main import create_app
from apps.worker.main import process_one
from packages.domain.cp_sat import generate as cp_generate
from .test_client_autoschedule_live import CLICKS, FAKE_DOM, GLOBALS
from .test_h1_template_conflicts import approved_leave

# Drawn as app.ts proposalSummary does: the head's numbers with the way to what was there, then the findings.
DRAW = """
const own=(n,c)=>n.className.split(' ').includes(c),of=(n,c)=>n.all().filter(x=>own(x,c));
const draw=job=>{const f=r.runFacts(job),found=m.runFindings(job,f,{person:id=>'person '+id,at:'panel'}),
    head=r.resultHead(f,{changes:1,scoreDelta:null,from:found.from});
  const root=document.createElement('div');root.append(...head.nodes,...[found.before,found.still].filter(Boolean));return root;};
const tiles=root=>Object.fromEntries(of(root,'auto-stat').map(t=>[t.kids[0].textContent,t.kids[1].textContent.trim()]));
const causes=n=>n?n.all().filter(x=>x.dataset.cause).map(x=>x.dataset.cause.replace('then:','')):[];
const from=(root,label)=>of(root,'auto-stat').filter(t=>t.kids[0].textContent===label).flatMap(t=>of(t,'link-button'))[0];
"""


def node(client_modules, body, data):
    script = (GLOBALS + FAKE_DOM + CLICKS + "document.createElementNS=(ns,t)=>new N(t);"
              f"const m=await import({json.dumps((client_modules/'run_findings.js').as_uri())});"
              f"const r=await import({json.dumps((client_modules/'autoschedule_result.js').as_uri())});"
              "const a=JSON.parse((await import('node:fs')).readFileSync(0,'utf8'));" + DRAW + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script], input=json.dumps(data),  # a whole run is longer than an argument may be
                         capture_output=True, text=True, timeout=30)
    assert not out.returncode, out.stderr
    return json.loads(out.stdout)


def use_cp_sat(h, monkeypatch):
    monkeypatch.setenv('ROTA_GENERATION_ENGINE', 'cp_sat')
    engine = h.app.state.engine
    engine.update_execution_options(rota_write_settings=replace(
        engine.get_execution_options()['rota_write_settings'], generation_engine='cp_sat'))
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=engine)
    h.clients.clear()


def day(n):
    return {'start': f'2026-10-{n:02}T08:00:00+02:00', 'end': f'2026-10-{n:02}T12:00:00+02:00'}


def run_that_fills_every_place(h):
    """A checked draft with three empty sessions and one whose person is on approved leave, and a finished run that takes
    them off, fills every place and is not applied yet."""
    away = h.seed['people'][0]
    w = h.shift(h.workspace('Snapshot review'), **day(4), people=[away])['workspace']
    for n in (6, 7, 8):
        w = h.shift(w, **day(n), people=[])['workspace']
    approved_leave(h, away)
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation',
        'generation_options': {'mode': 'rebalance'}}, revision=w['revision'])['job']
    assert process_one(h.app.state.engine, scheduler=partial(cp_generate, time_budget_seconds=5))
    return w, read_job(h, job['id'])


def read_job(h, job_id):
    return h.get('coordinator', '/api/jobs/' + job_id)['job']


def fix_list(h, w):
    return h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")


def test_a_run_adds_up_within_itself_before_apply_after_apply_and_after_a_later_edit(client_modules, h, monkeypatch):
    use_cp_sat(h, monkeypatch)
    w, ready = run_that_fills_every_place(h)
    result = ready['result']
    assert result['additions'] and result['removals'] and result['open_places_after'] == 0
    open_now = fix_list(h, w)['summary']
    assert open_now['must'] and open_now['places_open']  # the saved draft still has its open places

    h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': ready['id'], 'reason': 'Synthetic apply',
        'reviewed_identity': ready['proposal_identity']}, revision=h.detail(w)['workspace']['revision'])
    applied = read_job(h, ready['id'])
    assert applied['status'] == 'applied' and not fix_list(h, w)['summary']['places_open']

    h.shift(h.detail(w)['workspace'], **day(9), people=[])
    edited = read_job(h, ready['id'])
    assert fix_list(h, w)['summary']['places_open'] == 1  # one open place again, in the draft only

    drawn = node(client_modules, """
        console.log(JSON.stringify(a.map(job=>{const root=draw(job),out={tiles:tiles(root),still:causes(of(root,'auto-findings')[0]),then:{}};
          for(const label of ['Must fix','Could improve','Open places']){const b=from(root,label);if(!b)continue;b.click();
            const section=of(root,'auto-then')[0];out.then[label]={causes:causes(section),text:section.textContent};}
          return out;})));""", [ready, applied, edited])
    assert drawn[0] == drawn[1] == drawn[2]  # one run, one snapshot, whatever the draft holds
    before, after, got = result['fix_list_before'], result['fix_list_after'], drawn[0]
    level = lambda fix, name: [c['id'] for c in fix['causes'] if c['level'] == name]
    assert got['tiles']['Must fix'].startswith(str(after['summary']['must'])) and after['summary']['must'] == 0
    assert got['tiles']['Must fix'].endswith(f"from {before['summary']['must']}")
    assert got['tiles']['Open places'] == f"0 −{before['summary']['places_open']} from {before['summary']['places_open']}"
    assert got['still'] == []  # nothing is left, so no cause of the draft's is offered
    must = got['then']['Must fix']
    assert must['causes'] == level(before, 'must') and len(must['causes']) == before['summary']['must']
    # The open places' causes are short of exactly that many people, and name their sessions.
    places = [c for c in before['causes'] if c['id'] in got['then']['Open places']['causes']]
    short = [e['detail']['required'] - e['detail']['available'] for c in places for e in c['evidence'] if e['code'] == 'COVERAGE_GAP']
    assert sum(short) == before['summary']['places_open'] == 4  # the place of the person on leave is open too
    # Who was taken off, their session and its period, from the run's own evidence.
    assert [x['person_id'] for x in result['removals']] == [h.seed['people'][0]]
    assert h.snapshot(w)['people'][h.seed['people'][0]]['display_name'] in must['text']
    assert 'Sun 4 Oct 06:00–10:00' in must['text']  # in UTC: this page has read no department


def finding(rule, shift, person=None, **extra):
    return {'code': 'QUOTA_ABOVE_MAXIMUM', 'severity': 'error', 'rule_id': rule, 'shift_id': shift, 'person_id': person,
            'rule_name': f'Rule {rule}', 'start': '2026-10-05T06:00:00Z', 'end': '2026-10-05T10:00:00Z', 'shift_ids': [shift],
            'sessions': [{'shift_id': shift, 'service_names': ['Clinic A'], 'assignment_type_name': 'Morning clinic'}], **extra}


def cause(cid, *evidence, level='must'):
    return {'id': cid, 'level': level, 'checks': len(evidence), 'sentence': f'Cause {cid}.', 'meta': '', 'detail_line': '', 'safety': False,
            'new': False, 'action': {'kind': 'open_line', 'scope': {}}, 'fixes': [], 'evidence': list(evidence), 'finding_keys': [],
            'person_ids': [], 'shift_ids': [], 'rule_lines': []}


def listed(must, could, places, causes):
    return {'summary': {'must': must, 'could': could, 'places_open': places, 'places_filled': 0, 'places_total': 0}, 'causes': causes}


def job(before, after, **result):
    return {'id': 'run-1', 'kind': 'generation', 'result': {'fix_list_before': before, 'fix_list_after': after, **result}}


def test_what_the_run_relaxed_stands_apart_with_one_reason_and_every_cause_is_read_only(client_modules):
    after = listed(3, 1, 0, [cause('relaxed', finding('r1', 's1', 'p1'), finding('r1', 's2', 'p2')), cause('left', finding('r2', 's3')),
                             cause('left-too', finding('r3', 's4')), cause('advice', finding('r4', 's5'), level='could')])
    got = node(client_modules, """
        const root=draw(a),groups=of(root,'auto-found').map(g=>({text:g.textContent,causes:causes(g)}));
        const names=root.all().filter(x=>x.tag==='button').map(x=>x.textContent);
        console.log(JSON.stringify({groups,names,text:root.textContent}));""",
        job(listed(2, 0, 0, []), after, breaks=[{'rule_id': 'r1', 'session_id': 's1', 'person_id': 'p1'}],
            conflict={'message': 'These requirements cannot all be met.', 'causes': []}))
    relaxed, found = got['groups']
    assert relaxed['text'].startswith('Relaxed by this run 1 findingThese requirements cannot all be met.') and relaxed['causes'] == ['relaxed:relaxed']
    assert '1 of 2 findings' in relaxed['text'] and 'person p1' in relaxed['text'] and 'person p2' not in relaxed['text']
    # The same cause's other place was not relaxed: the last check found it, like the other two causes (the next step first).
    assert found['text'].startswith('Found by its last check 3 findings') and found['causes'] == ['relaxed:found']
    assert '1 of 3' in found['text'] and 'person p2' in found['text'] and 'person p1' not in found['text']
    for words in ('Rule r1', 'Morning clinic · Mon 5 Oct'):  # every occurrence by its rule and session
        assert words in relaxed['text'] and words in found['text']
    allowed = ('Show evidence', 'Show 50 more', 'Show all', 'Show', '?', 'About')
    assert all(name.startswith(allowed) or not name for name in got['names']), got['names']
    assert not any('Fix list' in name for name in got['names'])


def test_a_level_with_nothing_on_either_side_is_not_said(client_modules):
    got = node(client_modules, "console.log(JSON.stringify(tiles(draw(a))));", job(listed(1, 0, 0, []), listed(0, 0, 0, [])))
    assert got['Must fix'] == '0 −1 from 1'
    assert 'Could improve' not in got and 'Open places' not in got
    # No open places beside something that must be fixed: both are said, so it never reads as all is well.
    got = node(client_modules, "console.log(JSON.stringify(tiles(draw(a))));", job(listed(2, 0, 0, []), listed(1, 0, 0, [cause('left', finding('r2', 's3'))])))
    assert got['Must fix'] == '1 −1 from 2' and got['Open places'].startswith('0')


def test_every_mandatory_finding_stands_in_exactly_one_group_whatever_the_run_relaxed(client_modules):
    """Two causes of three and one places, and a break for every choice of them (and one that names nothing of the result)."""
    rows = [finding('r1', 's1', 'p1'), finding('r1', 's2'), finding('r1', 's3', 'p3'), finding('r2', 's1', 'p1')]
    at = lambda e: {'rule_id': e['rule_id'], 'session_id': e['shift_id'], **({'person_id': e['person_id']} if e['person_id'] else {})}
    choices = [[row for n, row in enumerate(rows) if chosen >> n & 1] for chosen in range(16)]
    after = listed(2, 0, 0, [cause('three', *rows[:3]), cause('one', rows[3])])
    data = [job(listed(0, 0, 0, []), after, breaks=[at(e) for e in chosen]) for chosen in choices]
    data.append(job(listed(0, 0, 0, []), after, breaks=[at(rows[0]), {'rule_id': 'gone', 'session_id': 's9'}]))
    got = node(client_modules, """
        const at=e=>[e.rule_id,e.shift_id,e.person_id||null],all=cs=>cs.flatMap(c=>c.evidence.map(at)),ids=cs=>cs.map(c=>c.id);
        console.log(JSON.stringify(a.map(j=>{const x=m.relaxedApart(r.runFacts(j),j.result.breaks);
          return {relaxed:all(x.relaxed),found:all(x.found),ids:[...ids(x.relaxed),...ids(x.found)],listed:x.listed};})));""", data)
    key = lambda e: [e['rule_id'], e['shift_id'], e['person_id']]
    order = lambda found: sorted(found, key=str)
    for chosen, said in zip(choices, got):
        assert order(said['relaxed']) == order(key(e) for e in chosen)
        assert order(said['found']) == order(key(e) for e in rows if e not in chosen)
        assert len(set(said['ids'])) == len(said['ids'])  # two halves of a cause open apart
        assert said['listed'] is bool(chosen)
    assert got[-1]['listed'] is False  # a break the findings do not name keeps its own line


def test_only_a_result_without_names_of_its_own_says_whose_names_it_shows(client_modules):
    after = lambda **named: listed(2, 0, 0, [cause('left', finding('r1', 's1', 'p1', **named)), cause('too', finding('r2', 's2', 'p2', **named))])
    got = node(client_modules, """
        console.log(JSON.stringify(a.map(j=>{const n=m.runFindings(j,r.runFacts(j),{person:x=>x,at:'dialog'}).note;return n&&n.textContent;})));""",
        [job(listed(0, 0, 0, []), after()), job(listed(0, 0, 0, []), after(person_name='Staff 01')),
         job(listed(0, 0, 0, []), listed(1, 0, 0, [cause('nobody', finding('r1', 's1'))]))])
    assert got == ['Names and times as in the draft of now', '', '']
