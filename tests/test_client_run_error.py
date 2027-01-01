"""Why an auto-schedule run stopped or did not start (DL-049), from the real compiled client in Node: findings.ts
runError, the one error code → words table the run dialog and the refused start both use."""
import json
import subprocess


def words(client_modules, code, issues=None, total=None, kind='generation'):
    script = (f"globalThis.document={{cookie:''}};globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});"
              f"const f=await import({json.dumps((client_modules/'findings.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              f"console.log(JSON.stringify(f.runError(i.code,i.issues,i.total??undefined,i.kind)));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps({'code': code, 'issues': issues, 'total': total, 'kind': kind})],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def issue(rule, line=None, message='Use whole hours.'):
    field = f'definition.rule.lines.{line}.numbers' if line is not None else 'definition.rule.kind'
    return {'rule_id': rule, 'rule_revision': 1, 'field': field, 'code': 'INVALID_RULE_DEFINITION', 'message': message}


def test_incompatible_rules_name_each_line_once_with_the_servers_reason(client_modules):
    said = words(client_modules, 'SOLVER_RULE_INCOMPATIBLE',
                 [issue('r1', 0), issue('r1', 0, 'Again.'), issue('r1', 2, ''), issue('r2')])
    assert said['head'] == '3 rule lines can’t be scheduled automatically'
    assert said['body'] == 'Change these lines, then run auto-schedule again:'
    assert said['action'] is None
    assert said['lines'] == [{'rule_id': 'r1', 'line': 0, 'reason': 'Use whole hours.'},
                             {'rule_id': 'r1', 'line': 2, 'reason': ''},
                             {'rule_id': 'r2', 'line': None, 'reason': 'Use whole hours.'}]
    assert words(client_modules, 'SOLVER_RULE_INCOMPATIBLE', [issue('r1', 1)])['head'] == (
        '1 rule line can’t be scheduled automatically')


def test_incompatible_rules_without_a_list_open_rules(client_modules):
    for issues in (None, [], [{'field': 'x'}]):
        assert words(client_modules, 'SOLVER_RULE_INCOMPATIBLE', issues) == {
            'head': 'A rule can’t be scheduled automatically',
            'body': 'Change the lines marked on Rules, then run auto-schedule again.', 'action': 'rules', 'lines': []}


def test_a_check_that_met_incompatible_rules_asks_to_check_again(client_modules):
    said = words(client_modules, 'SOLVER_RULE_INCOMPATIBLE', [issue('r1', 0)], kind='validation')
    assert said['body'] == 'Change these lines, then check again:'
    assert words(client_modules, 'SOLVER_RULE_INCOMPATIBLE', kind='validation')['body'] == (
        'Change the lines marked on Rules, then check again.')


def test_access_revoked_says_who_can_give_access(client_modules):
    assert words(client_modules, 'ACCESS_REVOKED') == {
        'head': 'This run could not finish', 'action': None, 'lines': [], 'body': 'The account that started the run no longer '
        'has access, and nothing was changed. Ask an administrator for access, then run auto-schedule again.'}


def test_an_unknown_code_offers_feedback_and_never_asks_to_quote_it(client_modules):
    said = words(client_modules, 'RuntimeError')
    assert said == {'head': 'This run could not finish',
                    'body': 'The run hit a fault and nothing was changed. Report the problem. '
                            'Running it again gives the same result until it is fixed.',
                    'action': 'feedback', 'lines': []}
    assert 'RuntimeError' not in said['body'] and 'quote' not in said['body'].lower()


def test_a_run_given_up_after_its_last_attempt_says_what_makes_it_smaller_and_offers_a_report(client_modules):
    """The advice comes first, and someone may also have to look at the scheduler (issue 4259). The panel draws its Report
    this problem by the same rule (offersReport)."""
    from packages.contracts.schemas import job_stop
    stop = job_stop('generation', 'WORKER_ATTEMPTS_USED')
    assert stop['advice'] == 'do_first'
    assert words(client_modules, 'WORKER_ATTEMPTS_USED') == {'head': 'This run could not finish', 'body': stop['message'],
                                                            'action': 'feedback', 'lines': []}
    script = (f"const j=await import({json.dumps((client_modules/'job_stops.js').as_uri())});"
              "console.log(JSON.stringify([['do_first','WORKER_ATTEMPTS_USED'],['do_first','ACCESS_REVOKED'],"
              "['run_again','WORKER_LEASE_EXPIRED'],['report_problem','RuntimeError']].map(x=>j.offersReport(...x))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == [True, False, True, True]


def test_every_other_code_reads_as_the_contracts_advice(client_modules):
    """A fault or an interrupted run offers Send feedback; one that needs something first does not."""
    from packages.contracts.schemas import JOB_STOPS, job_stop
    for code in ('WORKER_LEASE_EXPIRED', 'STALE_SCHEDULER', 'BASELINE_INVALID', 'implementation_error'):
        stop = job_stop('generation', code)
        assert words(client_modules, code) == {'head': 'This run could not finish', 'body': stop['message'],
                                               'action': None if stop['advice'] == 'do_first' else 'feedback', 'lines': []}
    script = (f"const j=await import({json.dumps((client_modules/'job_stops.js').as_uri())});"
              "console.log(JSON.stringify({fault:j.stopCode({error_code:'WORKER_LEASE_EXPIRED',result:{status:'implementation_error'}}),"
              "lost:j.stopCode({error_code:'WORKER_LEASE_EXPIRED',result:{status:'candidate_feasible'}}),none:j.stopCode({}),"
              "inherited:j.jobStop('generation','constructor').advice,"
              "again:j.checkStopWords('STALE_SCHEDULER'),first:j.checkStopWords('BASELINE_INVALID')}));")
    out = json.loads(subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True,
                                    timeout=15).stdout)
    check = JOB_STOPS['validation']
    assert out == {'fault': 'implementation_error', 'lost': 'WORKER_LEASE_EXPIRED', 'none': '', 'inherited': 'report',
                   'again': check['STALE_SCHEDULER']['what'],  # Check again, beside it, is the next step
                   'first': f"{check['BASELINE_INVALID']['what']} {check['BASELINE_INVALID']['next']}"}


def test_a_capped_list_names_what_came_and_opens_rules_for_the_rest(client_modules):
    """A failed run's stored error_detail is capped (total = every issue): the head counts the lines named, never total."""
    said = words(client_modules, 'SOLVER_RULE_INCOMPATIBLE', [issue('r1', 0), issue('r1', 0, 'Again.')], total=40)
    assert said['head'] == '1 rule line can’t be scheduled automatically'
    assert said['action'] == 'rules'
    assert words(client_modules, 'SOLVER_RULE_INCOMPATIBLE', [issue('r1', 0)], total=1)['action'] is None


def test_failed_job_error_codes_read_as_plain_words(client_modules):
    """Operations failed-jobs popover maps known and unknown job error codes to plain words, never raw codes."""
    script = (f"globalThis.document={{cookie:''}};globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});"
              f"const f=await import({json.dumps((client_modules/'findings.js').as_uri())});"
              f"const codes=JSON.parse(process.argv[1]);"
              f"console.log(JSON.stringify({{...Object.fromEntries(codes.map(c=>[String(c),f.jobErrorWords(c)])),"
              f"run:f.jobErrorWords('RuntimeError','generation'),other:f.jobErrorWords('RuntimeError','merge_apply')}}));")
    codes = ['STALE_INPUTS', 'ISSUE_GONE', 'SOLVER_RULE_INCOMPATIBLE', 'WORKER_LOST', 'ACCESS_REVOKED', 'SOME_NEW_CODE', None, '']
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(codes)],
                         capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got['STALE_INPUTS'] == 'Inputs changed while it ran — run again'
    assert got['ISSUE_GONE'] == 'Issue is no longer open'
    assert got['SOLVER_RULE_INCOMPATIBLE'] == 'A rule can’t be scheduled automatically'
    assert got['WORKER_LOST'] == 'Interrupted before it finished — run again'
    assert got['ACCESS_REVOKED'] == 'Access changed while it ran'
    assert got['SOME_NEW_CODE'] == 'Stopped before it finished — run again'
    assert got['null'] == '' and got[''] == ''
    assert got['run'] == 'Stopped on a fault — report it' and got['other'] == 'Stopped before it finished — run again'
    for code in ('STALE_INPUTS', 'ISSUE_GONE', 'SOLVER_RULE_INCOMPATIBLE', 'WORKER_LOST', 'ACCESS_REVOKED', 'SOME_NEW_CODE'):
        assert code not in got[code]
