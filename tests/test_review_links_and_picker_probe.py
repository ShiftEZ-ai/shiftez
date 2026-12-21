"""Synthetic regression probes. API: pending review links for a personal workload quota and a combined department rule
in the classic and modern Rules layouts, and a multi-person, multi-clinic line. UI (real compiled client modules in
Node with the shared fake DOM): the large searchable multiselect picker under delayed renders."""
import json
import subprocess
import uuid

import pytest

from apps.worker.main import process_one
from tests.test_client_empty_picker_next_steps import PICKER_DOM
from tests.test_client_reach_list_repaint import CLONE
from tests.test_contextual_feasibility import use_checked_activation
from tests.test_rule_catalogue_api import approve, line, person, propose
from tests.test_scheduling_facts_api import decide, replace, workload


def attention(h, role='approver'):
    return {row['key']: row for row in h.get(role, '/api/home')['attention']}


def facts_of(h, person_id, role='coordinator'):
    return h.get(role, f'/api/people/{person_id}/scheduling-facts')


def in_draft(h, workspace):
    """The draft's own inputs after a baseline refresh: the personal records and rules its check reads."""
    refreshed = h.refresh_draft_baseline(h.detail(workspace)['workspace'])
    return refreshed, h.snapshot(refreshed)


def test_personal_quota_review_link_is_explicit_independent_and_survives_reload_and_refresh(h):
    person_id = h.seed['people'][0]
    draft = h.shift(h.workspace('Personal quota review draft'))['workspace']
    first = decide(h, h.command('coordinator', 'person.workload.propose', workload(h, 5))['fact'])['fact']
    pending = replace(h, first, 4)
    assert pending['status'] == 'proposed' and pending['replaces_id'] == first['id']

    # The Home link opens the pending change in Requests for an independent approver, with old and new values.
    item = next(row for row in attention(h)['scheduling_facts']['sample'] if row['id'] == pending['id'])
    assert item['link_target'] == '#requests?open=' + pending['id'] and item['can_decide'] is True
    detail = h.get('approver', '/api/requests/all?id=' + pending['id'])
    assert detail['item']['id'] == pending['id'] and detail['item']['can_decide'] is True
    assert detail['fact']['replaces_id'] == first['id'] and detail['history']
    assert first['data']['line']['numbers']['max']['value'] == 5
    assert detail['fact']['data']['line']['numbers']['max']['value'] == 4
    assert (detail['item']['measure'], detail['item']['period']['kind']) == ('duties', 'calendar_week')

    # A link the reader may not open, or one that names nothing, fails explicitly rather than showing an empty page.
    h.get('staff', '/api/requests/all?id=' + pending['id'], status=404)
    h.get('approver', '/api/requests/all?id=' + str(uuid.uuid4()), status=404)
    assert 'scheduling_facts' not in attention(h, 'coordinator')

    # Separation of duties: the proposer and a reader without approval cannot decide it.
    h.command('coordinator', 'person.workload.activate', {'reason': 'Proposer approving their own change'},
              pending['id'], pending['revision'], status=403)
    h.command('auditor', 'person.workload.activate', {'reason': 'Auditor approving'},
              pending['id'], pending['revision'], status=403)

    # Projected impact: the overlapping draft's check of the pending change, run by the worker.
    job = h.command('approver', 'job.create', {'workspace_id': draft['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': pending['id'], 'expected_revision': pending['revision']}]},
        revision=draft['revision'])['job']
    assert process_one(h.app.state.engine)
    checked = h.get('approver', '/api/jobs/' + job['id'])['job']
    assert checked['status'] == 'succeeded' and checked['result']['full_feasibility_established'], checked['result']

    # A stale link (an old revision) is refused explicitly and changes nothing.
    stale = h.command('approver', 'person.workload.activate', {'reason': 'Old revision'},
                      pending['id'], pending['revision'] + 1, status=409)
    assert stale['error']['code'] == 'STALE_REVISION'
    assert [row['id'] for row in facts_of(h, person_id)['active']] == [first['id']]

    activated = decide(h, pending)['fact']
    assert activated['status'] == 'active'
    again = decide(h, activated, status=409)
    assert again['error']['code'], again

    # After a reload (fresh sessions) the approval stands and the predecessor is history.
    h.clients.clear()
    own = facts_of(h, person_id, 'approver')
    assert [row['id'] for row in own['active']] == [pending['id']]
    assert {row['id']: row['status'] for row in own['history']} == {first['id']: 'retired'}
    assert 'scheduling_facts' not in attention(h)

    # The draft keeps the approved amount after its baseline is refreshed.
    _, snapshot = in_draft(h, draft)
    amounts = {row['id']: row['data']['line']['numbers']['max']['value'] for row in snapshot['scheduling_facts']
               if row['person_id'] == person_id and row.get('status', 'active') == 'active'}
    assert amounts == {pending['id']: 4}, snapshot['scheduling_facts']

    # A superseded proposal (declined) cannot be approved from its old link.
    newer = replace(h, activated, 3)
    declined = decide(h, newer, 'decline')['fact']
    assert declined['status'] == 'declined'
    refused = decide(h, declined, status=409)
    assert refused['error']['code'], refused


@pytest.mark.parametrize('modern', [False, True], ids=['classic', 'modern'])
def test_combined_rule_review_link_in_classic_and_modern_layouts(h, modern):
    department = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {'rule_catalogue': modern, 'reason': 'Synthetic layout for review links'},
              department['id'], department['revision'])
    assert h.get('approver', '/api/me')['department']['display_settings']['rule_catalogue'] is modern

    who, services = h.seed['people'][0], h.seed['services'][:2]
    everyone = line(numbers={'max': {'value': 5, 'level': 'mandatory'}})
    mine = line(who=person(who), where={'conditions': [{'field': 'service_ids', 'values': services}]},
                numbers={'max': {'value': 4, 'level': 'mandatory'}})
    active = approve(h, propose(h, 'duties_per_week', [everyone, mine])['record'])
    draft = h.shift(h.workspace('Combined rule review draft'))['workspace']
    changed = {**mine, 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}}
    pending = propose(h, 'duties_per_week', [everyone, changed], policy_id=active['id'],
                      revision=active['revision'])['record']
    assert pending['status'] == 'proposed'

    rules = attention(h)['rules']
    assert rules['link_target'] == '#rules?source=' + pending['id'], rules
    review = h.get('approver', f"/api/policies/{pending['id']}/review")
    assert any(row['workspace_id'] == draft['id'] for row in review['effect']), review
    h.get('staff', f"/api/policies/{pending['id']}/review", status=403)
    h.get('auditor', f"/api/policies/{pending['id']}/review", status=403)
    h.get('approver', f'/api/policies/{uuid.uuid4()}/review', status=404)

    use_checked_activation(h)
    h.command('coordinator', 'policy.activate', {'reason': 'Proposer approving'},
              pending['id'], pending['revision'], status=403)

    # A declined proposal's link fails explicitly on review and on approval.
    declined = h.command('approver', 'policy.decline', {'reason': 'Decline to test the old link'},
                         pending['id'], pending['revision'])['record']
    assert declined['status'] == 'retired' and not declined['active']  # declined: kept in history with retired rules
    assert h.get('approver', f"/api/policies/{declined['id']}/review", status=409)['error']['code'] == 'WORKFLOW_STATE'
    assert h.command('approver', 'policy.activate', {'reason': 'Approving a declined proposal'},
                     declined['id'], declined['revision'], status=409)['error']['code'] == 'WORKFLOW_STATE'

    again = propose(h, 'duties_per_week', [everyone, changed], policy_id=active['id'],
                    revision=active['revision'])['record']
    draft = h.detail(draft)['workspace']
    job = h.command('approver', 'job.create', {'workspace_id': draft['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': again['id'], 'expected_revision': again['revision']}]},
        revision=draft['revision'])['job']
    assert process_one(h.app.state.engine)
    assert h.get('approver', f"/api/policies/{again['id']}/review")['ready'] is True
    activated = h.command('approver', 'policy.activate', {'reason': 'Approved after the draft check',
                          'check_job_ids': [job['id']]}, again['id'], again['revision'])['record']
    assert activated['status'] == 'active'

    h.clients.clear()
    live = {p['id']: p for p in h.get('approver', '/api/catalogues')['policies']}
    retired = {p['id'] for p in h.get('approver', '/api/policies?status=retired')['policies']}
    assert live[activated['id']]['status'] == 'active' and active['id'] in retired
    lines = live[activated['id']]['definition']['rule']['lines']
    assert [(row['id'], row['numbers']['max']['value']) for row in lines] == [(everyone['id'], 5), (mine['id'], 3)]
    _, snapshot = in_draft(h, draft)
    assert activated['id'] in {row.get('_source_policy_id', row['id']) for row in snapshot['policies']}


def test_multi_person_and_multi_clinic_line_round_trips_through_check_reach_and_approval(h):
    people, services = h.seed['people'][:3], h.seed['services'][:2]
    scoped = line(who={'conditions': [{'field': 'person_ids', 'values': people}]},
                  where={'conditions': [{'field': 'service_ids', 'values': services}]},
                  numbers={'max': {'value': 4, 'level': 'mandatory'}})
    checked = h.client('coordinator').post('/api/rules/catalogue/duties_per_week/check', json={'lines': [scoped]})
    assert checked.status_code == 200 and checked.json()['issues'] == [], checked.text
    activated = approve(h, propose(h, 'duties_per_week', [scoped])['record'])
    [saved] = activated['definition']['rule']['lines']
    assert saved['who']['conditions'][0]['values'] == people
    assert saved['where']['conditions'][0]['values'] == services
    h.clients.clear()
    reach = h.get('approver', f"/api/policies/reach?day=2026-10-04&policy_id={activated['id']}")
    assert reach['reach'][activated['id']] == len(people), reach


# The shared fake DOM (test_client_empty_picker_next_steps.py, test_client_reach_list_repaint.py) plus what a docked
# panel needs: its selector parser reads a tag as letters only (test_client_dock_focus_after_modal.py), so add h1-h6.
PRELUDE = PICKER_DOM + CLONE + r"""
const baseMatches=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();return /^h[1-6]$/.test(p)?this.tagName===p.toUpperCase():baseMatches.call(this,p);});};
globalThis.CSS={escape:s=>String(s).replace(/([^a-zA-Z0-9_-])/g,'\\$1')};
globalThis.requestAnimationFrame??=f=>setTimeout(f,0);
// As in a browser, a checkbox el() creates unticked (it skips `checked: false`) reads false, never undefined.
Object.defineProperty(N.prototype,'checked',{get(){return this._checked??false;},set(v){this._checked=!!v;},configurable:true});
"""


def _node(client_modules, body):
    script = (PRELUDE + f"const MODS={json.dumps(str(client_modules))};"
              "const {pathToFileURL}=await import('node:url');const mod=f=>import(pathToFileURL(MODS+'/'+f).href);" + body)
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


PICKER_PROBE = r"""
const conditions=await mod('conditions.js'),ruleCatalogue=await mod('rule_catalogue.js'),sidePanel=await mod('side_panel.js');
const pad=(n,w)=>String(n).padStart(w,'0');
const peopleChoices=Array.from({length:250},(_,i)=>({value:`person-${pad(i+1,3)}`,label:`Clinician ${pad(i+1,3)}`,group:i<100?'Senior':'Trainee'}));
const clinicChoices=Array.from({length:30},(_,i)=>({value:`clinic-${pad(i+1,2)}`,label:`Clinic ${pad(i+1,2)}`,group:i<15?'Inpatient':'Outpatient'}));
const peopleFields=[{key:'person_ids',label:'Person',choices:peopleChoices}];
const clinicFields=[{key:'service_ids',label:'Clinic',choices:clinicChoices}];
const shell=document.createElement('div');shell.className='shell';body.append(shell);
let dockClosed=0,who=null,where=null,reachBox=null;
sidePanel.dockPanel({key:'rule-line',className:'rc-line-panel',title:'Line editor probe',onClose:()=>{dockClosed++;},
  build:d=>{
    reachBox=document.createElement('span');reachBox.className='rc-lp-count';d.body.append(reachBox);
    who=conditions.conditionBuilder(peopleFields,{match:'all',conditions:[{field:'person_ids',op:'any',values:[]}]},{allOf:true});
    where=conditions.conditionBuilder(clinicFields,{match:'all',conditions:[{field:'service_ids',op:'any',values:[]}]},{allOf:true});
    d.body.append(who.root,where.root);
  }});
const dock=()=>document.querySelector('.dock-panel');
const link=text=>{const b=document.createElement('button');b.className='rc-reach-link';b.setAttribute('aria-expanded','false');b.append(text);return b;};
const input=(s,v)=>{s.value=v;s.dispatchEvent(new Event('input',{bubbles:true}));};
const pick=label=>{
  input(document.querySelector('.picker .picker-search'),label);
  const row=[...document.querySelectorAll('.picker .picker-row')].find(n=>(n.textContent||'').includes(label));
  if(!row)throw new Error('No row for '+label);row.click();};
// A browser runs the picker's window capture listener before the key reaches the search and bubbles to the panel's
// aside; the fake DOM has no phases, so the capture step runs first and the key goes on only if it was not stopped.
const key=()=>Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'Escape'});
const escape=()=>{const e=key();window.dispatchEvent(e);const stopped=e.cancelBubble,prevented=e.defaultPrevented;
  const s=document.querySelector('.picker .picker-search')||dock();
  if(!stopped&&s)s.dispatchEvent(key());return {stopped,prevented};};
const later=ms=>new Promise(r=>setTimeout(r,ms));
const out={};
who.root.querySelector('.pick-button').click();
out.overflow=document.querySelector('.picker .picker-more')?.textContent||'';
// Fast picks with delayed renders between them: a reach repaint and a field refresh land while the list is open.
pick('Clinician 005');
setTimeout(()=>ruleCatalogue.keepSame(reachBox,[' · ',link('1 person')]),0);
setTimeout(()=>who.setFields(peopleFields),0);
pick('Clinician 245');
await later(5);
pick('Clinician 120');
setTimeout(()=>ruleCatalogue.keepSame(reachBox,[' · ',link('3 people')]),0);
await later(5);
out.afterDelayed={picker:!!document.querySelector('.picker'),dock:!!dock(),reach:reachBox.textContent};
const search=document.querySelector('.picker .picker-search');
out.esc1={...escape(),search:search.value,picker:!!document.querySelector('.picker'),dock:!!dock(),dockClosed};
out.esc2={...escape(),picker:!!document.querySelector('.picker'),dock:!!dock(),dockClosed};
who.root.querySelector('.pick-button').click();
out.reopenedChosen=[...document.querySelectorAll('.picker .picker-row.chosen')].map(n=>n.textContent.trim()).sort();
pick('Clinician 010');
document.querySelector('.picker .picker-done').click();
out.whoPayload=who.read();
out.whoReview=who.root.dataset.reviewValue;
out.whoSummary=conditions.conditionsText(out.whoPayload,(_f,v)=>peopleChoices.find(c=>c.value===v)?.label||v,()=>'Person');
where.root.querySelector('.pick-button').click();
pick('Clinic 03');
setTimeout(()=>where.setFields(clinicFields),0);
await later(5);
pick('Clinic 27');
document.querySelector('.picker .picker-done').click();
out.wherePayload=where.read();
out.whereReview=where.root.dataset.reviewValue;
out.end={picker:!!document.querySelector('.picker'),dock:!!dock(),dockClosed};
// Control: with no list open the same Escape reaches the panel and closes it, so "stays open" above is the picker's doing.
out.control={...escape(),dock:!!dock(),dockClosed};
out.failures=failures;
console.log(JSON.stringify(out));process.exit(0);
"""


def test_large_multiselect_picker_keeps_every_choice_and_the_line_editor_under_delayed_renders(client_modules):
    got = _node(client_modules, PICKER_PROBE)
    assert got['failures'] == [], got
    assert got['overflow'] == 'Showing 200 of 250 · type to narrow', got
    assert got['afterDelayed'] == {'picker': True, 'dock': True, 'reach': ' · 3 people'}, got
    # Escape first clears the search, then closes the list only; the docked line editor stays open both times.
    assert got['esc1'] == {'stopped': True, 'prevented': True, 'search': '', 'picker': True, 'dock': True, 'dockClosed': 0}
    assert got['esc2'] == {'stopped': True, 'prevented': True, 'picker': False, 'dock': True, 'dockClosed': 0}
    assert got['reopenedChosen'] == ['Clinician 005', 'Clinician 120', 'Clinician 245'], got
    people = ['person-005', 'person-245', 'person-120', 'person-010']
    assert got['whoPayload'] == {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': people}]}
    names = 'Person is any of Clinician 005, Clinician 245, Clinician 120, Clinician 010'
    assert got['whoReview'] == got['whoSummary'] == names
    assert got['wherePayload'] == {'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['clinic-03', 'clinic-27']}]}
    assert got['whereReview'] == 'Clinic is any of Clinic 03, Clinic 27'
    assert got['end'] == {'picker': False, 'dock': True, 'dockClosed': 0}
    assert got['control'] == {'stopped': False, 'prevented': False, 'dock': False, 'dockClosed': 1}
