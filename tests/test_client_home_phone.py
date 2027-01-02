"""Phone Home's Needs you, from the real compiled home.ts in Node (logic only, no DOM): a draft is one row counted in its
Fix list's must-fix causes (the server's fix_list.summary, D9) with Fix list, shown on a phone too (D10); what only a
desktop does still waits there."""
import json
import subprocess
from packages.domain.time import now

ITEMS = [
    {'key': 'blocking', 'count': 77, 'rota_id': 'r1', 'rota_name': 'October', 'rotas': 1,
     'fix_list': {'summary': {'must': 3, 'could': 5, 'checked_at': None}}},
    {'key': 'open_places', 'count': 4, 'rota_id': 'r1', 'rota_name': 'October', 'rotas': 1},
    {'key': 'requests', 'count': 1, 'sample': []},
    {'key': 'failed_notifications', 'count': 1},
]


def needs(client_modules, items):
    script = (f"const m=await import({json.dumps((client_modules/'home.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "const went=[];const ctx={me:{organisation:{timezone:'UTC'},person_id:'p0'},catalogues:{},navigate:t=>went.push(t),setWorkspace:()=>{}};"
              "const rows=m.needsOf(ctx,{},{attention:i,rotas:1,my_requests:[],recent_changes:[]});"
              "rows.find(r=>r.key==='blocking')?.go();"
              "console.log(JSON.stringify({rows:rows.map(r=>({key:r.key,title:r.title,count:r.count,context:r.context,action:r.action,phone:m.onPhone(r)})),went}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(items)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_a_draft_is_one_row_of_its_must_fix_causes_with_fix_list_on_a_phone(client_modules):
    got = needs(client_modules, ITEMS)
    by = {r['key']: r for r in got['rows']}
    # One row for the draft: the Fix list's causes, never its findings (77) or open places (4).
    assert 'open_places' not in by
    assert by['blocking']['count'] == 3 and by['blocking']['action'] == 'Fix list' and by['blocking']['phone']
    assert by['blocking']['context'] == 'Must fix before submitting'
    assert got['went'] == ['schedule/issues?draft=r1']
    assert by['requests']['phone']
    assert not by['failed_notifications']['phone']


def test_nothing_must_be_fixed_says_what_could_improve(client_modules):
    got = needs(client_modules, [{'key': 'open_places', 'count': 5, 'rota_id': 'r2', 'rota_name': 'November', 'rotas': 1,
                                  'fix_list': {'summary': {'must': 0, 'could': 2, 'checked_at': None}}}])
    assert got['rows'] == [{'key': 'open_places', 'title': 'November', 'count': 2, 'context': '2 could improve', 'action': 'Fix list', 'phone': True}]


def test_blocking_issues_and_open_places_of_other_drafts_stay_two_rows(client_modules):
    """Blocking issues and an open places count whose drafts may differ (A, and A+B; or A+B and A+C: the same count of
    drafts is not the same drafts) are two rows, each naming its drafts with its own count. Of one and the same draft
    they are one row."""
    def rows(blocking, places):
        items = [{'key': 'blocking', 'count': 1, 'rota_id': 'a', 'rota_name': 'Draft A', 'rotas': blocking},
                 {'key': 'open_places', 'count': 6, 'rota_id': 'a', 'rota_name': 'Draft A', 'rotas': places}]
        return [(r['key'], r['title'], r['count'], r['context']) for r in needs(client_modules, items)['rows']]
    must = 'Must fix before submitting'
    assert rows(1, 2) == [('blocking', 'Draft A', 1, must), ('open_places', 'Draft A and 1 other', 6, must)]
    assert rows(2, 2) == [('blocking', 'Draft A and 1 other', 1, must), ('open_places', 'Draft A and 1 other', 6, must)]
    assert rows(1, 1) == [('blocking', 'Draft A', 1, must)]


def test_rule_changes_and_exceptions_open_what_waits(client_modules):
    """maintenance: Rule change(s) and Rule exception(s) open the server's link_target, not the bare Rules list; without one
    they still open Rules."""
    named = [{'name': 'Weekly limit', 'by': 'Coordinator'}]
    items = [{'key': 'rules', 'count': 1, 'link_target': '#rules/policy-under-review', 'sample': named},
             {'key': 'exceptions', 'count': 1, 'link_target': '#rules?exceptions=1', 'sample': []},
             {'key': 'exceptions', 'count': 2, 'link_target': '#rules?exceptions=1', 'sample': []},
             {'key': 'rules', 'count': 1, 'sample': named}, {'key': 'exceptions', 'count': 1, 'sample': []}]
    script = (f"const m=await import({json.dumps((client_modules/'home.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "const out=i.map(item=>{const went=[];const ctx={me:{organisation:{timezone:'UTC'},person_id:'p0'},catalogues:{},navigate:t=>went.push(t),setWorkspace:()=>{}};"
              "const [row]=m.needsOf(ctx,{},{attention:[item],rotas:1,my_requests:[],recent_changes:[]});row.go();return [row.title,row.action,went];});"
              "console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(items)],
                         capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == [
        ['Rule change', 'Review', ['rules/policy-under-review']], ['Rule exception', 'Review', ['rules?exceptions=1']],
        ['Rule exceptions', 'Review', ['rules?exceptions=1']], ['Rule change', 'Review', ['rules']],
        ['Rule exception', 'Review', ['rules']]]


def test_an_approved_absence_on_a_published_duty_is_a_phone_replace_for_the_coordinator(client_modules):
    """B6, D10, D13: an approved absence over an issued duty (/api/home `published_absence_conflicts` with its
    PublishedOperationalAction) is a phone row whose Replace opens that session on the published Schedule; an amendment
    already open is continued instead."""
    day = now().date().isoformat()
    sample = {'publication_id': 'pub1', 'workspace_id': 'w1', 'shift_id': 's1', 'assignment_id': 'a1', 'person_id': 'p9',
              'start': f'{day}T13:00:00Z', 'end': f'{day}T16:00:00Z'}
    action = {'key': 'amend_publication', 'publication_id': 'pub1', 'workspace_id': 'w1', 'shift_id': 's1', 'date': day,
              'amendment_shift_state': 'not_created'}
    script = (f"const m=await import({json.dumps((client_modules/'home.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "const went=[];const ctx={me:{organisation:{timezone:'UTC'},person_id:'p0'},catalogues:{people:[{id:'p9',display_name:'Felix Parker'}]},navigate:t=>went.push(t),setWorkspace:()=>{}};"
              "const rows=m.needsOf(ctx,{},{attention:i,rotas:1,my_requests:[],recent_changes:[]});rows[0].go();"
              "console.log(JSON.stringify({row:{action:rows[0].action,phone:m.onPhone(rows[0]),context:rows[0].context},went}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script,
                          json.dumps([{'key': 'published_absence_conflicts', 'count': 1, 'sample': [sample], 'action': action}])],
                         capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got['row']['action'] == 'Replace' and got['row']['phone'] is True
    assert got['row']['context'].startswith('Felix Parker · ')
    assert got['went'] == [f'schedule/week/{day}?source=pub1&shift=s1&replace=a1']


def test_published_absence_replace_uses_duty_local_date_and_assignment_across_month_end(client_modules):
    """Issue #2753: when leave starts on a later day/month than an overnight duty, Home's Replace without an amendment
    must open the duty's own local start date (`action.date`) with `&replace=<assignment_id>`, matching the amendment path."""
    sample = {'publication_id': 'pub1', 'workspace_id': 'w1', 'shift_id': 's1', 'assignment_id': 'a1', 'person_id': 'p9',
              'start': '2026-11-01T00:00:00+03:00', 'end': '2026-11-01T06:00:00+03:00'}
    no_amendment = {'key': 'amend_publication', 'publication_id': 'pub1', 'workspace_id': 'w1', 'shift_id': 's1',
                    'date': '2026-10-31', 'amendment_workspace_id': None, 'amendment_shift_state': 'not_created'}
    with_amendment = {**no_amendment, 'amendment_workspace_id': 'am1', 'amendment_shift_id': 'as1',
                      'amendment_shift_state': 'matched'}
    script = (f"const m=await import({json.dumps((client_modules/'home.js').as_uri())});"
              "const [sample,noAmend,withAmend]=JSON.parse(process.argv[1]);"
              "const run=(action,tz)=>{const went=[];"
              "const ctx={me:{organisation:{timezone:tz},person_id:'p0'},catalogues:{people:[{id:'p9',display_name:'Felix Parker'}]},navigate:t=>went.push(t),setWorkspace:()=>{}};"
              "const rows=m.needsOf(ctx,{},{attention:[{key:'published_absence_conflicts',count:1,sample:[sample],action}],rotas:1,my_requests:[],recent_changes:[]});"
              "rows[0].go();return {action:rows[0].action,phone:m.onPhone(rows[0]),went};};"
              "console.log(JSON.stringify({riyadh:run(noAmend,'Asia/Riyadh'),"
              "dst:run(noAmend,'America/New_York'),amended:run(withAmend,'Asia/Riyadh')}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script,
                          json.dumps([sample, no_amendment, with_amendment])],
                         capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got['riyadh'] == {'action': 'Replace', 'phone': True,
                             'went': ['schedule/week/2026-10-31?source=pub1&shift=s1&replace=a1']}
    assert got['dst'] == {'action': 'Replace', 'phone': True,
                          'went': ['schedule/week/2026-10-31?source=pub1&shift=s1&replace=a1']}
    assert got['amended'] == {'action': 'Open amendment', 'phone': False,
                              'went': ['schedule/week/2026-10-31?edit=am1&shift=as1&panel=session']}


def test_an_approvers_phone_lists_requests_and_rota_reviews_and_leaves_rules_to_a_desktop(client_modules):
    """maintenance: on a phone an approver finishes requests, person facts and a rota review (D25: it opens the review);
    a rule change, a rule exception and Ready to publish wait for a desktop (they still count there)."""
    got = needs(client_modules, [
        {'key': 'requests', 'count': 2, 'sample': [{'person': 'Test Person', 'kind': 'leave', 'start': '2026-11-10T00:00:00Z', 'end': '2026-11-11T00:00:00Z'}]},
        {'key': 'scheduling_facts', 'count': 1, 'sample': []},
        {'key': 'reviews', 'count': 1, 'rota_id': 'r9', 'rota_name': 'December', 'rotas': 1},
        {'key': 'rules', 'count': 1, 'sample': [{'name': 'Days in a row', 'by': 'Test Coordinator'}]},
        {'key': 'exceptions', 'count': 1},
        {'key': 'to_publish', 'count': 1, 'rota_id': 'r8', 'rota_name': 'November', 'rotas': 1},
    ])
    phone = {r['key']: r['phone'] for r in got['rows']}
    assert phone == {'requests': True, 'scheduling_facts': True, 'reviews': True, 'rules': False, 'exceptions': False, 'to_publish': False}


def test_phone_resubmit_and_overlap_open_their_target_rota(client_modules):
    """Issue 2283: Rota to resubmit and Overlapping rota both expose Open on phone Home and target ?rota=<id>."""
    items = [
        {'key': 'resubmit', 'count': 1, 'rota_id': 'r-stale', 'rota_name': 'Approved rota', 'rotas': 1},
        {'key': 'overlap', 'count': 1, 'rota_id': 'r-overlap', 'rota_name': 'Overlapping draft', 'rotas': 1},
        {'key': 'resubmit', 'count': 1, 'rota_name': 'Missing target'},
        {'key': 'overlap', 'count': 1, 'rota_name': 'Missing overlap'},
    ]
    script = (f"const m=await import({json.dumps((client_modules/'home.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "const went=[],ws=[];const ctx={me:{organisation:{timezone:'UTC'},person_id:'p0'},catalogues:{},navigate:t=>went.push(t),setWorkspace:id=>ws.push(id)};"
              "const rows=m.needsOf(ctx,{selfApproved:()=>went.push('self')},{attention:i,rotas:2,my_requests:[],recent_changes:[]});"
              "rows.slice(0,2).forEach(r=>r.go());"
              "console.log(JSON.stringify({rows:rows.map(r=>({key:r.key,title:r.title,context:r.context,action:r.action,phone:m.onPhone(r)})),went,ws}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(items)],
                         capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got['rows'][0] == {'key': 'resubmit', 'title': 'Rota to resubmit', 'context': 'Approved rota · review out of date', 'action': 'Open', 'phone': True}
    assert got['rows'][1] == {'key': 'overlap', 'title': 'Overlapping rota', 'context': 'Overlapping draft', 'action': 'Open', 'phone': True}
    assert got['rows'][2]['phone'] is False and got['rows'][3]['phone'] is False
    assert got['ws'] == ['r-stale', 'r-overlap']
    assert got['went'] == ['schedule?rota=r-stale', 'schedule?rota=r-overlap']


def test_phone_audit_classifies_every_needs_you_item_kind(client_modules):
    """Every Needs you item whose target screen works on phone opens there; desktop-only screens remain desktop-only."""
    day = now().date().isoformat()
    sample = {'publication_id': 'pub1', 'workspace_id': 'w1', 'shift_id': 's1', 'assignment_id': 'a1', 'person_id': 'p9',
              'start': f'{day}T13:00:00Z', 'end': f'{day}T16:00:00Z'}
    items = [
        {'key': 'blocking', 'count': 2, 'rota_id': 'r1', 'rota_name': 'Draft one', 'rotas': 1, 'fix_list': {'summary': {'must': 2, 'could': 0, 'checked_at': None}}},
        {'key': 'open_places', 'count': 1, 'rota_id': 'r2', 'rota_name': 'Draft two', 'rotas': 1, 'fix_list': {'summary': {'must': 0, 'could': 1, 'checked_at': None}}},
        {'key': 'unchecked', 'count': 1, 'rota_id': 'r3', 'rota_name': 'Draft three', 'rotas': 1},
        {'key': 'leave_conflicts', 'count': 1, 'sample': [{**sample, 'person': 'Staff member', 'rota_id': 'r1', 'rota_name': 'Draft one'}]},
        {'key': 'published_absence_conflicts', 'count': 1, 'sample': [sample]},  # Show (read-only role): published schedule opens on phone
        {'key': 'published_absence_conflicts', 'count': 1, 'sample': [sample], 'action': {'key': 'amend_publication', 'publication_id': 'pub1', 'workspace_id': 'w1', 'shift_id': 's1', 'date': day, 'amendment_workspace_id': 'am1', 'amendment_shift_state': 'matched', 'amendment_shift_id': 's2'}},  # Open amendment: desktop-only
        {'key': 'failed_notifications', 'count': 1},
        {'key': 'failed_runs', 'count': 1},
        {'key': 'my_swaps', 'count': 1, 'sample': []},
        {'key': 'reviews', 'count': 1, 'rota_id': 'r4', 'rota_name': 'Submitted rota', 'rotas': 1},
        {'key': 'requests', 'count': 1, 'sample': []},
        {'key': 'resubmit', 'count': 1, 'rota_id': 'r5', 'rota_name': 'Outdated rota', 'rotas': 1},
        {'key': 'overlap', 'count': 1, 'rota_id': 'r6', 'rota_name': 'Overlapping rota', 'rotas': 1},
        {'key': 'absence_reported', 'count': 1, 'sample': [{'person': 'Staff member', 'start': f'{day}T09:00:00Z', 'status': 'approved', 'replace_action': {'shift_id': 's1', 'assignment_id': 'a1'}}]},
        {'key': 'patterns', 'count': 1},
        {'key': 'swaps_to_apply', 'count': 1, 'sample': []},
        {'key': 'no_eligibility', 'count': 1},
        {'key': 'no_rank', 'count': 1},
        {'key': 'no_hours', 'count': 1},
        {'key': 'feedback', 'count': 1},
        {'key': 'to_publish', 'count': 1, 'rota_id': 'r7', 'rota_name': 'Approved rota', 'rotas': 1},
        {'key': 'returned', 'count': 1, 'rota_id': 'r8', 'rota_name': 'Returned draft', 'rotas': 1, 'sample': [{'rota_id': 'r8', 'rota_name': 'Returned draft'}]},
        {'key': 'rules', 'count': 1, 'sample': []},
        {'key': 'scheduling_facts', 'count': 1, 'sample': []},
        {'key': 'exceptions', 'count': 1},
        {'key': 'ready_to_submit', 'count': 1, 'rota_id': 'r9', 'rota_name': 'Ready draft', 'rotas': 1},
        {'key': 'in_review', 'count': 1, 'rota_id': 'r10', 'rota_name': 'Audit review', 'rotas': 1},
        {'key': 'rotations_soon', 'count': 1},
        {'key': 'self_approved', 'count': 1},
    ]
    got = needs(client_modules, items)
    got_pairs = [(r['key'], r['action'], r['phone']) for r in got['rows']]
    assert got_pairs == [
        ('blocking', 'Fix list', True),
        ('open_places', 'Fix list', True),
        ('unchecked', 'Fix list', True),
        ('leave_conflicts', 'Replace', False),
        ('published_absence_conflicts', 'Show', True),
        ('published_absence_conflicts', 'Open amendment', False),
        ('failed_notifications', 'Open', False),
        ('failed_runs', 'Open', False),
        ('my_swaps', 'Answer', True),
        ('reviews', 'Review', True),
        ('requests', 'Review', True),
        ('resubmit', 'Open', True),
        ('overlap', 'Open', True),
        ('absence_reported', 'Replace', True),
        ('patterns', 'Review', True),
        ('swaps_to_apply', 'Review', True),
        ('no_eligibility', 'Show', False),
        ('no_rank', 'Show', False),
        ('no_hours', 'Set hours', False),
        ('feedback', 'Triage', False),
        ('to_publish', 'Open', False),
        ('returned', 'Open', False),
        ('rules', 'Review', False),
        ('scheduling_facts', 'Review', True),
        ('exceptions', 'Review', False),
        ('ready_to_submit', 'Open', False),
        ('in_review', 'Open', False),
        ('rotations_soon', 'Open', False),
        ('self_approved', 'Open', True),
    ]


def test_swap_stage_words_address_viewer_on_home_and_show_colleague_decline(client_modules):
    """Home my_requests strips recipient_person_id/proposer_person_id; the recipient must see
    'Waiting for your reply' instead of their own name, and a colleague-declined swap must read Declined
    with the colleague's name while proposer self-withdrawal stays Withdrawn."""
    script = (
        f"const req=await import({json.dumps((client_modules/'requests.js').as_uri())});"
        f"const gov=await import({json.dumps((client_modules/'governance.js').as_uri())});"
        "const asViewer=(pid,iid)=>({me:{person_id:pid,identity_id:iid,organisation:{timezone:'UTC'}}});"
        # Home summary row (home.py fields omit recipient_person_id, proposer_person_id, proposer_id)
        "const homeOffer={id:'s1',source:'swap',type:'swap',stage:'reply',status:'offered',effective_status:'offered',"
        "  person_id:'p1',proposer_name:'Staff 01(test)',recipient_name:'Staff 02(test)'};"
        "const homeCounter={...homeOffer,id:'s2',status:'counteroffered',effective_status:'counteroffered'};"
        "const homeOpen={id:'s3',source:'swap',type:'swap',stage:'reply',status:'offered',effective_status:'offered',"
        "  person_id:'p1',proposer_name:'Staff 01(test)',recipient_name:null,audience_pending:false,audience_failed:false};"
        # Full Requests row (includes recipient_person_id and proposer_person_id)
        "const fullOffer={...homeOffer,proposer_person_id:'p1',recipient_person_id:'p2',proposer_id:'i1',open_offer:false};"
        # Withdrawn swap rows with history (colleague declined vs proposer withdrew)
        "const closed={id:'s4',source:'swap',type:'swap',stage:'withdrawn',status:'withdrawn',effective_status:'withdrawn',"
        "  person_id:'p1',proposer_person_id:'p1',recipient_person_id:'p2',proposer_id:'i1',"
        "  proposer_name:'Staff 01(test)',recipient_name:'Staff 02(test)'};"
        "const histColleague=[{action:'swap.offered',actor:'Staff 01(test)'},{action:'swap.withdraw',actor:'Staff 02(test)'}];"
        "const histSelf=[{action:'swap.offered',actor:'Staff 01(test)'},{action:'swap.withdraw',actor:'Staff 01(test)'}];"
        "console.log(JSON.stringify({"
        "  homeRecipient:req.requestStageWord(homeOffer,asViewer('p2','i2')),"
        "  homeProposer:req.requestStageWord(homeOffer,asViewer('p1','i1')),"
        "  homeCounterProposer:req.requestStageWord(homeCounter,asViewer('p1','i1')),"
        "  homeCounterRecipient:req.requestStageWord(homeCounter,asViewer('p2','i2')),"
        "  homeOpen:req.requestStageWord(homeOpen,asViewer('p1','i1')),"
        "  fullCoordinator:req.requestStageWord(fullOffer,asViewer('p9','i9')),"
        "  fullRecipient:req.requestStageWord(fullOffer,asViewer('p2','i2')),"
        "  nextProposer:gov.swapNext(fullOffer,asViewer('p1','i1')),"
        "  nextRecipient:gov.swapNext(fullOffer,asViewer('p2','i2')),"
        "  nextGiver:gov.swapNext({...fullOffer,kind:'give'},asViewer('p1','i1')),"
        "  colleagueDeclinedBy:gov.swapDeclinedBy(closed,histColleague),"
        "  colleagueStage:req.requestStage(closed,histColleague),"
        "  colleagueWord:req.requestStageWord(closed,asViewer('p1','i1'),histColleague),"
        "  colleagueNextProposer:gov.swapNext(closed,asViewer('p1','i1'),histColleague),"
        "  colleagueNextRecipient:gov.swapNext(closed,asViewer('p2','i2'),histColleague),"
        "  colleagueEvent:req.eventWord(closed,'swap.withdraw',false,histColleague[1],histColleague),"
        "  selfDeclinedBy:gov.swapDeclinedBy(closed,histSelf),"
        "  selfStage:req.requestStage(closed,histSelf),"
        "  selfWord:req.requestStageWord(closed,asViewer('p1','i1'),histSelf),"
        "  selfNext:gov.swapNext(closed,asViewer('p1','i1'),histSelf),"
        "  selfEvent:req.eventWord(closed,'swap.withdraw',false,histSelf[1],histSelf),"
        "}));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got == {
        'homeRecipient': 'Waiting for your reply',
        'homeProposer': 'Waiting for Staff 02(test)',
        'homeCounterProposer': 'Waiting for your reply',
        'homeCounterRecipient': 'Waiting for Staff 01(test)',
        'homeOpen': 'Waiting for a colleague',
        'fullCoordinator': 'Waiting for Staff 02(test)',
        'fullRecipient': 'Waiting for your reply',
        # The one who asked reads the colleague's step, never their own button's words.
        'nextProposer': 'They choose a duty to give you',
        'nextRecipient': 'Offer a duty in return',
        'nextGiver': 'They accept or decline it',
        'colleagueDeclinedBy': 'Staff 02(test)',
        'colleagueStage': 'declined',
        'colleagueWord': 'Declined',
        'colleagueNextProposer': 'Declined by Staff 02(test)',
        'colleagueNextRecipient': 'You declined this swap offer',
        'colleagueEvent': 'Declined',
        'selfDeclinedBy': None,
        'selfStage': 'withdrawn',
        'selfWord': 'Withdrawn',
        'selfNext': 'Withdrawn before it was published',
        'selfEvent': 'Withdrawn',
    }, got


def test_home_open_offer_rows_read_as_requests_and_never_print_null(client_modules):
    """Home's my_requests row keeps open_offer and the recipient's name but never their id: an untaken open offer reads
    as Requests names it, and a taken one names both people (also for a row without open_offer, as older Homes sent)."""
    script = (
        f"const req=await import({json.dumps((client_modules/'requests.js').as_uri())});"
        "const viewer={me:{person_id:'p3',identity_id:'i3',organisation:{timezone:'UTC'}}};"
        "const home={id:'s1',source:'swap',type:'swap',kind:'give',stage:'reply',status:'offered',effective_status:'offered',"
        "  open_offer:true,person_id:'p1',proposer_name:'Staff 01(test)',recipient_name:null,audience_pending:false,audience_failed:false};"
        "const rows={homeGive:home,homeSwap:{...home,kind:'exchange'},homeGiveNoFlag:(({open_offer,...r})=>r)(home),"
        "  requestsGive:{...home,recipient_person_id:null,proposer_person_id:'p1'},"
        "  homeTaken:{...home,status:'accepted',effective_status:'accepted',stage:'waiting',recipient_name:'Staff 02(test)'}};"
        "const as=id=>({me:{person_id:id}}),swap={...rows.homeTaken,kind:'exchange'};"
        "console.log(JSON.stringify({own:[req.ownRequestTitle(swap,as('p1')),req.ownRequestTitle(swap,as('p2')),req.ownRequestTitle(rows.homeTaken,as('p1')),"
        "  req.ownRequestTitle(rows.homeTaken,as('p2')),req.ownRequestTitle(home,as('p1'))],"
        "  ...Object.fromEntries(Object.entries(rows).map(([k,r])=>[k,[req.requestTitle(r),req.requestStageWord(r,viewer)]]))}));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got.pop('homeTaken')[0] == 'Staff 01(test) and Staff 02(test)'
    # On the reader's own Home: what it is and with whom, never their own name.
    assert got.pop('own') == ['Swap with Staff 02(test)', 'Swap with Staff 01(test)', 'Give-away to Staff 02(test)', 'Give-away from Staff 01(test)', 'Open give-away']
    assert got == {
        'homeGive': ['Open give-away', 'Waiting for a colleague'],
        'homeSwap': ['Open swap', 'Waiting for a colleague'],
        'homeGiveNoFlag': ['Open give-away', 'Waiting for a colleague'],
        'requestsGive': ['Open give-away', 'Waiting for a colleague'],
    }, got
    assert 'null' not in out.stdout


def test_home_phone_primary_aligns_with_phone_query_and_away_person_link_avoids_clip_wrapper(client_modules):
    """Compiled home.ts in Node:
    1. Home renders .phone-primary when phoneQuery.matches is true even with hooks.phone=false (desktop-continue),
       matching requests.ts, and renders the full text New request button on desktop.
    2. Away today renders linked people as button.link-button.person-link.truncate directly in li (no span.truncate
       wrapper clipping its focus ring), while Needs you keeps person-link inside small.truncate with tooltip fallback.
    3. A draft's check time wraps as a separate fact on phones and stays inline on desktop."""
    from .test_client_home_rota_strip import AT_REST, HOME_DOM

    script = (
        HOME_DOM
        + AT_REST
        + r"""
let phoneViewport = false;
const mqlListeners = new Set();
const mql = {
  get matches() { return phoneViewport; },
  addEventListener(_t, fn) { mqlListeners.add(fn); },
  removeEventListener(_t, fn) { mqlListeners.delete(fn); },
};
globalThis.matchMedia = globalThis.window.matchMedia = q =>
  (q.includes('720px') ? mql : { matches: false, addEventListener() {}, removeEventListener() {} });
"""
        + f"const domMod = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + f"const homeMod = await import({json.dumps((client_modules / 'home.js').as_uri())});\n"
        + r"""
const RealDate = Date;
const fixedMs = RealDate.parse('2026-10-15T09:00:00Z');
globalThis.Date = class extends RealDate {
  constructor(...a) { super(...(a.length ? a : [fixedMs])); }
  static now() { return fixedMs; }
};

answers(async url => {
  const path = String(url);
  const reply = body => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  if (path.startsWith('/api/home/rotas')) return reply({ workspaces: [], limit: 100, offset: 0, has_more: false });
  if (path.startsWith('/api/home')) return reply({
    attention: [{
      key: 'blocking', count: 1, rota_id: 'r1', checked_at: '2026-10-15T08:55:00Z',
    }, {
      key: 'leave_conflicts', count: 2,
      sample: [
        { person_id: 'p1', person: 'Staff 01(test)', start: '2026-10-16T08:00:00Z', end: '2026-10-16T12:00:00Z', rota_id: 'r1', rota_name: 'October', shift_id: 's1', assignment_id: 'a1' },
      ],
    }],
    rotas: 1, review_rotas: [], my_requests: [], recent_changes: [],
  });
  if (path.startsWith('/api/schedule/sessions')) return reply({ shifts: [], coverage: [], findings: [], people: {}, services: {}, locations: {} });
  if (path.startsWith('/api/calendar')) return reply({
    events: [
      { person_id: 'p1', kind: 'leave', leave_type_name: 'Annual', start: '2026-10-15T00:00:00Z', end: '2026-10-16T00:00:00Z', counts_as_unavailable: true },
      { person_id: null, kind: 'leave', leave_type_name: 'Annual', start: '2026-10-15T00:00:00Z', end: '2026-10-16T00:00:00Z', counts_as_unavailable: true },
    ],
    people: [{ id: 'p1', display_name: 'Staff 01(test)' }],
    pair_names: {},
  });
  if (path.startsWith('/api/content')) return reply({ items: [] });
  if (path.startsWith('/api/events')) return reply({ occurrences: [] });
  return reply({});
});

const runCase = async ({ roles, hooksPhone, matchesPhone }) => {
  phoneViewport = matchesPhone;
  const main = document.createElement('main');
  main.id = 'main';
  document.body.append(main);
  domMod.setWeekStart(0, 'UTC');
  const ctx = {
    me: {
      identity_id: 'id-1', person_id: 'p1', display_name: 'Role Tester', roles,
      organisation: { id: 'org-1', name: 'Org', timezone: 'UTC', week_start: 0 },
      department: { id: 'dept-1', name: 'Dept' },
      staff_swap_access: true,
    },
    permits: (...keys) => keys.some(k => domMod.hasAccess(roles, k)),
    catalogues: { assignment_types: [], locations: [], services: [], people: [{ id: 'p1', display_name: 'Staff 01(test)' }], categories: [] },
    navigate: () => {},
    setWorkspace: () => {},
    refresh: async () => {},
  };
  await homeMod.homePage(ctx, main, {
    openCatalogue: () => {},
    auditWords: () => ({ chip: 'change', verb: 'updated', what: '', colour: 'slate' }),
    selfApproved: () => {},
    subscription: { current: () => true, open: () => {} },
    readDutyCalendar: async () => ({ events: [], pair_names: {} }),
    allowed: () => true,
    phone: hooksPhone,
    reviewCount: () => {},
  });
  await atRest(main);
  const actionBtn = main.querySelector('.section-head .actions button');
  const awayLis = main.querySelectorAll('.home-away-list li');
  const linkedLi = awayLis.find(li => li.querySelector('.person-link')) || null;
  const unlinkedLi = awayLis.find(li => !li.querySelector('.person-link')) || null;
  const awayLink = linkedLi?.querySelector('.person-link') || null;
  const needSubSmall = main.querySelector('.home-need-items small.truncate');
  const draft = main.querySelector('[data-need="blocking"] small.truncate');
  const result = {
    btnClass: actionBtn?.className || '',
    btnAria: actionBtn?.getAttribute('aria-label') || '',
    btnText: actionBtn?.textContent?.trim() || '',
    awayLinkDirectInLi: awayLink ? awayLink.parentElement === linkedLi : null,
    awayLinkHasTruncate: awayLink ? awayLink.classList.contains('truncate') : null,
    awayWrapSpans: linkedLi ? linkedLi.querySelectorAll('span.truncate').length : null,
    awayUnlinkedTag: unlinkedLi?.kids?.[1]?.tag?.toLowerCase() || null,
    awayUnlinkedHasTruncate: unlinkedLi?.kids?.[1]?.classList?.contains('truncate') ?? null,
    draftText: draft.textContent,
    draftFacts: draft.querySelectorAll('.fact-line .fact').map(f => f.textContent),
    needHasLink: !!needSubSmall?.querySelector('.person-link'),
    needHasTitle: Boolean(needSubSmall?.getAttribute('title')),
  };
  main.remove();
  return result;
};

console.log(JSON.stringify({
  phoneContinue: await runCase({ roles: ['staff'], hooksPhone: false, matchesPhone: true }),
  phoneLite: await runCase({ roles: ['staff'], hooksPhone: true, matchesPhone: true }),
  desktopStaff: await runCase({ roles: ['staff'], hooksPhone: false, matchesPhone: false }),
  coordinatorHome: await runCase({ roles: ['coordinator'], hooksPhone: false, matchesPhone: false }),
}));
process.exit(0);
"""
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)

    # Desktop-continue at phone width must render .phone-primary icon button just like phoneLite.
    for key in ('phoneContinue', 'phoneLite'):
        assert 'phone-primary' in got[key]['btnClass'], (key, got[key])
        assert 'icon-button' in got[key]['btnClass'], (key, got[key])
        assert got[key]['btnAria'] == 'New request', (key, got[key])

        # Wrap whole facts with CSS separators. A literal middot could start the next line.
        assert got[key]['draftFacts'] == ['Must fix before submitting', 'checked 5 min ago']
        assert got[key]['draftText'] == 'Must fix before submitting checked 5 min ago'
    assert got['coordinatorHome']['draftText'] == 'Must fix before submitting · checked 5 min ago'

    # Desktop staff keeps full text primary button without .phone-primary.
    assert 'phone-primary' not in got['desktopStaff']['btnClass'], got['desktopStaff']
    assert got['desktopStaff']['btnText'] == 'New request', got['desktopStaff']

    # Away today places .truncate directly on the person-link button (no clipping span.truncate wrapper).
    coord = got['coordinatorHome']
    assert coord['awayLinkDirectInLi'] is True, coord
    assert coord['awayLinkHasTruncate'] is True, coord
    assert coord['awayWrapSpans'] == 0, coord
    assert coord['awayUnlinkedTag'] == 'span' and coord['awayUnlinkedHasTruncate'] is True, coord
    assert coord['needHasLink'] is True and coord['needHasTitle'] is True, coord


def test_home_keeps_one_primary_action_when_pwa_offers_are_active_and_add_stays_phone_scoped(client_modules):
    """Compiled home.ts + pwa.ts + requests.ts in Node:
    1. Phone Home with an active alerts offer ('Turn on') renders strictly one visible .primary button
       (the .phone-primary add control) and renders 'Turn on' as a non-primary secondary button.
    2. Phone Home with an active install offer ('Install' or iOS 'How to add') likewise renders strictly
       one visible .primary button and keeps the offer action secondary.
    3. Desktop Home never renders the phone offer row or competing visible .primary buttons.
    4. The phone Home add control has a usable accessible name ('New request') and navigates strictly
       to phone-scoped request creation (no New rota or desktop-only authoring/config/auto-schedule choices)."""
    from .test_client_home_rota_strip import HOME_DOM

    script = (
        HOME_DOM
        + r"""
const origClassListDesc = Object.getOwnPropertyDescriptor(N.prototype, 'classList');
Object.defineProperty(N.prototype, 'classList', {
  configurable: true,
  get() {
    const cl = origClassListDesc.get.call(this);
    cl.toggle = (c, force) => {
      const on = force === undefined ? !cl.contains(c) : !!force;
      if (on) cl.add(c); else cl.remove(c);
      return on;
    };
    return cl;
  },
});
let phoneViewport = true;
const mql = {
  get matches() { return phoneViewport; },
  addEventListener() {},
  removeEventListener() {},
};
globalThis.matchMedia = globalThis.window.matchMedia = q =>
  (q.includes('720px') ? mql : { matches: false, addEventListener() {}, removeEventListener() {} });

let currentUa = 'Mozilla/5.0 (Linux; Android 15) Chrome/131.0.0.0 Mobile';
Object.defineProperty(globalThis, 'navigator', {
  configurable: true,
  get: () => ({
    userAgent: currentUa,
    platform: 'Linux',
    maxTouchPoints: 5,
    serviceWorker: {
      ready: Promise.resolve({ pushManager: { getSubscription: async () => null } }),
    },
  }),
});
globalThis.PushManager = function PushManager() {};
globalThis.Notification = { permission: 'default' };
"""
        + f"const domMod = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + f"const homeMod = await import({json.dumps((client_modules / 'home.js').as_uri())});\n"
        + f"const pwaMod = await import({json.dumps((client_modules / 'pwa.js').as_uri())});\n"
        + f"const reqMod = await import({json.dumps((client_modules / 'requests.js').as_uri())});\n"
        + r"""
const RealDate = Date;
const fixedMs = RealDate.parse('2026-10-15T09:00:00Z');
globalThis.Date = class extends RealDate {
  constructor(...a) { super(...(a.length ? a : [fixedMs])); }
  static now() { return fixedMs; }
};

globalThis.fetch = async url => {
  const path = String(url);
  const reply = body => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  if (path.startsWith('/api/me/push')) return reply({
    readiness: 'ready',
    enabled: true,
    public_key: 'BTestKey',
    key_id: 'k1',
    installations: [],
    policy: { push_enabled: true, lock_screen_detail: 'event', event_defaults: {}, revision: 1, events: {} },
    preferences: { revision: 1, events: [], event_channels: {}, detail: null, detail_cap: 'event', email_configured: false },
  });
  if (path.startsWith('/api/home/rotas')) return reply({ workspaces: [], limit: 100, offset: 0, has_more: false });
  if (path.startsWith('/api/home')) return reply({ attention: [], rotas: 1, review_rotas: [], my_requests: [], recent_changes: [] });
  if (path.startsWith('/api/schedule/sessions')) return reply({ shifts: [], coverage: [], findings: [], people: {}, services: {}, locations: {} });
  if (path.startsWith('/api/calendar')) return reply({ events: [], people: [], pair_names: {} });
  if (path.startsWith('/api/content')) return reply({ items: [] });
  if (path.startsWith('/api/events')) return reply({ occurrences: [] });
  return reply({});
};

const isVisible = node => {
  for (let p = node; p; p = p.parentElement) {
    if (p.hidden) return false;
  }
  return true;
};

const runCase = async ({ roles, personId = 'p1', hooksPhone, matchesPhone, offerInstall = false }) => {
  phoneViewport = matchesPhone;
  localStorage.removeItem('rota.offer.dismissed');
  pwaMod.forgetPushStatus();
  if (offerInstall) {
    const ev = new Event('beforeinstallprompt');
    ev.prompt = async () => {};
    ev.userChoice = Promise.resolve({ outcome: 'dismissed' });
    window.dispatchEvent(ev);
  } else {
    window.dispatchEvent(new Event('appinstalled'));
  }

  const main = document.createElement('main');
  main.id = 'main';
  document.body.append(main);
  domMod.setWeekStart(0, 'UTC');
  const navigated = [];
  const ctx = {
    me: {
      identity_id: 'id-1',
      person_id: personId,
      display_name: 'Role Tester',
      roles,
      organisation: { id: 'org-1', name: 'Org', timezone: 'UTC', week_start: 0 },
      department: { id: 'dept-1', name: 'Dept' },
      staff_swap_access: true,
    },
    permits: (...keys) => keys.some(k => domMod.hasAccess(roles, k)),
    catalogues: {
      assignment_types: [{ id: 'at1', name: 'Clinic', active: true }],
      location_types: [{ id: 'lt1', name: 'Site', active: true }],
      locations: [{ id: 'loc1', name: 'Ward', active: true }],
      services: [{ id: 'svc1', name: 'Main', active: true }],
      people: [{ id: 'p1', display_name: 'Staff 01(test)' }],
      categories: [],
    },
    navigate: to => navigated.push(to),
    setWorkspace: () => {},
    refresh: async () => {},
  };

  await homeMod.homePage(ctx, main, {
    openCatalogue: () => {},
    auditWords: () => ({ chip: 'change', verb: 'updated', what: '', colour: 'slate' }),
    selfApproved: () => {},
    subscription: { current: () => true, open: () => {} },
    readDutyCalendar: async () => ({ events: [], pair_names: {} }),
    allowed: () => true,
    phone: hooksPhone,
    reviewCount: () => {},
  });
  for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));

  const visibleButtons = main.querySelectorAll('button').filter(isVisible);
  const primaries = visibleButtons.filter(b => b.classList.contains('primary'));
  const offer = main.querySelector('.app-offer');
  const offerAction = offer ? offer.querySelector('.actions button:not(.bare)') : null;
  const headerAdd = main.querySelector('.section-head .actions button');
  if (headerAdd && hooksPhone) headerAdd.click();

  const requestChoices = reqMod.creatableRequestKinds(
    ctx,
    { wishes: { budget_points: 10, used: 0, period: 'month', start: '2026-10-01' } },
    true,
  ).map(([kind, label]) => ({ kind, label }));

  const out = {
    primaryCount: primaries.length,
    primaries: primaries.map(b => ({
      cls: b.className,
      aria: b.getAttribute('aria-label') || '',
      text: b.textContent.trim(),
    })),
    offerKind: offer ? offer.getAttribute('data-offer') : null,
    offerBtn: offerAction ? { cls: offerAction.className, text: offerAction.textContent.trim() } : null,
    headerAdd: headerAdd ? {
      cls: headerAdd.className,
      aria: headerAdd.getAttribute('aria-label') || '',
      tip: headerAdd.getAttribute('data-tip') || '',
      text: headerAdd.textContent.trim(),
    } : null,
    navigated,
    requestChoices,
  };
  main.remove();
  return out;
};

const results = {
  phoneStaffAlerts: await runCase({ roles: ['staff'], hooksPhone: true, matchesPhone: true }),
  phoneCoordinatorAlerts: await runCase({ roles: ['coordinator'], hooksPhone: true, matchesPhone: true }),
  phoneCoordinatorStaffAlerts: await runCase({ roles: ['coordinator', 'staff'], hooksPhone: true, matchesPhone: true }),
  phoneApproverAlerts: await runCase({ roles: ['approver'], personId: null, hooksPhone: true, matchesPhone: true }),
  phoneStaffInstall: await runCase({ roles: ['staff'], hooksPhone: true, matchesPhone: true, offerInstall: true }),
  desktopStaffAlerts: await runCase({ roles: ['staff'], hooksPhone: false, matchesPhone: false }),
  desktopCoordinatorAlerts: await runCase({ roles: ['coordinator'], hooksPhone: false, matchesPhone: false }),
  desktopCoordinatorInstall: await runCase({ roles: ['coordinator'], hooksPhone: false, matchesPhone: false, offerInstall: true }),
  desktopApproverAlerts: await runCase({ roles: ['approver'], personId: null, hooksPhone: false, matchesPhone: false }),
};

// Also check the iOS 'How to add' install offer from pwa.ts directly.
currentUa = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1';
const iosPwa = await import("""
        + json.dumps((client_modules / 'pwa.js').as_uri() + '?ios=1')
        + r""");
const iosHost = document.createElement('div');
document.body.append(iosHost);
iosHost.append(iosPwa.offerRow());
for (let i = 0; i < 6; i++) await new Promise(r => setTimeout(r, 0));
const iosBtn = iosHost.querySelector('.app-offer .actions button:not(.bare)');
results.iosInstallBtn = iosBtn ? { cls: iosBtn.className, text: iosBtn.textContent.trim() } : null;
iosHost.remove();

console.log(JSON.stringify(results));
process.exit(0);
"""
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)

    allowed_phone_request_kinds = {'leave', 'record', 'weekly', 'overtime', 'wish', 'swap', 'other'}
    forbidden_choice_terms = ('rota', 'rule', 'auto-schedule', 'config', 'role', 'setting', 'system')

    # 1. Phone Home with active alerts offer: strictly one visible .primary (the phone add action),
    #    and 'Turn on' is non-primary (secondary).
    for key in ('phoneStaffAlerts', 'phoneCoordinatorAlerts', 'phoneCoordinatorStaffAlerts'):
        case = got[key]
        assert case['offerKind'] == 'alerts', (key, case)
        assert case['offerBtn'] is not None and case['offerBtn']['text'] == 'Turn on', (key, case)
        assert 'primary' not in case['offerBtn']['cls'].split(), (key, case)
        assert 'secondary' in case['offerBtn']['cls'].split(), (key, case)
        assert case['primaryCount'] == 1, (key, case)
        assert 'phone-primary' in case['primaries'][0]['cls'].split(), (key, case)
        assert case['headerAdd']['aria'] == 'New request', (key, case)
        assert case['headerAdd']['tip'] == 'New request', (key, case)
        assert case['navigated'] == ['requests?new=1'], (key, case)
        kinds = {c['kind'] for c in case['requestChoices']}
        assert kinds and kinds <= allowed_phone_request_kinds, (key, case['requestChoices'])
        for choice in case['requestChoices']:
            lower = choice['label'].lower()
            assert not any(term in lower for term in forbidden_choice_terms), (key, choice)

    # Role without a header add button still keeps the alerts offer secondary (never promotes it to primary).
    approver_phone = got['phoneApproverAlerts']
    assert approver_phone['offerKind'] == 'alerts', approver_phone
    assert approver_phone['offerBtn']['text'] == 'Turn on', approver_phone
    assert 'primary' not in approver_phone['offerBtn']['cls'].split(), approver_phone
    assert 'secondary' in approver_phone['offerBtn']['cls'].split(), approver_phone
    assert approver_phone['primaryCount'] == 0, approver_phone

    # 2. Phone Home with active install offer ('Install' and iOS 'How to add'): strictly one primary, offer secondary.
    install_case = got['phoneStaffInstall']
    assert install_case['offerKind'] == 'install', install_case
    assert install_case['offerBtn']['text'] == 'Install', install_case
    assert 'primary' not in install_case['offerBtn']['cls'].split(), install_case
    assert 'secondary' in install_case['offerBtn']['cls'].split(), install_case
    assert install_case['primaryCount'] == 1, install_case
    assert 'phone-primary' in install_case['primaries'][0]['cls'].split(), install_case

    assert got['iosInstallBtn'] is not None and got['iosInstallBtn']['text'] == 'How to add', got['iosInstallBtn']
    assert 'primary' not in got['iosInstallBtn']['cls'].split(), got['iosInstallBtn']
    assert 'secondary' in got['iosInstallBtn']['cls'].split(), got['iosInstallBtn']

    # 3. Desktop Home never renders .app-offer and never renders competing visible .primary buttons.
    for key, expected_primary in (
        ('desktopStaffAlerts', 'New request'),
        ('desktopCoordinatorAlerts', 'New rota'),
        ('desktopCoordinatorInstall', 'New rota'),
        ('desktopApproverAlerts', None),
    ):
        case = got[key]
        assert case['offerKind'] is None and case['offerBtn'] is None, (key, case)
        if expected_primary is None:
            assert case['primaryCount'] == 0, (key, case)
        else:
            assert case['primaryCount'] == 1, (key, case)
            assert case['primaries'][0]['text'] == expected_primary, (key, case)



def test_pending_absences_date_the_action_on_desktop_and_phone(client_modules):
    day = '2026-10-04'
    items = [
        {'key': 'absence_pending', 'count': 1, 'sample': [{'day': day, 'shift_id': 's', 'status': status}]}
        for status in ('draft', 'submitted')]
    for key in ('reviews', 'resubmit', 'returned', 'to_publish'):
        items.append({'key': key, 'count': 1, 'absence_days': [day], 'rota_id': 'r', 'rota_name': 'October',
                      'sample': [{'rota_id': 'r', 'rota_name': 'October', 'reason': 'Check cover'}],
                      'amendment': {'changes': 1, 'reasons': []}})
    rows = needs(client_modules, items)['rows']
    assert all(r['phone'] and 'Sun 4 Oct' in r['context'] for r in rows)
    assert rows[0]['context'].endswith(' · not sent')
    assert rows[1]['context'].endswith(' · waiting for approval')
    assert [r['title'] for r in rows[2:]] == [
        'Amendment to review', 'Rota to resubmit', 'Returned to you', 'Ready to publish']
    assert all(r['context'].startswith('Absence · ') for r in rows[2:])
    assert 'Check cover' in rows[4]['context']
