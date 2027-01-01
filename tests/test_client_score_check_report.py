"""The saved page is a script-free projection of the server's score and linked evidence."""

import pytest

from .export_layout_support import run


def assessment():
    session = dict(session_id='shift', date='2026-10-02', start='08:00', end='12:00', label='Morning', duty_type='Review',
                   people=['A & B'], location='Unit 1', open_places=1, mandatory_count=1, advisory_count=0, finding_indices=[1])
    finding = dict(rule_id='rest', rule_name='Minimum <rest>', rule_number='R3', mandatory=True, severity='error',
                   date=session['date'], code='rest', session_label='Morning', person_names=['A & B'], message='Needs <12 hours')
    side = dict(workspace_id='import', name='Original', origin='import', detail='', score=59, before_cap=87.3, publishable=False,
                blocking=1, warnings=1, not_covered=1, fairness_gap=2, within_fair=0, people=1, wishes_met=90, time_hours=4,
                time_basis='entered', time_detail='Time entered', parts=[dict(label='Rules and targets', value=-7.25),
                dict(label='Stability', value=None)], findings_total=3, findings_truncated=True, sessions_truncated=True,
                finding_details=[{**finding, 'rule_id': 'balance', 'mandatory': False, 'message': 'Another duty',
                                  'rule_name': 'Balance', 'rule_number': 'R2'}, finding],
                schedule_sessions=[session, {**session, 'session_id': 'later', 'label': 'Evening', 'mandatory_count': 0,
                                             'open_places': 0, 'finding_indices': []}],
                score_review_lines=[dict(rule_id='balance', lost_points=2.125)])
    return dict(period_start='2026-10-01', period_end='2026-11-01', sessions=2, sides=[side], coverage_basis='complete_sessions',
                rules=[dict(rule_id='rest', number='R3', name='Minimum <rest>', mandatory=True, counts=[1], lost_points=[None]),
                       dict(rule_id='balance', number='R2', name='Balance', mandatory=False, counts=[1])],
                fairness=[dict(person_id='p', name='<Person>', fair_share=1, counts=[2], within=[False])],
                gaps=[dict(shift_id='shift', name='<Session>', start='2026-10-02T08:00:00Z', open=[1])],
                gaps_total=1, import_summary=dict(added=2, left_out=1, acknowledged=3),
                provenance=dict(baseline_publication_id=None, common_inputs_fingerprint='common123', workspace_fingerprints=['work123'],
                                evaluated_at='2026-10-03T18:30:00Z', assessment_basis='All recorded sessions'))


def render(client_modules, data):
    return run(client_modules, """return benchmarkReportHtml(input,{departmentName:'<Dept>',title:'</title><script>"&'});""",
               data, benchmarkReportHtml='score_check_report')


def test_single_audit_is_offline_and_escapes_every_source(client_modules):
    html = render(client_modules, assessment())
    assert 'http-equiv="Content-Security-Policy"' in html
    assert "default-src 'none'; style-src 'unsafe-inline'" in html
    assert all(token not in html.lower() for token in ('<script', '<img', ' src=', ' href=', 'url(', '<person>', ' style='))
    assert '&lt;/title&gt;&lt;script&gt;&quot;&amp;' in html
    assert '@media print' in html and '<svg' in html and '<details' in html
    assert 'name="audit-sessions" checked' in html and 'Side-by-side' not in html
    for text in ('&lt;Dept&gt;', '&lt;Session&gt;', '&lt;Person&gt;', 'Outside', 'Review · Unit 1', 'A &amp; B', 'October 2026', 'Not publishable',
                 'Complete sessions', '59</b>', '87.3 before the cap', '4 hours', '-7.25', 'No baseline', '2.125', 'R3 Minimum &lt;rest&gt;',
                 'Findings truncated · showing 2 of 3', 'Schedule truncated', 'All recorded sessions', '2026-10-03T18:30:00Z',
                 'work123', 'common123', '2 added · 1 left out · 3 acknowledged'):
        assert text in html
    # The exact index links the mandatory issue, never the unrelated first finding.
    session = html.split('Morning</strong>', 1)[1].split('</details>', 1)[0]
    assert 'Needs &lt;12 hours' in session and 'Another duty' not in session
    assert html.count('Needs &lt;12 hours') == 3  # session, rule, full list


@pytest.mark.parametrize('status', ['OPTIMAL', 'FEASIBLE', 'INFEASIBLE', 'UNKNOWN'])
def test_compare_keeps_solver_evidence_verbatim_and_missing_values_distinct(client_modules, status):
    data = assessment()
    data.pop('coverage_basis')
    side = data['sides'][0]
    data['sides'].append({**side, 'origin': 'auto', 'workspace_id': 'auto', 'score': 0, 'before_cap': None,
                          'solver_evidence': dict(source='auto', status=status, stop_reason='Time <limit>',
                                                  algorithm_version='v7', toolchain_fingerprint='tools123')})
    for rule in data['rules']:
        rule.update(counts=[1, 0], lost_points=[None, 0])
    html = render(client_modules, data)
    assert 'Assignments only — omitted demand is unknown' in html and 'Side-by-side' in html
    assert f'>{status}</span>' in html and 'Time &lt;limit&gt;' in html and 'v7' in html and 'tools123' in html
    assert '<td>—</td><td>0</td><td>0</td>' in html and '2.125' not in html


def test_legacy_saved_assessment_and_radio_opt_in(client_modules):
    data = assessment()
    for field in ('schedule_sessions', 'finding_details', 'findings_total', 'sessions_truncated', 'findings_truncated'):
        del data['sides'][0][field]
    html = render(client_modules, data)
    assert 'Session details unavailable' in html and 'Finding details unavailable' in html
    assert run(client_modules, """
      const input=document.createElement('input');input.setAttribute('type','radio');input.setAttribute('name','"><script>');
      input.setAttribute('value','private');input.setAttribute('onclick','untrusted()');
      const output=[r.markup(input),r.markup(input,{radioFilters:true})];
      input.setAttribute('type','text');return [...output,r.markup(input,{radioFilters:true})];
    """) == ['', '<input type="radio" name="&quot;&gt;&lt;script&gt;">', '']


def test_template_url_encodes_optional_context(client_modules):
    assert run(client_modules, """return templateDownloadUrl('2026-12-01','2027-01-01',
        {workspace_id:'a&b',publication_id:'p/q'});""", templateDownloadUrl='scoreCheckApi') == (
        '/api/score-imports/template.xlsx?starts_on=2026-12-01&ends_on=2027-01-01&workspace_id=a%26b&publication_id=p%2Fq')


def test_audit_styles_load_once_before_the_page_and_its_export_are_ready(client_modules):
    from .test_client_read_recovery import run as run_dom

    run_dom(client_modules, """
const links=[];
document.head={append:link=>links.push(link)};
const {scoreCheckCode}=await mod('page_code.js');
assert.equal(links.length,0);
const pending=scoreCheckCode.load();
await mod('score_check.js');
assert.equal(scoreCheckCode.now(),null);
assert.equal(links[0].rel,'stylesheet');
assert.equal(links[0].href,new URL('score_check_audit.css',base).href);
links[0].dispatchEvent(new Event('load'));
assert.equal((await pending).scoreCheckPage,(await scoreCheckCode.load()).scoreCheckPage);
assert.equal(links.length,1);
""")


def test_location_is_match_only_and_an_independently_located_clinic_confirms_directly(client_modules):
    from .test_client_read_recovery import run as run_dom

    run_dom(client_modules, """
const {scoreCheckPage}=await mod('score_check.js');
const clinic={id:'c',section:'unsure',kind:'clinic',as_written:'Clinic',confidence:0.8,
  suggested:{id:'service',label:'Clinic'},location_required:false};
const place={id:'p',section:'unknown',kind:'location',as_written:'East'};
const check={items:[place,clinic],import_id:'batch',revision:1,matched:0,threshold:0.9};
let sent;
globalThis.fetch=async (url,options)=>{
  if(url==='/api/commands'){sent=JSON.parse(options.body);return json(check);}
  return json(url.endsWith('/check')?check:{id:'batch',sources:[]});
};
await scoreCheckPage(main,{step:'check',query:new URLSearchParams('import=batch'),canEdit:true,canAddMissing:true,
  setLeave(){},choices(){throw Error('Unexpected extra location picker');}});
const actions=main.querySelector('.bm-row').querySelectorAll('button').map(b=>b.textContent);
assert.deepEqual(actions,['Match…','Leave out']);
main.querySelectorAll('button').find(b=>b.textContent==='Confirm').click();
await until(()=>sent);
assert.deepEqual(sent.payload.decision,{kind:'confirm',target_id:'service'});
""")
