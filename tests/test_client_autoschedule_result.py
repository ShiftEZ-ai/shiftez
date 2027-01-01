"""The auto-schedule result head and Score tile (autoschedule_result.ts), from the real compiled client in Node: a run
says it is ready to submit only when it is a current, valid, non-diagnostic candidate (app.ts candidateOptimality gives
its words), never from Must fix 0 alone; and a run without a score of its own never shows the rota's score as its own."""
# Where this file differs from dev maintenance's , each for a LATER deliberate decision on the maintenance line; the
# safety-of-meaning assertions (never ready without a valid candidate; only a strictly current candidate claims its
# proof) are maintenance's, unchanged:
# - issue cards: issueCard was replaced by the one issue list ; the since badge is read from its cards.
# - "Still to fix": one row, the rest behind their count in place (D76; run_findings.ts, tests/test_client_run_findings.py).
# - changes by cause: "Other changes" comes last, with word counts (SW-04, ).
# - proof words: their own line after the numbers, not inside the outcome box ( anchors the box text).
import json
import re
import subprocess

import pytest

from packages.contracts.rule_catalogue import FIX_LIST_WORDS
from packages.contracts.schemas import PERMISSIONS
from packages.domain.rota_summary import generation_fix_lists
from .test_client_app_fragments import cut
from .test_client_autoschedule_live import GLOBALS, FAKE_DOM

FACTS = {'scoreDelta': None, 'before': {'must': 2, 'could': 0, 'checked_at': None, 'places_filled': 2, 'places_total': 2, 'places_open': 0},
         'after': {'must': 0, 'could': 0, 'checked_at': None, 'places_filled': 2, 'places_total': 2, 'places_open': 0},
         'afterCauses': [], 'conflict': None, 'currency': 'current', 'reconciliation': None}


def run(client_modules, body, data):
    script = (GLOBALS + FAKE_DOM + "document.createElementNS=(ns,t)=>new N(t);"
              # The findings paint their own key (dom.ts legend) in a microtask and count the rest on a button.
              "N.prototype.addEventListener=function(){};N.prototype.replaceChildren=function(...ns){for(const k of this.children)k.remove();this._t=String();this.append(...ns);};"
              f"const m=await import({json.dumps((client_modules/'autoschedule_result.js').as_uri())});"
              "const a=JSON.parse(process.argv[1]);" + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)],
                         capture_output=True, text=True, timeout=15)
    assert not out.returncode, out.stderr[-1500:]  # Node's own words, never the whole script
    return json.loads(out.stdout)


def test_group_exclusion_line_counts_only_people_left_out(client_modules):
    texts = run(client_modules, """
        console.log(JSON.stringify(a.map(job=>m.outsideGroupLine(job)?.textContent ?? '')));
    """, [{}, {'planning_context': {'outside_group_count': 0}},
          {'planning_context': {'outside_group_count': 1}}, {'planning_context': {'outside_group_count': 2}}])
    assert texts == [
        '', '', '1 person left out because they are outside this group.',
        '2 people left out because they are outside this group.',
    ]


def test_solver_receipt_distinguishes_unfinished_score_from_no_candidate(client_modules):
    candidate = {'kind': 'generation', 'result': {'status': 'candidate_feasible',
        'solver_status': 'FEASIBLE', 'score': None, 'score_completed': False, 'change_count': 1}}
    empty = {'kind': 'generation', 'result': {'status': 'needs_more_time',
        'solver_status': 'UNKNOWN', 'score': None, 'score_completed': False, 'change_count': 0}}
    text = run(client_modules, "console.log(JSON.stringify(a.map(j=>m.solverReceipt(j).textContent)));",
               [candidate, empty])
    assert text[0].endswith(' · score not calculated yet')
    assert text[1].endswith(' · no score: nothing placed')


def test_recent_runs_distinguishes_a_manual_stop_from_a_timeout(client_modules):
    from packages.contracts.schemas import GENERATION_STOP_REASONS

    empty = {'solver_status': 'UNKNOWN', 'change_count': 0}
    cases = [
        {**empty, 'status': 'needs_more_time', 'search_stop': {'reason': 'operator_stop'}, 'stop_reason': 'time_limit'},
        {**empty, 'status': 'unknown_time_limit', 'stop_reason': 'operator_stop'},
        {**empty, 'status': 'needs_more_time', 'search_stop': {'reason': 'time_limit'}, 'stop_reason': 'operator_stop'},
        {**empty, 'status': 'unknown_time_limit'},
    ]
    rows = run(client_modules, """
        console.log(JSON.stringify(a.map(result => [m.solverReceipt({result}).textContent, m.nothingWhy(result)])));
    """, cases)
    for header, why in rows:
        assert 'Solver status: UNKNOWN' in header
    for header, why in rows[:2]:
        assert GENERATION_STOP_REASONS['operator_stop'] in header and GENERATION_STOP_REASONS['operator_stop'] in why
        assert 'usable rota' in why and 'Continue' in why
        assert 'ran out' not in why and 'Run again' not in why
    for _, why in rows[2:]:
        assert 'search time ran out' in why and 'more search time' in why
        assert 'Stop and keep best' not in why


def test_solver_receipt_says_only_what_the_run_row_knows(client_modules):
    """A run that placed something but whose row carries no score or stop reason drops those clauses (#2270): never
    "no score: nothing placed" for a run that changed the rota, never "Stop reason: unknown"."""
    placed = {'kind': 'generation', 'result': {'status': 'candidate_feasible', 'solver_status': 'FEASIBLE',
        'additions': [{'shift_id': 's1'}, {'shift_id': 's2'}], 'removals': []}}
    counted = {'kind': 'generation', 'result': {'status': 'candidate_feasible', 'solver_status': 'FEASIBLE', 'change_count': 2}}
    text = run(client_modules, "console.log(JSON.stringify(a.map(j=>m.solverReceipt(j).textContent)));", [placed, counted])
    for said in text:
        assert said.startswith('Solver status: FEASIBLE') and ' · ' not in said


def test_solver_receipt_of_a_stopped_run_ignores_its_capped_summary_score(client_modules):
    stopped = {'kind': 'generation', 'result': {'status': 'candidate_feasible', 'solver_status': 'FEASIBLE',
        'score': None, 'score_completed': False, 'change_count': 1,
        'summary': {'score_saved': {'score': 80, 'score_completed': False}}}}
    finished = {'kind': 'generation', 'result': {'status': 'candidate_feasible', 'solver_status': 'FEASIBLE',
        'score': None, 'change_count': 1, 'summary': {'score_saved': {'score': 80}}}}
    text = run(client_modules, "console.log(JSON.stringify(a.map(j=>m.solverReceipt(j).textContent)));",
               [stopped, finished])
    assert text[0].endswith(' · score not calculated yet')
    assert text[1].endswith(' · score: 80')


def test_stopped_run_treats_copied_fix_lists_as_unknown(client_modules):
    before = {'summary': FACTS['after'], 'causes': []}
    result = {
        'status': 'candidate_feasible', 'input_fingerprint': 'f', 'stop_reason': 'operator_stop',
        'score_completed': False, 'score': None, 'search_stop': {'reason': 'operator_stop'},
        'validation': {'valid': True, 'error_count': 0},
        'additions': [{'shift_id': 's1', 'participant': {'person_id': 'p1'}}], 'removals': [],
    }
    fallback = generation_fix_lists({'fix_list_before': before}, result)
    assert fallback['fix_list_after']['summary'] == before['summary']
    known = {**result, 'fix_list_before': before, 'fix_list_after': before}
    stopped, complete = run(client_modules, """
        const read = result => {
            const facts = m.runFacts({kind: 'generation', result});
            const head = m.resultHead(facts, {changes: 1, scoreDelta: null});
            return {before: facts.before, after: facts.after, afterCauses: facts.afterCauses,
                missing: facts.fixListMissing,
                head: head?.nodes[0].textContent ?? null};
        };
        console.log(JSON.stringify(a.map(read)));
    """, [{**result, **fallback}, known])
    sentence = FIX_LIST_WORDS['generation_fallback']
    assert stopped['head'] is None
    assert stopped['before'] is None and stopped['after'] is None
    assert stopped['afterCauses'] == []
    assert stopped['missing'] == sentence
    assert complete['before'] == complete['after'] == before['summary']
    assert complete['missing'] == ''
    assert complete['head'] == 'Nothing must be fixed'


# The outcome box (nodes[0]) says readiness; the proof words are the head's own line after the numbers ( "keep
# the optimality line in the A3 review", D76 run card ), so `text` reads the box and that line: never the tiles.
HEAD = ("const said=h.nodes.filter(n=>!n.className.split(' ').includes('auto-stats'));"
        "console.log(JSON.stringify({text:said.map(n=>n.textContent).join(' '),box:h.nodes[0].textContent,tone:h.nodes[0].className,"
        "cur:typeof cur==='undefined'?null:cur,words:typeof words==='undefined'?null:words}));")


def head(client_modules, optimality):
    return run(client_modules, "const h=m.resultHead(a.facts,{changes:1,scoreDelta:null,optimality:a.optimality});" + HEAD,
               {'facts': FACTS, 'optimality': optimality})


def test_must_fix_zero_without_a_candidate_never_says_ready(client_modules):
    """UNKNOWN or INFEASIBLE without a candidate, an invalid check or a diagnostic run: candidateOptimality gives ''."""
    out = head(client_modules, '')
    assert 'Ready to submit' not in out['text'] and 'Best' not in out['text']
    assert 'ok' not in out['tone'].split()


@pytest.mark.parametrize('words', ['Proposal ready · a better one may exist', 'Best proposal for these priorities'],
                         ids=['FEASIBLE', 'OPTIMAL'])
def test_a_current_valid_candidate_says_ready_with_its_own_proof(client_modules, words):
    out = head(client_modules, words)
    assert 'Ready to submit once applied.' in out['box'] and words in out['text'] and words not in out['box']
    assert 'Best schedule' not in out['text'] and 'ok' in out['tone'].split()


def test_people_outside_the_readers_list_are_counted_with_who_can_help(client_modules):
    """G31: the server names only the people of the reader's own list. Two others read "Unavailable record", twice."""
    source = cut((client_modules / 'app.js').read_text(encoding='utf-8'), r'\n(function precheckIssues\(.*?\n\})')
    issue = {'classification': 'unresolved', 'code': 'MEMBERSHIP_MISSING', 'count': 24,
             'samples': [{'person_id': 'gone1'}, {'person_id': 'gone2', 'shift_id': 's1'}, {'person_id': 'p1'}]}
    shift = {'id': 's1', 'start': '2026-10-05T06:00:00Z', 'type_snapshot': {'name': 'Morning clinic'}}
    got = run(client_modules, "const {el,button,plural,helpButton,formatDate}=await import(new URL('dom.js',a.modules).href),"
              "{issueList}=await import(new URL('issue_marker.js',a.modules).href);let catalogues={people:a.people};"
              "const find=(k,id)=>k==='people'?catalogues.people.find(p=>p.id===id):undefined,name=(k,id)=>find(k,id)?.name??'Unavailable record',"
              "zone=()=>'UTC',showOnSchedule=()=>{},findingCodeLabel=()=>'No current rank',PRECHECK_GROUPS=[['unresolved','Not resolved yet','info']];" + source
              + ";const read=()=>{const n=precheckIssues({shifts:[a.shift]},[a.issue]);return [n.textContent,n.querySelectorAll('.icon-button').map(x=>x.dataset.tip)];};"
              "const some=read();a.issue.count=3;const said=read();catalogues={people:[]};console.log(JSON.stringify([said,read(),some]));",
              {'people': [{'id': 'p1', 'name': 'Staff 01'}], 'issue': issue, 'shift': shift, 'modules': client_modules.as_uri() + '/'})
    (words, tips), (unread, none), (some, _) = got
    assert '2 people not in your list' in words and 'Staff 01' in words and 'Unavailable record' not in words
    # 24 findings, three of them shown: a number of the examples would be smaller than the truth.
    assert 'People not in your list' in some and '2 people' not in some and 'Staff 01' in some
    assert 'Morning clinic' in words  # the session is still the way there
    assert tips == ['An administrator can see them.']
    assert 'not in your list' not in unread and 'Unavailable record' not in unread and none == []  # the list is not read yet


def test_the_proof_is_said_once(client_modules):
    """F27: OPTIMAL, or a stage's "A better one may exist", says it; only a result that says neither keeps the line."""
    stage = {'name': 'coverage', 'value': 0}
    cases = [{'generation_outcome': {'status': 'OPTIMAL', 'candidate': 'valid'}, 'objectives': [{**stage, 'proven_optimal': True, 'search_status': 'OPTIMAL'}]},
             {'generation_outcome': {'status': 'FEASIBLE', 'candidate': 'valid'}, 'objectives': [{**stage, 'proven_optimal': False, 'search_status': 'FEASIBLE'}]},
             {'generation_outcome': {'status': 'FEASIBLE', 'candidate': 'valid'}, 'objectives': [{**stage, 'proven_optimal': True, 'search_status': 'OPTIMAL'}]},
             {'generation_outcome': {'status': 'FEASIBLE', 'candidate': 'valid'}}]
    said = run(client_modules, "console.log(JSON.stringify(a.cases.map(r=>{const h=m.resultHead(a.facts,{changes:1,scoreDelta:null,optimality:'the proof',proofSaid:m.proofSaid(r)});"
               "return [h.nodes[0].textContent.includes('Ready to submit once applied.'),h.nodes.some(n=>n.textContent==='the proof')];})));", {'cases': cases, 'facts': FACTS})
    assert said == [[True, False], [True, False], [True, True], [True, True]]


CANDIDATE = {'status': 'candidate_feasible', 'validation': {'valid': True}, 'optimality_proven': False}
CURRENCY = {  # what the server sends for each state (apps/api/main.py: currency from result_stale)
    'current': ({'input_fingerprint': 'f', 'result_stale': False, 'currency': 'current'}, True),
    'revalidation_required': ({'input_fingerprint': 'f', 'result_stale': True, 'currency': 'revalidation_required'}, False),
    'scheduler-changed': ({'input_fingerprint': 'f', 'result_stale': True}, False),
    'unknown': ({'input_fingerprint': 'f', 'result_stale': None, 'currency': 'unknown'}, False),
    'fingerprint-changed': ({'input_fingerprint': 'older', 'result_stale': False, 'currency': 'current'}, False),
    'rechecked-ready': ({'input_fingerprint': 'f', 'result_stale': False, 'currency': 'current', 'reconciliation': {'status': 'ready'}}, False),
    # A newer run replaced it: never current, whatever else the row says (Apply refuses it with RUN_SUPERSEDED).
    'superseded': ({'input_fingerprint': 'f', 'result_stale': False, 'currency': 'superseded'}, False),
}


def test_a_superseded_run_is_never_rechecked_even_with_an_earlier_receipt(client_modules):
    """A replaced run offers no "Check again and apply": its earlier reconciliation receipt does not make it appliable."""
    out = run(client_modules, "console.log(JSON.stringify({plain:m.rechecked(a.plain),replaced:m.rechecked(a.replaced),cur:m.strictlyCurrent(a.replaced,'f')}));", {
        'plain': {'currency': 'current', 'reconciliation': {'status': 'partial'}},
        'replaced': {'kind': 'generation', 'input_fingerprint': 'f', 'result_stale': False, 'currency': 'superseded',
                     'reconciliation': {'status': 'partial'}}})
    assert out == {'plain': True, 'replaced': False, 'cur': False}


def proof(client_modules, job):
    """The caller chain's proof: candidateOptimality(job, reviewable && strictlyCurrent(job, the rota's fingerprint))."""
    return run(client_modules, "const j=a.job,cur=m.strictlyCurrent(j,'f'),words=m.candidateOptimality(j,cur);"
               "const h=m.resultHead(a.facts,{changes:1,scoreDelta:null,optimality:words});" + HEAD,
               {'job': job, 'facts': FACTS})


@pytest.mark.parametrize('state', list(CURRENCY))
def test_only_a_strictly_current_candidate_claims_its_proof_and_readiness(client_modules, state):
    """A re-checked or changed run stays reviewable and appliable (app.ts currentGeneration), but never says ready."""
    fields, current = CURRENCY[state]
    out = proof(client_modules, {'kind': 'generation', **fields, 'result': CANDIDATE})
    assert out['cur'] is current
    assert ('Ready to submit once applied.' in out['text']) is current and ('Proposal ready' in out['text']) is current
    assert ('ok' in out['tone'].split()) is current and 'Best' not in out['text']


@pytest.mark.parametrize('result,words', [
    ({**CANDIDATE, 'optimality_proven': True}, 'Best proposal for these priorities'),
    ({**CANDIDATE, 'optimality_proven': False}, 'Proposal ready · a better one may exist'),
    ({**CANDIDATE, 'optimality_proven': None}, ''),
    ({**CANDIDATE, 'status': 'unknown_time_limit'}, ''),
    ({**CANDIDATE, 'status': 'candidate_with_gaps'}, ''),
    ({**CANDIDATE, 'status': 'requirements_conflict'}, ''),
    ({**CANDIDATE, 'validation': {'valid': False}}, ''),
    ({**CANDIDATE, 'diagnostic_proposal': True}, ''),
], ids=['OPTIMAL', 'FEASIBLE', 'unproven', 'UNKNOWN', 'with-gaps', 'INFEASIBLE', 'invalid', 'diagnostic'])
def test_the_proof_words_need_a_valid_non_diagnostic_candidate(client_modules, result, words):
    out = proof(client_modules, {'kind': 'generation', **CURRENCY['current'][0], 'result': result})
    assert out['words'] == words and ('Ready to submit' in out['text']) is bool(words)
    assert proof(client_modules, {'kind': 'generation', **CURRENCY['current'][0], 'diagnostic_proposal': True, 'result': CANDIDATE})['words'] == ''


def header(client_modules, job, reviewable=True):
    """app.ts panel header: readyWords(latest, reviewable, the rota's fingerprint) || the A4 label."""
    return run(client_modules, "console.log(JSON.stringify(m.readyWords(a.job,a.reviewable,'f')));", {'job': job, 'reviewable': reviewable})


NO_CHANGE = {**CANDIDATE, 'additions': [], 'removals': []}
CHANGED = {**CANDIDATE, 'additions': [{'shift_id': 's1'}], 'removals': []}


@pytest.mark.parametrize('state', list(CURRENCY))
def test_the_header_says_current_rota_ready_only_when_strictly_current(client_modules, state):
    """Zero changes: only a strictly current run says the current rota is ready; a re-checked one (revalidation_required
    or reconciliation ready, which the header does not call stale) falls back to the A4 "Ready for review" label."""
    fields, current = CURRENCY[state]
    assert header(client_modules, {'kind': 'generation', **fields, 'result': NO_CHANGE}) == ('Current rota is ready for review' if current else '')


@pytest.mark.parametrize('state', list(CURRENCY))
def test_the_header_proof_words_need_strict_currency_and_reviewability(client_modules, state):
    fields, current = CURRENCY[state]
    job = {'kind': 'generation', **fields, 'result': CHANGED}
    assert header(client_modules, job) == ('Proposal ready · a better one may exist' if current else '')
    assert header(client_modules, job, reviewable=False) == ''
    assert header(client_modules, {**job, 'result': {**CHANGED, 'optimality_proven': True}}) == ('Best proposal for these priorities' if current else '')
    assert header(client_modules, {**job, 'result': {**CHANGED, 'diagnostic_proposal': True}}) == ''
    assert header(client_modules, {**job, 'result': {**NO_CHANGE, 'validation': {'valid': False}}}) == ''


def tile(client_modules, summary, rota, strict=True):
    return run(client_modules, "const score=m.scoreTile(a.summary,a.strict);"
               "console.log(JSON.stringify(score&&{text:score.textContent,about:score.querySelectorAll('.link-button').length}));",
               {'summary': summary, 'rota': rota, 'strict': strict})


def test_a_run_without_its_own_score_never_shows_the_rotas_as_its_own(client_modules):
    rota = {'score': 99, 'uncapped_score': 99}
    out = tile(client_modules, {'score_saved': None, 'score': None}, rota)
    assert out == ''  # no Score tile: the saved draft's score is said in the saved draft's place (issue 4548)
    own = tile(client_modules, {'score_saved': {'score': 59, 'uncapped_score': 70.5}, 'score_before': {'score': 59, 'uncapped_score': 68}}, rota)
    assert own['about'] == 1 and '70.5' in own['text'] and '+2.5 from 68' in own['text'] and '99' not in own['text']


def test_a_run_the_rota_drifted_under_shows_no_score_of_its_own_and_no_change(client_modules):
    """maintenance's rule: a number that compares the run with the rota now is shown only for a strictly current run. Otherwise
    there is no Score tile: "from the saved rota now" would be false, and the draft's score is not the run's."""
    rota = {'score': 99, 'uncapped_score': 99}
    run_score = {'score_saved': {'score': 59, 'uncapped_score': 70.5}, 'score_before': {'score': 59, 'uncapped_score': 68}}
    assert tile(client_modules, run_score, rota, strict=False) == ''
    head = run(client_modules, "const f={...a.facts,scoreDelta:2.5};"
               "const text=o=>m.resultHead(f,{changes:3,scoreDelta:2.5,...o}).nodes.map(n=>n.textContent).join('|');"
               "console.log(JSON.stringify({current:text({strict:true}),drifted:text({strict:false})}));", {'facts': FACTS})
    assert 'vs now' in head['current'] and 'vs now' not in head['drifted'] and 'Changes3' in head['drifted']


def finding(code, person, display, severity='error', shift=None, **detail):
    return {'code': code, 'severity': severity, 'rule_id': None, 'shift_id': shift, 'person_id': person, 'start': None,
            'end': None, 'detail': {'display': display, **detail}}


def key(f):
    return '|'.join(str(f.get(k) or '') for k in ('code', 'rule_id', 'shift_id', 'person_id', 'start'))  # rota_summary.issue_key


PROPOSAL = [finding('TIME_OVERLAP', 'p1', '1 of 4'), finding('QUOTA_BELOW_MINIMUM', 'p2', '2 of 4'), finding('QUOTA_ABOVE_MAXIMUM', 'p3', '3 of 4')]


def cause(*found, level='must'):
    return {'id': 'c-' + '-'.join(f['code'] for f in found), 'level': level, 'checks': len(found), 'finding_keys': sorted({key(f) for f in found}),
            'sentence': 'Synthetic cause', 'meta': '', 'action': None, 'evidence': [], 'score_gain': None, 'rule_lines': [], 'acknowledgeable': False}


FINDINGS = "const g=await import(new URL('run_findings.js',a.modules).href),still=(job,f)=>g.runFindings(job,f,{person:x=>x,at:'panel'}).still;"


def test_issue_cards_and_still_to_fix_keep_their_badges_and_rows(client_modules):
    """The cards are the one issue list's (issue_marker.ts issueList replaced findings.ts issueCard in ), and
    Still to fix is the one next step: the top must-fix cause as its row, the rest counted (D76 run card, ).
    The cards keep the since badge; Still to fix has none (the per-cause since read the client's draftComparison)."""
    out = run(client_modules, f"const im=await import({json.dumps((client_modules/'issue_marker.js').as_uri())});"
              "const card=im.issueList([{severity:'error',words:'X',since:'changed'}]),plain=im.issueList([{severity:'error',words:'Y',detail:'d'}]);"
              + FINDINGS + "const facts={...a.facts,beforeCauses:[],afterCauses:a.causes},bare=still({id:'j',result:{}},facts);"
              "const q=(n,s)=>n.querySelectorAll(s).map(x=>x.textContent);"
              "console.log(JSON.stringify({card:q(card,'.issue-since'),cards:card.querySelectorAll('.issue-card').length+plain.querySelectorAll('.issue-card').length,"
              "plain:q(plain,'.issue-since'),rows:bare.querySelectorAll('[data-level=\"must\"]').length,rest:bare.querySelector('.fix-tail').children.filter(x=>!x.hidden).map(x=>x.textContent),"
              "bare:q(bare,'.issue-since')}));",
              {'facts': FACTS, 'causes': [cause(f) for f in PROPOSAL], 'modules': client_modules.as_uri() + '/'})
    assert out == {'card': ['Changed by this proposal'], 'cards': 2, 'plain': [], 'rows': 1, 'rest': ['1 of 3', 'Show all 3'],
                   'bare': []}


def test_the_saved_drafts_place_is_only_for_a_draft_and_never_says_a_score_that_is_out_of_date(client_modules):
    """app.ts savedDraft: the one way from a run into the draft's own Fix list. The draft's score is a claim only while the
    draft's own check is current; an archived or approved rota has no such place."""
    draft = {'id': 'w1', 'status': 'draft', 'content_revision': 4, 'validation_current': True, 'validation': {'score': {'score': 71}}}
    cases = [draft, {**draft, 'validation_current': False}, {**draft, 'archived_at': '2026-10-01'}, {**draft, 'status': 'approved'}]
    source = cut((client_modules / 'app.js').read_text(encoding='utf-8'), r'\n(function savedDraft\(.*?\n\})')
    got = run(client_modules, "const {el,badge,button}=await import(new URL('dom.js',a.modules).href),permits=()=>true,CAPABILITY={},"
              "shownScore=x=>x.score,issueList=()=>'',openIssues=()=>{};" + source
              + ";console.log(JSON.stringify(a.cases.map(workspace=>[null,3,4].map(applied=>{"
              "const n=savedDraft({workspace},{applied,score:true,close(){}});return n&&n.textContent;}))));",
              {'cases': cases, 'modules': client_modules.as_uri() + '/'})
    assert got == [
        ['In the saved draftScore 71Open Fix list', 'In the saved draftScore 71Changed sinceOpen Fix list', 'In the saved draftScore 71Open Fix list'],
        ['In the saved draftOpen Fix list', 'In the saved draftChanged sinceOpen Fix list', 'In the saved draftOpen Fix list'],
        ['', '', ''], ['', '', '']]


def test_who_may_read_the_drafts_fix_list_has_the_way_there_and_only_a_coordinator_the_fixes(client_modules):
    """What the run had to keep is shown with its fixes only to who may edit the draft, and only while it is still so there."""
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    source = cut(app, r'\n(const mayEditDraft = [^\n]*;)') + ''.join(cut(app, rf'\n(function {name}\(.*?\n\}})') + ';' for name in ('savedDraft', 'stillKept'))
    roles = ['coordinator', 'approver', 'programme_lead', 'auditor', 'staff', 'admin', 'credentialer']
    draft = {'workspace': {'id': 'w1', 'status': 'draft'}, 'shifts': [{'id': 's1', 'participants': [{'person_id': 'p1'}]}]}
    got = run(client_modules, "const {el,badge,button}=await import(new URL('dom.js',a.modules).href);let role='';const permits=(...c)=>c.includes(role),may=p=>a.grants[p].includes(role),"
              "CAPABILITY={COORDINATOR:'coordinator',APPROVER:'approver',PROGRAMME_LEAD:'programme_lead',AUDITOR:'auditor'},"
              "shownScore=x=>x.score,issueList=()=>el('p',{},'Pick someone else'),openIssues=()=>{};" + source
              + ";const said=a.roles.map(x=>{role=x;const n=savedDraft(a.draft,{close(){},kept:{}});return n&&n.textContent;});"
              "const kept=(shift_id,person_id,now=a.draft)=>stillKept(now,{shift_id,person_id});"
              "console.log(JSON.stringify({said,kept:[kept('s1','p1'),kept('s1','p2'),kept('s2','p1'),kept('s1','p1',null),stillKept(a.draft,undefined)]}));",
              {'roles': roles, 'draft': draft, 'grants': {'planning.draft': PERMISSIONS['planning.draft']}, 'modules': client_modules.as_uri() + '/'})
    reads = 'In the saved draftOpen Fix list'
    assert dict(zip(roles, got['said'])) == {'coordinator': reads + 'Pick someone else', 'approver': reads, 'programme_lead': reads,
                                             'auditor': reads, 'staff': '', 'admin': '', 'credentialer': ''}
    assert got['kept'] == [True, False, False, False, False]  # taken off, or the session gone, since the run: nothing to do


def test_changes_say_what_the_run_does_and_count_what_apply_counts(client_modules):
    """LIVE-24: Apply's number (app.ts changeCount) is the sum of the rows, a person put back on their session being one
    change. Each row says what the run does and on which days, never the problem it works on (issue 4548)."""
    at = lambda day: {'start': f'2026-10-0{day}T06:00:00Z', 'end': f'2026-10-0{day}T10:00:00Z'}
    on = lambda shift, person, day: {'shift_id': shift, 'participant': {'person_id': person, **at(day)}}
    off = lambda shift, person, day, reason: {'shift_id': shift, 'person_id': person, 'reason': reason, **at(day)}
    result = {'additions': [on('s1', 'p1', 5), on('s3', 'p3', 7), on('s4', 'p2', 8)], 'removals': [
        off('s1', 'p1', 5, 'Rebalanced automatic proposal'), off('s2', 'p2', 6, 'Known unavailability overlaps'),
        off('s4', 'p4', 8, 'Rebalanced automatic proposal')]}
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    source = cut(app, r"\n(const REBALANCED = [^\n]*;)") + ''.join(
        cut(app, rf'\n(function {name}\(.*?\n\}})') + ';' for name in ('changeCount', 'changeGroups'))
    got = run(client_modules, "const name=(_,x)=>x,dayName=x=>x,hours=()=>'',leaveLabel=()=>'away';" + source
              + "const g=await import(new URL('run_findings.js',a.modules).href),rows=g.runDid(changeGroups(a.result,[]));"
              "console.log(JSON.stringify({total:changeCount(a.result),none:g.runDid([]),counts:rows.querySelectorAll('.home-count').map(x=>Number(x.textContent)),"
              "said:rows.querySelectorAll('.home-need-text').map(x=>x.children.map(k=>k.textContent))}));",
              {'result': result, 'modules': client_modules.as_uri() + '/'})
    assert got == {'total': 5, 'none': '', 'counts': [2, 1, 1, 1], 'said': [
        ['places filled', 'Wed 7 Oct – Thu 8 Oct'], ['person taken off, on leave or away', 'Tue 6 Oct'],
        ['person taken off, to balance the work', 'Thu 8 Oct'], ['person kept, changed details', 'Mon 5 Oct']]}


def test_a_basic_scheduler_run_that_leaves_places_open_has_one_cause_to_fix(client_modules, h):
    """Counted from the proposal's own Fix list: one row, not a row per open place."""
    from apps.worker.main import process_one

    typ = h.configure('assignment_types', {'name': 'Synthetic crowd clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 60}]}})['record']['id']  # more people than the department has
    w = h.shift(h.workspace('One left open'), typ=typ, people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    created = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    job = h.get('coordinator', '/api/jobs/' + created['id'])['job']
    assert job['result']['fix_list_after']['summary']['places_open'] > 1  # many places, one cause
    got = run(client_modules, FINDINGS + "const f=m.runFacts(a),head=m.resultHead(f,{changes:1,scoreDelta:null}).nodes[1];"
              "const must=head.querySelectorAll('.auto-stat').find(x=>x.textContent.startsWith('Must fix'));"
              "console.log(JSON.stringify({must:must.textContent,tone:must.className,rows:still(a,f).querySelectorAll('[data-level=\"must\"]').length}));", {**job, 'modules': client_modules.as_uri() + '/'})
    assert got['must'].startswith('Must fix1') and 'err' in got['tone'].split() and got['rows'] == 1, got


def test_a_kept_absence_is_still_one_of_the_runs_own_causes(client_modules):
    """Its card, with what to do about it, is the saved draft's (app.ts savedDraft); the run's list keeps its count."""
    absence = {**finding('UNAVAILABLE', 'p1', '', shift='s1'), 'protected': True}
    result = {'issues': [absence], 'fix_list_after': {'summary': {**FACTS['after'], 'must': 2},
              'causes': [cause(PROPOSAL[1]), cause(absence)]}}
    out = run(client_modules,
              FINDINGS + "const f=m.runFacts(a),panel=still(a,f);"
              "console.log(JSON.stringify({code:f.keptAbsence?.code,rows:panel.querySelectorAll('[data-level=\"must\"]').length,"
              "more:panel.querySelector('.fix-tail').children[0].textContent}));", {'result': result, 'modules': client_modules.as_uri() + '/'})
    assert out == {'code': 'UNAVAILABLE', 'rows': 1, 'more': '1 of 2'}


@pytest.mark.parametrize(('issues', 'said'), [
    ([{'code': 'OUTSIDE_HOURS'}], 'Not run: the draft has 1 conflict the run must keep'),
    ([{'code': 'A'}, {'code': 'B'}], 'Not run: the draft has 2 conflicts the run must keep'),
    (None, 'Not run: the draft has conflicts the run must keep'),
])
def test_a_run_refused_before_the_solver_says_not_run_never_a_solver_error(client_modules, issues, said):
    """D-126: a pre-run refusal (cp_sat invalid_inputs) has no solver status, no "error" and no score."""
    job = {'kind': 'generation', 'result': {'status': 'invalid_inputs', 'issues': issues, 'stop_reason': 'failed'}}
    got = run(client_modules, "console.log(JSON.stringify(m.solverReceipt(a).textContent));", job)
    assert got == said
    for word in ('Solver status', 'error', 'score'):
        assert word not in got


def receipt(client_modules, result):
    return run(client_modules, "console.log(JSON.stringify(m.solverReceipt(a).textContent));",
               {'kind': 'generation', 'result': result})


def receipt_tip(client_modules, result):
    return run(client_modules, "const h=m.solverReceipt(a).querySelector('.icon-button');"
               "console.log(JSON.stringify(h?.dataset.tip||null));", {'kind': 'generation', 'result': result})


def test_finished_model_and_incomplete_proposal_have_distinct_status_labels(client_modules):
    result = {'status': 'candidate_with_gaps', 'solver_status': 'OPTIMAL',
              'search_stop': {'reason': 'model_proven'},
              'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'with_gaps', 'optimality_proven': False}}
    got = receipt(client_modules, result)
    assert 'Solver status: UNKNOWN' in got
    assert 'Proposal status:' not in got
    assert 'Stop reason: search finished, then the checks changed the proposal' in got and 'proven best' not in got
    assert "model ended OPTIMAL" in receipt_tip(client_modules, result)


@pytest.mark.parametrize('result', [
    {
        'status': 'candidate_with_gaps', 'solver_status': 'OPTIMAL',
        'search_stop': {'reason': 'optimal'},
        'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'with_gaps',
                               'strict_status': None, 'optimality_proven': False},
    },
    {
        'status': 'candidate_feasible', 'validation': {'valid': False}, 'solver_status': 'OPTIMAL',
        'search_stop': {'reason': 'optimal'},
        'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'with_gaps',
                               'strict_status': None, 'optimality_proven': False},
    },
], ids=['candidate-with-gaps', 'validation-failed'])
def test_solver_receipt_uses_unknown_final_outcome_for_diagnostic_candidates(client_modules, result):
    got = receipt(client_modules, result)
    assert 'Solver status: UNKNOWN' in got
    assert 'Proposal status:' not in got
    assert 'diagnostic model:' not in got
    assert 'Stop reason' not in got
    assert 'proven best' not in got
    tip = receipt_tip(client_modules, result)
    assert tip and 'OPTIMAL' in tip and 'not proven best' in tip


def test_solver_receipt_reports_needs_more_time_as_unknown_with_diagnostic_model(client_modules):
    result = {
        'status': 'needs_more_time', 'solver_status': 'FEASIBLE',
        'search_stop': {'reason': 'time_limit'},
        'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'with_gaps',
                               'strict_status': None, 'optimality_proven': False},
    }
    got = receipt(client_modules, result)
    assert 'Solver status: UNKNOWN' in got
    assert 'Proposal status:' not in got
    assert 'diagnostic model:' not in got
    assert 'search time used up' in got
    tip = receipt_tip(client_modules, result)
    assert tip and 'FEASIBLE' in tip and 'not proven best' in tip


def test_solver_receipt_reports_requirements_conflict_without_diagnostic_model(client_modules):
    got = receipt(client_modules, {
        'status': 'requirements_conflict', 'solver_status': 'INFEASIBLE',
        'search_stop': {'reason': 'conflict'},
        'generation_outcome': {'status': 'INFEASIBLE', 'candidate': 'none',
                               'strict_status': 'INFEASIBLE', 'optimality_proven': False},
    })
    assert 'Solver status: INFEASIBLE' in got
    assert 'Stop reason: rules conflict' in got
    assert 'diagnostic model:' not in got


def stages(client_modules, result):
    """The receipt's overall badge, its text and each stage row: number, hidden from assistive tech, name, stop clause,
    badge class and words."""
    return run(client_modules, "const r=m.solverReceipt(a),ol=r.querySelector('.stage-receipt');"
               "console.log(JSON.stringify({status:r.querySelector('.badge').className,text:r.textContent,"
               "rows:ol&&ol.children.map(li=>{const [n,name,b]=li.children;"
               "return [n.textContent,n.getAttribute('aria-hidden'),name._t,name.children[0]?.textContent??'',b?.className??'',b?.textContent??''];})}));",
               {'kind': 'generation', 'result': result})


def row(name, status, proven=False, stalled=False, **extra):
    return {'name': name, 'value': 0, 'proven_optimal': proven, 'stopped_without_improvement': stalled,
            'search_status': status, **extra}


def test_receipt_lists_each_stage_in_search_order_with_the_proof_the_engine_recorded(client_modules):
    from packages.contracts.schemas import GENERATION_STOP_REASONS as STOP
    got = stages(client_modules, {
        'status': 'candidate_feasible', 'solver_status': 'FEASIBLE', 'workers': 8, 'score': 75,
        'search_stop': {'reason': 'operator_stop', 'search_seconds': 90, 'detail': ''},
        'objectives': [row('coverage', 'OPTIMAL', proven=True), row('fill:mandatory_quota:3', 'FEASIBLE'),
                       row('desired_coverage', 'FEASIBLE', stalled=True),
                       row('staffing', 'FEASIBLE', search={'stop_reason': 'slice_limit'}),
                       row('weighted_prefix', 'OPTIMAL'), row('weighted', 'FEASIBLE'),
                       row('later_stage', 'NOT_RUN')]})
    better = ['badge warn', 'A better one may exist']
    assert got['rows'] == [
        ['1', 'true', 'Required cover', '', 'badge ok', 'Best proven'],  # proven: the badge says it, once
        ['2', 'true', 'Minimum quotas · order 3', STOP['time_limit'], *better],  # CP-SAT FEASIBLE: its time ran out
        ['3', 'true', 'Desired cover', STOP['plateau'], *better],
        ['4', 'true', 'Requested work', STOP['time_limit'], *better],
        ['5', 'true', 'Schedule score, largest losses', '', *better],  # OPTIMAL in a shortlist is no proof: no clause
        ['6', 'true', 'Schedule score', STOP['operator_stop'], *better],  # the last stage searched takes the run's stop
        ['7', 'true', 'later stage', '', '', ''],  # not run: no clause and no proof claimed (issue 2469)
    ]
    assert 'worker' not in got['text'].lower() and '8' not in got['text']
    assert got['text'].startswith('Solver status: FEASIBLE · Stop reason: ')


def test_receipt_names_fixed_and_ordinal_fill_stages(client_modules):
    got = stages(client_modules, {
        'status': 'candidate_feasible', 'solver_status': 'OPTIMAL',
        'objectives': [row('fill:fixed:mandatory_cover', 'OPTIMAL', proven=True),
                       row('fill:fixed:desired', 'OPTIMAL', proven=True),
                       row('fill:trainee_places:10:2', 'OPTIMAL', proven=True)]})
    assert [entry[2] for entry in got['rows']] == [
        'Required cover · fixed', 'Desired cover · fixed', 'trainee places · order 10 · place 2',
    ]


@pytest.mark.parametrize(('reason', 'status', 'stage_words', 'fair_words'), [
    ('failed', 'INFEASIBLE', 'solver inconsistency (INFEASIBLE)', 'solver inconsistency'),
    ('time_limit', 'UNKNOWN', 'search time used up', 'the search time ran out'),
])
def test_run_details_distinguish_a_fair_share_solver_inconsistency_from_a_timeout(
        client_modules, reason, status, stage_words, fair_words):
    from packages.contracts.schemas import GENERATION_STOP_REASONS

    result = {'status': 'candidate_feasible', 'solver_status': 'FEASIBLE',
              'search_stop': {'reason': reason}, 'fair_share_search': {'stop_reason': reason},
              'objectives': [row('weighted', status, search={'stop_reason': reason},
                                 solver_inconsistency=status == 'INFEASIBLE')]}
    got = stages(client_modules, result)
    assert got['text'].startswith(f'Solver status: FEASIBLE · Stop reason: {GENERATION_STOP_REASONS[reason]}')
    assert got['rows'][0][3] == stage_words
    assert run(client_modules, 'console.log(JSON.stringify(m.fairShareStopWords(a.fair_share_search.stop_reason)));',
               result) == fair_words


@pytest.mark.parametrize(('status', 'proven', 'words'), [
    ('OPTIMAL', True, ['badge neutral', 'Best proven']), ('FEASIBLE', False, ['badge warn', 'A better one may exist']),
    ('INFEASIBLE', False, ['', '']), ('UNKNOWN', False, ['', ''])])
def test_a_stage_claims_only_the_proof_its_own_status_gives(client_modules, status, proven, words):
    got = stages(client_modules, {'status': 'candidate_with_gaps', 'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'with_gaps'},
                                  'objectives': [row('weighted', status, proven=proven)]})
    assert got['rows'][0][4:] == words  # never green for a proposal that is not valid
    assert ('A better one may exist' in got['text']) is (status == 'FEASIBLE')


@pytest.mark.parametrize(('result', 'status'), [
    ({'status': 'requirements_conflict', 'search_stop': {'reason': 'conflict'}}, 'INFEASIBLE'),
    ({'status': 'needs_more_time', 'search_stop': {'reason': 'time_limit'}}, 'UNKNOWN')])
def test_a_run_that_placed_nothing_lists_no_stage_and_no_score_row(client_modules, result, status):
    # Issue 2469: the stages after an unproven cover were not run and measured no schedule (value None).
    got = stages(client_modules, {**result, 'solver_status': status, 'change_count': 0,
                                  'generation_outcome': {'status': status, 'candidate': 'none', 'optimality_proven': False},
                                  'objectives': [{**row('desired_coverage', 'NOT_RUN'), 'value': None},
                                                 {**row('weighted', 'NOT_RUN'), 'value': None}]})
    assert got['text'].startswith(f'Solver status: {status}') and 'no score: nothing placed' in got['text']
    assert got['rows'] is None
    assert 'Schedule score' not in got['text'] and 'better one may exist' not in got['text'].lower()


@pytest.mark.parametrize(('status', 'tone'), [
    ('OPTIMAL', 'ok'), ('FEASIBLE', 'warn'), ('INFEASIBLE', 'err'),
    ('MODEL_INVALID', 'err'), ('UNKNOWN', 'neutral'),
])
def test_receipt_badges_the_true_cp_sat_status(client_modules, status, tone):
    got = stages(client_modules, {'status': 'candidate_feasible', 'solver_status': status,
                                  'generation_outcome': {'status': status}})
    assert got['status'] == 'badge ' + tone
    assert got['rows'] is None  # a result without stage rows lists none
    assert got['text'].startswith(f'Solver status: {status}')


@pytest.mark.parametrize('result', [
    {
        'status': 'model_invalid', 'solver_status': 'MODEL_INVALID', 'change_count': 0,
        'search_stop': {'reason': 'failed'},
        'generation_outcome': {
            'status': 'MODEL_INVALID', 'candidate': 'none', 'optimality_proven': False,
        },
    },
    {
        'status': 'model_invalid', 'solver_status': 'MODEL_INVALID', 'change_count': 0,
        'search_stop': {'reason': 'failed'},
        'generation_outcome': {
            'status': 'UNKNOWN', 'candidate': 'none', 'optimality_proven': False,
        },
    },
    {
        'status': 'model_invalid', 'solver_status': 'UNKNOWN', 'change_count': 0,
        'search_stop': {'reason': 'failed'},
        'generation_outcome': {
            'status': 'UNKNOWN', 'candidate': 'none', 'optimality_proven': False,
        },
    },
    {
        'status': 'model_invalid', 'solver_status': 'MODEL_INVALID', 'change_count': 0,
        'search_stop': {'reason': 'failed'},
    },
], ids=['canonical', 'legacy-unknown-outcome', 'legacy-unknown-model', 'no-outcome'])
def test_solver_receipt_preserves_model_invalid_without_collapsing_to_unknown(
        client_modules, result):
    got = stages(client_modules, result)
    assert got['status'] == 'badge err'
    expected = (
        'Solver status: MODEL_INVALID · Stop reason: stopped by an error'
        ' · no score: nothing placed'
    )
    assert got['text'].startswith(expected)
    assert receipt_tip(client_modules, result) is None


def test_solver_receipt_reports_valid_feasible_without_proven_best(client_modules):
    job = {'kind': 'generation', 'input_fingerprint': 'f', 'result_stale': False, 'currency': 'current', 'result': {
        'status': 'candidate_feasible', 'validation': {'valid': True}, 'solver_status': 'OPTIMAL',
        'optimality_proven': False,
        'additions': [{'shift_id': 's1'}], 'removals': [],
        'search_stop': {'reason': 'optimal'},
        'generation_outcome': {'status': 'FEASIBLE', 'candidate': 'valid',
                               'strict_status': None, 'optimality_proven': False},
    }}
    got = receipt(client_modules, job['result'])
    assert 'Solver status: FEASIBLE' in got
    assert 'Proposal status:' not in got
    tip = receipt_tip(client_modules, job['result'])
    assert tip and 'OPTIMAL' in tip and 'not proven best' in tip
    assert 'diagnostic model:' not in got
    assert 'proven best' not in got
    assert header(client_modules, job) == 'Proposal ready \u00b7 a better one may exist'
    assert 'proven best' not in header(client_modules, job)


def test_valid_feasible_header_never_says_proven_best_when_model_was_optimal(client_modules):
    job = {'kind': 'generation', 'input_fingerprint': 'f', 'result_stale': False, 'currency': 'current', 'result': {
        'status': 'candidate_feasible', 'validation': {'valid': True}, 'solver_status': 'OPTIMAL',
        'optimality_proven': False,
        'additions': [{'shift_id': 's1'}], 'removals': [],
        'search_stop': {'reason': 'optimal'},
        'generation_outcome': {'status': 'FEASIBLE', 'candidate': 'valid',
                               'strict_status': None, 'optimality_proven': False},
    }}
    assert header(client_modules, job) == 'Proposal ready \u00b7 a better one may exist'
    assert 'proven best' not in header(client_modules, job)


def test_solver_receipt_reports_valid_optimal_as_proven_best(client_modules):
    """The status verbatim; the proof sentence once, behind its "?" (Quiet screens)."""
    result = {
        'status': 'candidate_feasible', 'validation': {'valid': True}, 'solver_status': 'OPTIMAL',
        'search_stop': {'reason': 'optimal'},
        'generation_outcome': {'status': 'OPTIMAL', 'candidate': 'valid',
                               'strict_status': None, 'optimality_proven': True},
    }
    got = receipt(client_modules, result)
    assert got.startswith('Solver status: OPTIMAL') and 'Stop reason' not in got and 'proven best' not in got
    assert receipt_tip(client_modules, result) == 'Proven best for these priorities.'


def test_solver_receipt_falls_back_to_model_status_without_generation_outcome(client_modules):
    result = {'status': 'candidate_feasible', 'solver_status': 'OPTIMAL', 'search_stop': {'reason': 'optimal'}}
    assert receipt(client_modules, result).startswith('Solver status: OPTIMAL')
    assert receipt_tip(client_modules, result) == 'Proven best for these priorities.'
    # Any other status keeps its words in the line: nothing is moved out of sight beside a result that is not proven.
    assert 'Stop reason: search time used up' in receipt(client_modules, {**result, 'solver_status': 'FEASIBLE', 'search_stop': {'reason': 'time_limit'}})


def test_unchanged_run_explains_when_kept_existing_assignments_blocked_improvement(client_modules):
    got = run(client_modules, """
const keptJob = {kind: 'generation', effective_options: {mode: 'fill_gaps'}, result: {status: 'candidate_feasible'}};
const rebalanceJob = {kind: 'generation', effective_options: {mode: 'rebalance'}, result: {status: 'candidate_feasible'}};
const groupKept = {kind: 'generation', generation_scope: {protection: 'keep_existing'}, result: {status: 'candidate_with_gaps'}};
const groupRebalance = {kind: 'generation', generation_scope: {protection: 'rebalance_selected'}, result: {status: 'candidate_with_gaps'}};
const facts = m.runFacts({
  kind: 'generation',
  result: {
    status: 'candidate_feasible',
    generation_outcome: {status: 'UNKNOWN', candidate: 'valid', optimality_proven: false},
    fix_list_before: {summary: {must: 0, could: 3, places_open: 0}, causes: []},
    fix_list_after: {summary: {must: 0, could: 3, places_open: 0}, causes: []},
  },
});
const headKept = m.resultHead(facts, {changes: 0, scoreDelta: 0, kept: true});
const headFree = m.resultHead(facts, {changes: 0, scoreDelta: 0, kept: false});
console.log(JSON.stringify({
  keptFlags: [m.keptExisting(keptJob), m.keptExisting(rebalanceJob), m.keptExisting(groupKept), m.keptExisting(groupRebalance)],
  whyKept: m.nothingWhy(keptJob.result, m.keptExisting(keptJob)),
  whyRebalance: m.nothingWhy(rebalanceJob.result, m.keptExisting(rebalanceJob)),
  headKept: headKept.nodes[0].textContent,
  headFree: headFree.nodes[0].textContent,
}));
""", None)
    assert got['keptFlags'] == [True, False, True, False]
    assert 'Existing assignments were kept' in got['whyKept']
    assert 'Keep existing assignments' in got['whyKept']
    assert got['whyRebalance'] == 'No change would improve this rota under the current rules and priorities.'
    assert 'Existing assignments were kept' in got['headKept']
    assert 'Keep existing assignments' in got['headKept']
    assert 'Every place is filled' in got['headFree']


def test_a_run_continued_past_a_conflict_counts_its_rules_broken(client_modules):
    texts = run(client_modules, "console.log(JSON.stringify(a.map(r=>m.breaksNote(r)?.textContent ?? '')));", [
        {'on_conflict': 'continue_flagged', 'breaks': [{}]}, {'on_conflict': 'continue_flagged', 'breaks': [{}, {}]},
        {'on_conflict': 'report', 'breaks': [{}]}])
    # Counted as rule conflicts: the Must fix tile beside it counts something else (#2270).
    assert texts == ['Continued past 1 rule conflict · each blocks publishing until fixed',
                     'Continued past 2 rule conflicts · each blocks publishing until fixed', '']


def test_a_capacity_cause_without_a_total_names_its_requirements_not_the_engine_note(client_modules):
    named = ('These requirements cannot all be met together with eligibility, availability and the other mandatory '
             'rules: Night cover (line 1, minimum), Weekly cap (line 2, maximum)')
    cause = {'message': named, 'requirements': [{'kind': 'policy', 'rule_id': 'r1', 'name': 'Night cover'},
                                                {'kind': 'policy', 'rule_id': 'r2', 'name': 'Weekly cap'}],
             'evidence': {'complete': False, 'basis': 'not_established', 'required_places': None, 'maximum_possible': None,
                          'message': 'These named requirements conflict; a staffing total has not been established.'},
             'decisions': []}
    got = run(client_modules, """
        const h={ruleName:id=>id,person:id=>id,clinic:()=>'',openRule:()=>{},eligibility:()=>{},workspace:{id:'w',revision:1},done:async()=>{}};
        console.log(JSON.stringify(m.clashCard(a,h).querySelector('.clash-math').textContent));
    """, {'proven': True, 'causes': [cause]})
    assert got == named
    assert 'staffing total' not in got


CAP = {'kind': 'propose_cap_change', 'rule_id': 'cap', 'line': 2, 'person_ids': ['p1'], 'starts_on': '2026-10-05', 'ends_on': '2026-10-06'}
CLASHES = {'proven': True, 'strict_status': 'INFEASIBLE', 'causes': [
    {'message': 'Night cover and Weekly cap cannot both be met', 'evidence': {'complete': False}, 'service_ids': ['c1'],
     'requirements': [{'kind': 'policy', 'rule_id': 'cover', 'name': 'Night cover', 'safety': True}, {'kind': 'policy', 'rule_id': 'cap', 'name': 'Weekly cap'}],
     'decisions': [CAP, {**CAP, 'kind': 'person_exception'}, {'kind': 'leave_open'}, {'kind': 'review_eligibility', 'person_ids': ['p1', 'p2']},
                   {'kind': 'open_rule', 'rule_id': 'cover', 'line': 0}, {'kind': 'open_rule', 'rule_id': 'cap', 'line': 2}]},
    *({'message': f'More cause {n}', 'evidence': {'complete': False}, 'requirements': [{'kind': 'policy', 'rule_id': 'cap', 'name': 'Weekly cap'}],
       'decisions': [first, {'kind': 'open_rule', 'rule_id': 'cap'}]}
      for n, first in enumerate([CAP, {**CAP, 'kind': 'person_exception'}, {'kind': 'leave_open'}]))]}


def call(source, start):
    """The whole call that begins at `start`: up to its closing bracket."""
    at, depth = source.index(start) + len(start), 1
    for end in range(at, len(source)):
        depth += {'(': 1, ')': -1}.get(source[end], 0)
        if not depth:
            return source[source.index(start):end + 1], source[end + 1:]


def test_only_who_may_change_the_draft_gets_a_control_that_changes_it_on_the_clash_card(client_modules):
    """The card's three callers in app.ts (a proposal's review, the results window, the panel of a run without a proposal),
    each as compiled, for the permission the server asks (planning.draft), and for the pages the person may open."""
    rest = (client_modules / 'app.js').read_text(encoding='utf-8')
    app, callers = rest, []
    while 'clashCard(facts.conflict' in rest:
        found, rest = call(rest, 'clashCard(')
        callers.append(found)
    assert len(callers) == 3 and all('clashHooks(' in one and 'mayEdit' not in one for one in callers)  # clashHooks alone decides
    source = cut(app, r'\n(const mayEditDraft = [^\n]*;)') + cut(app, r'\n(function clashHooks\(.*?\n\})')
    draft = {'workspace': {'id': 'w1', 'revision': 1, 'status': 'draft'}, 'shifts': []}
    people = [(True, draft, True), (False, draft, True), (False, draft, False), (True, {**draft, 'workspace': {**draft['workspace'], 'status': 'approved'}}, True)]
    # The relax form sets one class by a condition and says beside its button why it is held: both unknown to the shared fake page.
    toggle = ("const list=Object.getOwnPropertyDescriptor(N.prototype,'classList').get;Object.defineProperty(N.prototype,'classList',{get(){"
              "const l=list.call(this);return {...l,toggle:(c,on)=>on?l.add(c):l.remove(c)};}});"
              "N.prototype.after=function(n){const p=this.parentElement;if(!p)return;n.remove();n.parentElement=p;p.kids.splice(p.kids.indexOf(this)+1,0,n);};")
    got = run(client_modules, toggle + "const {el,button}=await import(new URL('dom.js',a.modules).href),clashCard=m.clashCard,facts={conflict:a.conflict};let edits=false,pages=false;"
              "const may=p=>{if(p!=='planning.draft')throw Error(p);return edits;},allowed=()=>pages,find=(k,id)=>({name:'Rule '+id}),name=(k,id)=>k+' '+id,"
              "openRuleSource=async()=>{},openFiltered=()=>{},navigate=()=>{},setUpRun=()=>{},refresh=async()=>{},reportError=()=>{},fillRest=()=>{},latest={},close=()=>{},"
              "findingDays=()=>({day:'2026-10-05',until:'2026-10-05'}),zone=()=>'UTC',exceptionButton=()=>button('Allow an exception…',()=>{});" + source
              + ";const read=n=>({text:n.textContent,controls:n.all().filter(x=>['button','input','textarea','select'].includes(x.tag)&&!('help' in x.dataset)).map(x=>x.tag==='button'?x.textContent:x.tag),"
              "headings:n.all().filter(x=>x.tag==='h3').map(x=>x.textContent),empty:n.all().filter(x=>['ul','section','li'].includes(x.tag)&&!x.textContent).length});"
              "console.log(JSON.stringify(a.people.map(([e,data,p])=>{edits=e;pages=p;const now=data,rota=data,applied=false,o={strict:false},stale='x',act=true;return ["
              + ','.join(f'read({one})' for one in callers) + "];})));",
              {'conflict': CLASHES, 'people': people, 'modules': client_modules.as_uri() + '/'})
    changing = {'Relax for this rota', 'Allow for this rota…', 'Allow an exception…', 'Leave as open place', 'Run again', 'input', 'textarea', 'select'}
    editor, reader, closed_off, approved = got
    for card in editor:
        assert {'Relax for this rota', 'Allow for this rota…', 'Allow an exception…', 'Open People', 'textarea'} <= set(card['controls'])
        assert 'What you can do' in card['headings']
    assert ['Run again' in card['controls'] for card in editor] == [True, True, False]  # where the draft is another than the run read
    assert ['Leave as open place' in card['controls'] for card in editor] == [False, False, True]  # where a run can start
    for card in [*reader, *closed_off, *approved]:  # no right, no pages either, or a rota that is no draft any more
        assert not changing & set(card['controls']), card['controls']
        for cause in ('Night cover and Weekly cap cannot both be met', 'More cause 0', 'More cause 1', 'More cause 2', 'is a safety rule'):
            assert cause in card['text']
        assert not re.search('choose|What you can do|Relax|Allow|Leave as open', card['text'], re.I)
        assert card['headings'] == ['3 more causes'] and card['empty'] == 0
    for card in [*reader, *approved]:
        assert set(card['controls']) == {'Open People', 'Rule cover · line 1', 'Rule cap · line 3', 'Open rule'}
    assert all(card['controls'] == [] for card in closed_off)  # a link only where the person may open its page


def test_a_named_conflict_says_the_limit_of_its_proof_and_a_timed_out_one_its_unknown_cause(client_modules):
    # The words are the server's (solver_diagnostics.py): the card shows them, never its own.
    boundary = 'The listed requirements are enough to conflict. They may not be the only cause.'
    unknown = ('The strict requirements cannot all be met. The cause is unknown: the check ran out of time before it '
               'could name the rules involved.')
    rules = [{'kind': 'policy', 'rule_id': 'r1', 'name': 'Night cover'}, {'kind': 'policy', 'rule_id': 'r2', 'name': 'Weekly cap'}]
    named = {'strict_status': 'INFEASIBLE', 'proven': True, 'message': 'These rules cannot all be met.', 'boundary': boundary,
             'causes': [{'message': 'Night cover and Weekly cap cannot both be met', 'requirements': rules,
                         'evidence': {'complete': False}, 'decisions': []}]}
    timed = {'strict_status': 'INFEASIBLE', 'explanation_status': 'UNKNOWN', 'proven': False, 'message': unknown,
             'boundary': boundary, 'causes': [], 'timing': {'stop_reason': 'allowance_exhausted'}}
    got = run(client_modules, """
        const h={ruleName:id=>id,person:id=>id,clinic:()=>'',openRule:()=>{},eligibility:()=>{},workspace:{id:'w',revision:1},done:async()=>{}};
        const card=c=>{const n=m.clashCard(c,h);return {text:n.textContent,bound:n.querySelector('.clash-bound')?.textContent??null};};
        const head=c=>m.resultHead({...a.facts,conflict:c,outcome:{candidate:'none'}},{changes:0,scoreDelta:null}).nodes[0].textContent;
        console.log(JSON.stringify({named:card(a.named),timed:card(a.timed),timedHead:head(a.timed)}));
    """, {'named': named, 'timed': timed, 'facts': FACTS})
    assert got['named']['bound'] == boundary
    # Timed out: the strict result stands ("can't all be met") and the cause is said to be unknown; no proof limit for
    # a group that was never named, and no promise that it will be named later.
    assert got['timed'] == {'text': unknown, 'bound': None}
    assert 'The rules can’t all be met' in got['timedHead'] and 'not been identified' not in got['timedHead']


def test_allocation_quality_holds_explain_worsening_and_missing_evidence(client_modules):
    result = run(client_modules, """console.log(JSON.stringify(a.map(r=>[
        m.allocationQualityHeld(r), m.allocationQualityWords(r.allocation_quality)
    ])));""", [
        {'status': 'allocation_quality_held', 'allocation_quality': [{'decision': 'over_limit'}]},
        {'status': 'allocation_quality_held', 'allocation_quality': [{'decision': 'missing_measurement'}]},
        {'status': 'unresolved'},
    ])
    assert result[0][0] and 'further from an advisory quota' in result[0][1] and 'Choose other changes' in result[0][1]
    assert result[1][0] and 'could not be checked' in result[1][1]
    assert result[2][0] is False


NONE_FIT = 'None of its changes fit the rota as it is now. Run auto-schedule again for the current rota.'


def test_a_timed_out_safe_subset_check_says_it_ran_out_of_time_not_that_nothing_fits(client_modules):
    """Apply's safe-subset check that reached its time allowance (the receipt's reconciliation_allowance_exhausted) never
    claims that none of the changes fit; the partial line says the time ran out for the changes it left out."""
    words = run(client_modules, "console.log(JSON.stringify(a.map(r=>m.nothingAppliedWords(r))));", [
        {'reconciliation': {'status': 'unresolved'}},
        {'reconciliation': {'status': 'unresolved', 'reconciliation_allowance_exhausted': False}},
        {'reconciliation': {'status': 'unresolved', 'reconciliation_allowance_exhausted': True}},
        {'reconciliation': {'status': 'content_conflict', 'reconciliation_allowance_exhausted': True}}])
    assert words[0] == words[1] == ['Nothing was applied', NONE_FIT]
    for said in words[2:]:
        assert said[0] == 'Nothing was applied'
        assert 'ran out of time' in said[1] and said[1] != NONE_FIT
    job = {'result': {'additions': [{'participant': {'person_id': 'p1'}}, {'participant': {'person_id': 'p2'}}],
                      'removals': []}}

    def partial_line(exhausted):
        rec = {'status': 'partial', 'addition_indexes': [0], 'removal_indexes': [], 'changed_facts': [],
               'conflicting_placements': [], 'reconciliation_allowance_exhausted': exhausted}
        return run(client_modules, "const o=m.inputsChanged(a.job,a.facts,{person:()=>'',session:()=>''});"
                   "console.log(JSON.stringify(o.nodes[o.nodes.length-1].textContent));",
                   {'job': job, 'facts': {**FACTS, 'reconciliation': rec}})
    complete = partial_line(False)
    assert '1 of 2 changes still fit' in complete and '1 is left out.' in complete
    assert 'ran out of time' not in complete
    late = partial_line(True)
    assert '1 of 2 changes still fit' in late and '1 is left out.' in late
    assert 'The check ran out of time, so it was not applied and may still fit.' in late


def test_cleared_must_fix_banner_omits_all_for_singular_count_and_keeps_it_for_plural(client_modules):
    """Issue 2967: drop 'all' for 1 cleared must-fix cause, keep 'all' for 2 or more."""
    one = {**FACTS, 'before': {**FACTS['before'], 'must': 1}}
    two = {**FACTS, 'before': {**FACTS['before'], 'must': 2}}
    out = run(client_modules, """
        const read = facts => m.resultHead(facts, {changes: 1, scoreDelta: null, optimality: 'Best proposal for these priorities'}).nodes[0].querySelector('.auto-outcome-text').children[0].textContent;
        console.log(JSON.stringify({one: read(a.one), two: read(a.two)}));
    """, {'one': one, 'two': two})
    assert out == {
        'one': 'Better: 1 must-fix cause cleared',
        'two': 'Better: all 2 must-fix causes cleared',
    }


def test_inputs_changed_offers_clickable_actions_for_remaining_facts_and_omitted_placements(client_modules):
    """More than 8 changed facts and more than 3 omitted/conflicting placements expose clickable buttons to open paged
    lists; <=8 facts and <=3 conflicts render no remaining buttons."""
    additions = [{'shift_id': f's{i}', 'participant': {'person_id': f'p{i}'}} for i in range(10)]
    facts_12 = [{'kind': 'wish', 'change': 'added', 'person_id': f'p{i}', 'person_name': f'Person {i}',
                 'starts_on': '2026-10-06', 'ends_on': '2026-10-06'} for i in range(12)]
    conflicts_5 = [{'bundle_id': f'b{i}', 'shift_id': f's{i}', 'person_ids': [f'p{i}'],
                    'addition_indexes': [i], 'removal_indexes': [], 'code': 'MANDATORY_CONFLICT', 'findings': []}
                   for i in range(5)]
    out = run(client_modules, """
        N.prototype.addEventListener = function(ev, fn) { (this._ev ??= {})[ev] = fn; };
        const click = n => n._ev?.click?.();
        const calls = [];
        const hooks = {
            person: id => 'Staff ' + id,
            session: id => 'Session ' + id,
            openChangedFacts: () => calls.push('facts'),
            openConflictingPlacements: () => calls.push('conflicts'),
        };
        const over = m.inputsChanged(a.job, {...a.facts, reconciliation: a.over}, hooks);
        const buttons = over.nodes.flatMap(n => n.querySelectorAll('.link-button'));
        for (const b of buttons) click(b);
        const list = over.nodes.find(n => n.className.split(' ').includes('changed-list'));
        const metaOnly = m.inputsChanged(a.job, {...a.facts, reconciliation: a.metaOnly}, hooks);
        const metaButtons = metaOnly.nodes.flatMap(n => n.querySelectorAll('.link-button')).map(b => b.textContent);
        const small = m.inputsChanged(a.job, {...a.facts, reconciliation: a.small}, hooks);
        const smallButtons = small.nodes.flatMap(n => n.querySelectorAll('.link-button')).map(b => b.textContent);
        console.log(JSON.stringify({
            inlineFacts: list.children.length,
            buttons: buttons.map(b => b.textContent),
            calls,
            metaButtons,
            smallButtons,
        }));
    """, {
        'job': {'id': 'job-1', 'result': {'additions': additions, 'removals': []}},
        'facts': FACTS,
        'over': {'status': 'partial', 'addition_indexes': [0, 1, 2, 3, 4], 'removal_indexes': [],
                 'changed_facts': facts_12, 'changed_fact_count': 12,
                 'conflicting_placements': conflicts_5, 'conflicting_placement_count': 5},
        'metaOnly': {'status': 'partial', 'addition_indexes': [0, 1, 2, 3, 4], 'removal_indexes': [],
                     'changed_facts': [], 'changed_fact_count': 12,
                     'conflicting_placements': [], 'conflicting_placement_count': 5},
        'small': {'status': 'partial', 'addition_indexes': [0, 1, 2, 3, 4, 5, 6], 'removal_indexes': [],
                  'changed_facts': facts_12[:8], 'changed_fact_count': 8,
                  'conflicting_placements': conflicts_5[:3], 'conflicting_placement_count': 3},
    })
    assert out['inlineFacts'] == 8
    assert out['buttons'] == ['Show 4 more changes', 'Show 2 more omitted placements']
    assert out['calls'] == ['facts', 'conflicts']
    assert out['metaButtons'] == ['Show all 12 changes', 'Show all 5 omitted placements']
    assert out['smallButtons'] == []


def test_pre_apply_drift_action_and_reconciliation_page_readers(client_modules):
    """Pre-Apply drifted proposals expose a separate action beside driftNote (leaving .auto-stale text intact),
    and both paged endpoint readers build the exact query strings and normalize server responses."""
    out = run(client_modules, """
        N.prototype.addEventListener = function(ev, fn) { (this._ev ??= {})[ev] = fn; };
        let opened = 0;
        const driftedJob = {id: 'job/1', currency: 'revalidation_required', reconciliation: null};
        const currentJob = {id: 'job-2', currency: 'current', reconciliation: null};
        const note = m.driftNote(driftedJob);
        const action = m.driftChangesAction(driftedJob, () => { opened++; });
        action.querySelector('.link-button')._ev.click();
        const none = m.driftChangesAction(currentJob, () => { opened++; });
        const paths = [];
        const reader = async path => {
            paths.push(path);
            if (path.includes('/input-changes')) {
                return {changes: [{kind: 'wish', change: 'added'}], total: 30, offset: 25, limit: 25, has_more: false,
                        attribution_complete: true, current_fingerprint: 'fp-2'};
            }
            if (path.includes('section=conflicting_placements')) {
                return {receipt_id: 'rec-1', conflicting_placements: [{bundle_id: 'b1', shift_id: 's1', code: 'CONTENT_CONFLICT', addition_indexes: [0], removal_indexes: []}],
                        total: 28, offset: 25, limit: 25, has_more: false};
            }
            return {receipt_id: 'rec-1', changed_facts: [{kind: 'shifts', change: 'changed'}],
                    total: 30, offset: 0, limit: 25, has_more: true};
        };
        const pre = await m.readInputChanges('job/1', 25, 25, reader);
        const factsPage = await m.readReconciliationPage('job-1', 'changed_facts', 0, 25, reader);
        const conflictsPage = await m.readReconciliationPage('job-1', 'conflicting_placements', 25, 25, reader);
        console.log(JSON.stringify({
            staleText: note.textContent,
            actionText: action.textContent,
            opened,
            none,
            paths,
            pre,
            factsPage,
            conflictsPage,
        }));
    """, None)
    assert out['staleText'] == 'The rota changed since this run · Apply checks it against the current rota first'
    assert out['actionText'] == 'See what changed'
    assert out['opened'] == 1
    assert out['none'] == ''
    assert out['paths'] == [
        '/api/jobs/job%2F1/input-changes?offset=25&limit=25',
        '/api/jobs/job-1/reconciliation?section=changed_facts&offset=0&limit=25',
        '/api/jobs/job-1/reconciliation?section=conflicting_placements&offset=25&limit=25',
    ]
    assert out['pre']['total'] == 30 and out['pre']['has_more'] is False and len(out['pre']['rows']) == 1
    assert out['factsPage']['receipt_id'] == 'rec-1' and out['factsPage']['has_more'] is True and len(out['factsPage']['rows']) == 1
    assert out['conflictsPage']['receipt_id'] == 'rec-1' and out['conflictsPage']['total'] == 28 and len(out['conflictsPage']['rows']) == 1


def test_place_shortages_filters_conflict_and_quota_diagnostics_preserving_indices(client_modules):
    """Infeasible conflict explanations and person-level quota shortfalls do not name a session place; only place
    shortages (with a start timestamp and not a strict_status conflict) enter Places nobody can fill, keeping their
    original diagnostic index in _key so Who and why reads the exact server diagnostic_index."""
    conflict = {'code': 'CONFLICTING_REQUIREMENTS', 'strict_status': 'INFEASIBLE', 'proven': True, 'causes': []}
    place_a = {'code': 'INSUFFICIENT_WHOLE_DUTY_CANDIDATES', 'shift_id': 's1',
               'start': '2026-10-05T08:00:00Z', 'end': '2026-10-05T12:00:00Z',
               'requirement_name': 'Clinic AM', 'required': 2, 'available_upper_bound': 1, 'candidate_count': 4}
    quota = {'code': 'QUOTA_STRUCTURAL_SHORTFALL', 'rule_id': 'r1', 'person_id': 'p1',
             'required': 4, 'available_upper_bound': 2}
    place_b = {'code': 'INSUFFICIENT_CAPABILITY_CANDIDATES', 'shift_id': 's2',
               'start': '2026-10-06T08:00:00Z', 'end': '2026-10-06T12:00:00Z',
               'requirement_name': 'Clinic PM', 'required': 1, 'available_upper_bound': 0, 'candidate_count': 3}
    out = run(client_modules, """
        console.log(JSON.stringify({
            conflictOnly: m.placeShortages(a.conflictOnly),
            mixed: m.placeShortages(a.mixed).map(d => ({shift_id: d.shift_id, _key: d._key})),
            empty: m.placeShortages(null),
        }));
    """, {'conflictOnly': [conflict], 'mixed': [conflict, place_a, quota, place_b]})
    assert out == {
        'conflictOnly': [],
        'mixed': [{'shift_id': 's1', '_key': '1'}, {'shift_id': 's2', '_key': '3'}],
        'empty': [],
    }
    from pathlib import Path
    app_src = (Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    assert 'const shortages:Row[]=placeShortages(r.diagnostics);' in app_src
    assert 'placeShortages(result.diagnostics).find(d=>d.shift_id)?.shift_id' in app_src


def test_clash_card_omits_empty_pair_and_infeasible_spacing_has_one_clean_gap(client_modules):
    """A proven conflict whose cause lists no policy requirements omits the empty .clash container; CSS leaves no
    extra top margin on .clash or stale side-panel paragraph margin below .shortfall/.auto-excluded."""
    hooks = ("{ruleName:id=>id,person:id=>id,openRule(){},eligibility(){},clinic:id=>id,"
             "workspace:{id:'w1',revision:1},done:async()=>{}}")
    no_policy = {
        'strict_status': 'INFEASIBLE', 'proven': True,
        'causes': [{'requirements': [{'kind': 'duty', 'shift_id': 's1'}],
                    'evidence': {'complete': True, 'required_places': 2, 'maximum_possible': 1, 'message': 'Only 1 person free.'},
                    'decisions': []}],
    }
    two_policies = {
        'strict_status': 'INFEASIBLE', 'proven': True,
        'causes': [{'requirements': [
            {'kind': 'policy', 'rule_id': 'r1', 'name': 'Max duties', 'safety': False},
            {'kind': 'policy', 'rule_id': 'r2', 'name': 'Min rest', 'safety': True},
        ], 'evidence': {'complete': True, 'message': 'Cannot satisfy both.'}, 'decisions': []}],
    }
    out = run(client_modules, f"""
        const h = {hooks};
        const aNode = m.clashCard(a.noPolicy, h);
        const bNode = m.clashCard(a.twoPolicies, h);
        console.log(JSON.stringify({{
            noPolicyClashCount: aNode.querySelectorAll('.clash').length,
            noPolicyFirstClass: aNode.firstElementChild?.className || '',
            twoPoliciesClashCount: bNode.querySelectorAll('.clash').length,
            twoPoliciesRulesCount: bNode.querySelectorAll('.clash-rule').length,
        }}));
    """, {'noPolicy': no_policy, 'twoPolicies': two_policies})
    assert out == {
        'noPolicyClashCount': 0,
        'noPolicyFirstClass': 'clash-math',
        'twoPoliciesClashCount': 1,
        'twoPoliciesRulesCount': 2,
    }
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
    assert '.clash{display:grid;grid-template-columns:1fr auto 1fr;gap:var(--space-2-5);align-items:stretch;margin:0 0 var(--space-3)}' in css
    assert '--space-2-5:10px' in css and '--space-3:12px' in css
    assert '.auto-clash>:first-child{margin-top:0}' in css
    assert '.auto-clash>:last-child{margin-bottom:0}' in css
    assert '.automatic-scheduling .scheduling-result p{' not in css
    assert '.shortfall{margin-bottom:' not in css


def test_allocation_round_review_and_held_subset_show_their_own_evidence(client_modules):
    review, held, missing = run(client_modules, """
        const location=()=> 'Room A';
        console.log(JSON.stringify([m.allocationReview([a[0]],location).textContent,
          m.allocationQualityWords(a.slice(0,2),location),m.allocationQualityWords([a[2]],location)]));
    """, [{'policy_name': 'Allocation order', 'scope': 'allocation_round', 'decision': decision,
           'apply_max_deficit': 1, 'worst_deficit': deficit, 'metric': 'trainee_places',
           'worst_row': None if deficit is None else {'rank': 10, 'week_start': '2026-10-05',
               'location_id': 'room', 'trainee_place': 2, 'available': 3, 'filled': 3 - deficit}}
          for decision, deficit in [('passed', 1), ('over_limit', 2), ('missing_measurement', None)]])
    assert 'within Apply limits' in review and 'deficit 1, limit 1' in review
    assert 'Room A' in held and 'week of 5 Oct 2026' in held and 'trainee place 2' in held
    assert 'deficit 2, limit 1' in held and 'exceeds' in held and 'quota' not in held
    assert 'could not be checked' in missing and 'deficit 0' not in missing


def test_shared_allocation_round_names_the_shared_scope_in_review_and_apply(client_modules):
    review, held = run(client_modules, """
        console.log(JSON.stringify([m.allocationReview(a,()=> 'Room A').textContent,
          m.allocationQualityWords(a,()=> 'Room A')]));
    """, [{'policy_name': 'Allocation order', 'scope': 'allocation_round', 'decision': 'over_limit',
           'apply_max_deficit': 0, 'worst_deficit': 1, 'metric': 'allocation_places',
           'worst_row': {'rank': 10, 'week_start': '2026-10-05', 'location_id': None,
                         'trainee_place': None, 'available': 1, 'filled': 0}}])
    for words in (review, held):
        assert 'Shared locations' in words and 'Room A' not in words and '0 of 1 places filled' in words


def test_allocation_round_names_are_isolated_at_every_sink(client_modules):
    from .test_client_toast_save import FAKE_DOM as TOAST_DOM

    name, room = 'قاعدة 7', 'عيادة 3'
    script = TOAST_DOM + f"""
globalThis.window=globalThis;const t=new EventTarget();
window.addEventListener=t.addEventListener.bind(t);window.removeEventListener=t.removeEventListener.bind(t);window.dispatchEvent=t.dispatchEvent.bind(t);
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const m=await import({json.dumps((client_modules / 'autoschedule_result.js').as_uri())});
const row={{policy_name:{json.dumps(name)},scope:'allocation_round',metric:'allocation_places',decision:'over_limit',
  apply_max_deficit:1,worst_deficit:2,worst_row:{{rank:10,week_start:'2026-10-05',location_id:'room',available:3,filled:1}}}};
const missing={{...row,decision:'missing_measurement',worst_row:null,worst_deficit:null}};
const where=()=>{json.dumps(room)},bdis=n=>n.querySelectorAll('bdi').map(b=>b.textContent);
const held=m.allocationQualityWords([row],where),gap=m.allocationQualityWords([missing],where);
const review=m.allocationReview([row,missing],where);
const shown=[row,missing].map(r=>m.outcome('warn','Held',m.allocationQualityMessage([r],where)));
const errors=[row,missing].map(r=>m.allocationQualityError([r],where));
const toasts=errors.map(error=>{{dom.reportError(error);return body.querySelector('.toast');}});
console.log(JSON.stringify({{plain:[held,gap],errors:errors.map(e=>e.message),review:bdis(review),shown:shown.map(bdis),
  toasts:toasts.map(bdis),texts:[review,...shown,...toasts].map(n=>n.textContent)}}));
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True,
                         encoding='utf-8', timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    held, missing = got['plain']
    assert got['errors'] == [held, missing]
    assert not any(mark in text for text in got['plain'] for mark in '\u2066\u2067\u2068\u2069')
    assert held.startswith(f'{name} · rank 10 · {room} · week of 5 Oct 2026 · 1 of 3 places filled · deficit 2, limit 1.')
    assert missing.startswith(f'{name} could not be checked.')
    # Each name is its own run, apart from the numbers beside it, in the review, both outcomes and the toast.
    assert got['shown'] == [[name, room], [name]]
    assert got['toasts'] == [[name, room], [name]]
    assert {name, room, 'rank 10', '1 of 3 places filled', 'deficit 2, limit 1'} <= set(got['review'])
    assert got['review'].count(name) == 2
    assert not any(mark in text for text in got['texts'] for mark in '\u2068\u2069')


def test_a_result_says_who_in_the_rota_has_no_rest_or_hours_limit(client_modules):
    reach = {'mandatory': True, 'advised': False, 'people': 9, 'without': 0, 'partly': 0}
    runs = [{**reach, 'mandatory': False, 'people': 0}, {**reach, 'mandatory': False, 'advised': True, 'people': 0},
            {**reach, 'without': 3}, reach, None]  # None: a result from before the count
    got = run(client_modules, "const words=n=>n?n.textContent:'';console.log(JSON.stringify([...a.runs.map(work_limits=>"
              "words(m.noLimitNote({summary:{work_limits}},()=>{}))),words(m.noLimitNote({summary:{work_limits:a.runs[0]}})),"
              "words(m.noLimitNote({})),words(m.noLimitNote({status:'candidate_feasible'})),words(m.noLimitNote({status:'requirements_conflict'}))]));", {'runs': runs})
    assert got == ['No rest or hours limit yetOpen rules', 'Rest and hours limits are advice onlyOpen rules',
                   '3 of 9 people have no rest or hours limitOpen rules', '',
                   'Rest and hours limits could not be counted for this resultOpen rules', 'No rest or hours limit yet', '',
                   'Rest and hours limits could not be counted for this result', '']  # a stopped run keeps no summary


def test_no_edit_run_needs_the_saved_drafts_own_clear_result(client_modules):
    job = {'kind': 'generation', 'status': 'succeeded', **CURRENCY['current'][0],
           'result': {**NO_CHANGE, 'generation_outcome': {'status': 'FEASIBLE', 'candidate': 'valid'},
                      'fix_list_after': {'summary': {'must': 0, 'could': 0}, 'causes': []}}}
    assert header(client_modules, job) == 'Current rota is ready for review'
    for changes in [
        {'fix_list_after': {'summary': {'must': 1}, 'causes': [{'level': 'must'}]}},
        {'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'none'}},
        {'diagnostic_proposal': True},
        {'fix_list_fallback': 'Only the result is known'},
        {'summary': {'score_saved': {'blocking_count': 1}}},
        {'validation': {'valid': True, 'error_count': 1}},
    ]:
        assert header(client_modules, {**job, 'result': {**job['result'], **changes}}) == '', changes
    assert header(client_modules, {**job, 'status': 'running'}) == ''
    assert header(client_modules, job, reviewable=False) == ''


def test_incomplete_run_has_neither_a_saved_score_delta_nor_a_clean_verdict(client_modules):
    got = run(client_modules, """
const facts=m.runFacts(a), head=m.resultHead(facts,{changes:0,scoreDelta:null,strict:true});
console.log(JSON.stringify([facts.scoreDelta,head.nodes[0].textContent,m.solverReceipt(a).textContent]));
""", {'kind': 'generation', 'score': 98, 'result': {**NO_CHANGE, 'score_completed': False,
         'score_delta': 7, 'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'none'},
         'fix_list_after': {'summary': FACTS['after'], 'causes': []}}})
    assert got[0] is None
    assert 'mandatory rule is met' not in got[1]
    assert got[2] == 'Solver status: UNKNOWN · score not calculated yet'
