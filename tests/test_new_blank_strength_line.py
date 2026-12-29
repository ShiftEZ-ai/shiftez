"""Regression tests for #4644: a new rule line without a strength follows the broader line on each date
and shows its strength and any date it changes before proposing."""
from datetime import date, timedelta
import uuid

import pytest

from apps.api.snapshots import domain_snapshot
from apps.api.db import transaction
from apps.api import models as m
from packages.domain.rule_lines import default_line_strengths
from packages.domain.validation import evaluate
from .test_client_read_recovery import run
from .test_rule_catalogue_api import approve, line, propose


def _rank(category_id):
    return {'conditions': [{'field': 'category_ids', 'values': [category_id]}]}


def _person(person_id):
    return {'conditions': [{'field': 'person_ids', 'values': [person_id]}]}


def _check(h, catalogue_id, lines, *, day=None, version=1):
    body = {'catalogue_version': version, 'lines': lines, **({'day': day} if day else {})}
    response = h.client('coordinator').post(f'/api/rules/catalogue/{catalogue_id}/check', json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _next_week_start(h, today, *, min_days=10):
    """Return a future date >= today + min_days aligned to the organisation's week_start."""
    week_start = h.get('coordinator', '/api/me')['organisation']['week_start']
    day = today + timedelta(days=min_days)
    offset = (week_start - day.weekday()) % 7
    return day + timedelta(days=offset)


def _setup_week_duties(h, start_day, count=2):
    """Create a draft workspace starting on `start_day` with `count` duties for person 0 in that week."""
    end_day = start_day + timedelta(days=7)
    ws = h.workspace(f'Week {start_day}', start_day.isoformat(), end_day.isoformat())
    for offset in range(count):
        duty_day = start_day + timedelta(days=offset)
        ws = h.shift(
            ws,
            people=[h.seed['people'][0]],
            start=f'{duty_day.isoformat()}T08:00:00+02:00',
            end=f'{duty_day.isoformat()}T12:00:00+02:00',
        )['workspace']
    return ws


def _rule_findings(h, ws, policy_id):
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, ws['id'])
        snap = domain_snapshot(db, workspace)
    return [f for f in evaluate(snap)['findings'] if f.get('rule_id') == policy_id]


@pytest.mark.parametrize('before_level,after_level,before_sev,after_sev', [
    ('mandatory', 'medium', 'error', 'warning'),
    ('medium', 'mandatory', 'warning', 'error'),
], ids=['mandatory-to-advisory', 'advisory-to-mandatory'])
@pytest.mark.parametrize('level_mode', ['explicit_none', 'omitted'])
def test_new_blank_strength_line_follows_broader_line_changing_on_later_date(
    h, before_level, after_level, before_sev, after_sev, level_mode
):
    """#4644: When broader lines change strength on a future date, a new line without a strength keeps
    level=None, reports today's strength plus the future change date before proposing, and follows
    each broader line on its respective dates after activation."""
    today_str = h.get('coordinator', '/api/rules/catalogue')['day']
    today = date.fromisoformat(today_str)
    change_day = _next_week_start(h, today, min_days=10)
    change_str = change_day.isoformat()

    broad_before = line(ends_on=change_str, numbers={'max': {'value': 6, 'level': before_level}})
    broad_after = line(starts_on=change_str, numbers={'max': {'value': 6, 'level': after_level}})
    active = approve(h, propose(h, 'duties_per_week', [broad_before, broad_after])['record'])

    new_num = {'value': 1, 'level': None} if level_mode == 'explicit_none' else {'value': 1}
    narrow = line(who=_rank(h.seed['category']), numbers={'max': new_num})

    # Pre-proposal check reports today's strength AND the date it changes, without freezing level.
    checked = _check(h, 'duties_per_week', [broad_before, broad_after, narrow], day=today_str)
    assert not checked['issues']
    checked_narrow = next(ln for ln in checked['lines'] if ln['id'] == narrow['id'])
    assert checked_narrow['numbers']['max']['level'] is None
    assert checked['applied_strengths'][narrow['id']] == {'max': [before_level]}
    assert checked['strength_changes'][narrow['id']] == {'max': [{'from': change_str, 'levels': [after_level]}]}

    # Propose & activate: stored line keeps level=None (never frozen to one strength for all dates).
    proposed = propose(
        h, 'duties_per_week', [broad_before, broad_after, narrow],
        policy_id=active['id'], revision=active['revision'],
    )['record']
    stored_narrow = next(ln for ln in proposed['definition']['rule']['lines'] if ln['id'] == narrow['id'])
    assert stored_narrow['numbers']['max'] == {'value': 1, 'level': None}

    # Waiting proposal check also surfaces strength_changes for the approver.
    waiting_entry = next(
        e for e in h.get('approver', f'/api/rules/catalogue?day={today_str}')['entries']
        if e['id'] == 'duties_per_week'
    )
    assert waiting_entry['proposed']['check']['applied_strengths'][narrow['id']] == {'max': [before_level]}
    assert waiting_entry['proposed']['check']['strength_changes'][narrow['id']] == {
        'max': [{'from': change_str, 'levels': [after_level]}]
    }

    saved = approve(h, proposed)

    # Catalogue read on today vs on change_day reflects each date's effective strength.
    entry_today = next(
        e for e in h.get('auditor', f'/api/rules/catalogue?day={today_str}')['entries']
        if e['id'] == 'duties_per_week'
    )
    entry_after = next(
        e for e in h.get('auditor', f'/api/rules/catalogue?day={change_str}')['entries']
        if e['id'] == 'duties_per_week'
    )
    assert entry_today['applied_strengths'][narrow['id']] == {'max': [before_level]}
    assert entry_after['applied_strengths'][narrow['id']] == {'max': [after_level]}

    # Domain evaluation before change_day vs from change_day enforces each date's strength on the new line.
    week_before = change_day - timedelta(days=7)
    ws_before = _setup_week_duties(h, week_before, count=2)
    ws_after = _setup_week_duties(h, change_day, count=2)
    findings_before = _rule_findings(h, ws_before, saved['id'])
    findings_after = _rule_findings(h, ws_after, saved['id'])
    assert {f['severity'] for f in findings_before} == {before_sev}, findings_before
    assert {f['severity'] for f in findings_after} == {after_sev}, findings_after


def test_new_blank_strength_line_when_single_dated_broader_line_ends_and_falls_back(h):
    """When a dated advisory broader line ends with no successor, fallback mandatory applies from its end date."""
    today_str = h.get('coordinator', '/api/rules/catalogue')['day']
    change_str = (date.fromisoformat(today_str) + timedelta(days=10)).isoformat()

    broad = line(ends_on=change_str, numbers={'max': {'value': 6, 'level': 'high'}})
    active = approve(h, propose(h, 'duties_per_week', [broad])['record'])
    narrow = line(who=_rank(h.seed['category']), numbers={'max': {'value': 1, 'level': None}})

    checked = _check(h, 'duties_per_week', [broad, narrow], day=today_str)
    assert not checked['issues']
    assert next(ln for ln in checked['lines'] if ln['id'] == narrow['id'])['numbers']['max']['level'] is None
    assert checked['applied_strengths'][narrow['id']] == {'max': ['high']}
    assert checked['strength_changes'][narrow['id']] == {'max': [{'from': change_str, 'levels': ['mandatory']}]}

    proposed = propose(
        h, 'duties_per_week', [broad, narrow],
        policy_id=active['id'], revision=active['revision'],
    )['record']
    assert next(ln for ln in proposed['definition']['rule']['lines'] if ln['id'] == narrow['id'])['numbers']['max'] == {
        'value': 1, 'level': None,
    }


@pytest.mark.parametrize('level_mode', ['explicit_none', 'omitted'])
def test_new_blank_strength_line_when_broader_line_changed_before_today(h, level_mode):
    """When the broader line changed before today, an undated new blank-strength line resolves to today's
    unchanging strength with no future change, while an explicitly backdated line crossing the change keeps None."""
    today_str = h.get('coordinator', '/api/rules/catalogue')['day']
    past_change = (date.fromisoformat(today_str) - timedelta(days=10)).isoformat()
    earlier_start = (date.fromisoformat(today_str) - timedelta(days=20)).isoformat()

    broad_past = line(ends_on=past_change, numbers={'max': {'value': 6, 'level': 'mandatory'}})
    broad_now = line(starts_on=past_change, numbers={'max': {'value': 6, 'level': 'medium'}})
    active = approve(h, propose(h, 'duties_per_week', [broad_past, broad_now])['record'])

    new_num = {'value': 1, 'level': None} if level_mode == 'explicit_none' else {'value': 1}
    undated = line(who=_rank(h.seed['category']), numbers={'max': new_num})

    checked = _check(h, 'duties_per_week', [broad_past, broad_now, undated], day=today_str)
    assert not checked['issues']
    assert next(ln for ln in checked['lines'] if ln['id'] == undated['id'])['numbers']['max']['level'] == 'medium'
    assert checked['applied_strengths'][undated['id']] == {'max': ['medium']}
    assert undated['id'] not in checked['strength_changes']

    proposed = propose(
        h, 'duties_per_week', [broad_past, broad_now, undated],
        policy_id=active['id'], revision=active['revision'],
    )['record']
    assert next(ln for ln in proposed['definition']['rule']['lines'] if ln['id'] == undated['id'])['numbers']['max'] == {
        'value': 1, 'level': 'medium',
    }
    h.command('coordinator', 'policy.decline', {'reason': 'Clean up past-change proposal'}, proposed['id'], proposed['revision'])

    # An explicitly backdated line spanning past_change crosses both strengths and keeps level=None.
    backdated_num = {'value': 2, 'level': None} if level_mode == 'explicit_none' else {'value': 2}
    backdated = line(who=_person(h.seed['people'][0]), starts_on=earlier_start, numbers={'max': backdated_num})
    checked_backdated = _check(h, 'duties_per_week', [broad_past, broad_now, backdated], day=today_str)
    assert not checked_backdated['issues']
    assert next(ln for ln in checked_backdated['lines'] if ln['id'] == backdated['id'])['numbers']['max']['level'] is None
    assert checked_backdated['applied_strengths'][backdated['id']] == {'max': ['medium']}
    assert backdated['id'] not in checked_backdated['strength_changes']


@pytest.mark.parametrize('broad_level', ['mandatory', 'high'])
def test_new_blank_strength_line_when_broader_line_does_not_change(h, broad_level):
    """When the broader line never changes, a new blank-strength line (explicit None or omitted) resolves to that
    constant strength with no future change; an existing line later set to blank keeps level=None."""
    today_str = h.get('coordinator', '/api/rules/catalogue')['day']
    broad = line(numbers={'max': {'value': 6, 'level': broad_level}})
    active = approve(h, propose(h, 'duties_per_week', [broad])['record'])

    explicit_blank = line(who=_rank(h.seed['category']), numbers={'max': {'value': 1, 'level': None}})
    checked_blank = _check(h, 'duties_per_week', [broad, explicit_blank], day=today_str)
    assert not checked_blank['issues']
    assert next(ln for ln in checked_blank['lines'] if ln['id'] == explicit_blank['id'])['numbers']['max']['level'] == broad_level
    assert checked_blank['applied_strengths'][explicit_blank['id']] == {'max': [broad_level]}
    assert explicit_blank['id'] not in checked_blank['strength_changes']

    saved_blank = approve(h, propose(
        h, 'duties_per_week', [broad, explicit_blank],
        policy_id=active['id'], revision=active['revision'],
    )['record'])
    assert next(ln for ln in saved_blank['definition']['rule']['lines'] if ln['id'] == explicit_blank['id'])['numbers']['max'] == {
        'value': 1, 'level': broad_level,
    }

    # Existing line edited back to blank keeps level=None (follows broader line).
    edited = {**explicit_blank, 'numbers': {'max': {'value': 1, 'level': None}}}
    edited_proposed = propose(
        h, 'duties_per_week', [broad, edited],
        policy_id=saved_blank['id'], revision=saved_blank['revision'],
    )['record']
    assert next(ln for ln in edited_proposed['definition']['rule']['lines'] if ln['id'] == explicit_blank['id'])['numbers']['max'] == {
        'value': 1, 'level': None,
    }
    h.command('coordinator', 'policy.decline', {'reason': 'Clean up edit proposal'}, edited_proposed['id'], edited_proposed['revision'])

    omitted = line(who=_person(h.seed['people'][0]), numbers={'max': {'value': 2}})
    checked_omitted = _check(h, 'duties_per_week', [broad, omitted], day=today_str)
    assert not checked_omitted['issues']
    assert next(ln for ln in checked_omitted['lines'] if ln['id'] == omitted['id'])['numbers']['max']['level'] == broad_level
    assert checked_omitted['applied_strengths'][omitted['id']] == {'max': [broad_level]}
    assert omitted['id'] not in checked_omitted['strength_changes']


def test_explicit_strength_unchanged_and_mandatory_safety_invariants_preserved(h):
    """Explicit written strength stays unchanged; advice never weakens an existing mandatory limit;
    ALWAYS_MANDATORY_KINDS (rest_between_duties) remain mandatory and reject advisory authoring."""
    today_str = h.get('coordinator', '/api/rules/catalogue')['day']
    today = date.fromisoformat(today_str)
    change_day = _next_week_start(h, today, min_days=10)
    change_str = change_day.isoformat()

    # 1. Explicit strength stays unchanged even beside changing broader lines.
    broad_before = line(ends_on=change_str, numbers={'max': {'value': 6, 'level': 'mandatory'}})
    broad_after = line(starts_on=change_str, numbers={'max': {'value': 6, 'level': 'medium'}})
    active = approve(h, propose(h, 'duties_per_week', [broad_before, broad_after])['record'])
    explicit = line(who=_rank(h.seed['category']), numbers={'max': {'value': 1, 'level': 'high'}})
    checked = _check(h, 'duties_per_week', [broad_before, broad_after, explicit], day=today_str)
    assert next(ln for ln in checked['lines'] if ln['id'] == explicit['id'])['numbers']['max']['level'] == 'high'
    assert explicit['id'] not in checked['strength_changes']
    proposed = propose(
        h, 'duties_per_week', [broad_before, broad_after, explicit],
        policy_id=active['id'], revision=active['revision'],
    )['record']
    assert next(ln for ln in proposed['definition']['rule']['lines'] if ln['id'] == explicit['id'])['numbers']['max'] == {
        'value': 1, 'level': 'high',
    }
    h.command('coordinator', 'policy.decline', {'reason': 'Clean up explicit proposal'}, proposed['id'], proposed['revision'])

    # 2. Existing mandatory limit is never replaced by advisory strength (even via blank-strength inheritance).
    mandatory_everyone = line(numbers={'max': {'value': 1, 'level': 'mandatory'}})
    advisory_rank = line(who=_rank(h.seed['category']), starts_on=change_str, numbers={'max': {'value': 5, 'level': 'medium'}})
    blank_person = line(who=_person(h.seed['people'][0]), numbers={'max': {'value': 5, 'level': None}})
    saved_must = approve(h, propose(
        h, 'duties_per_week', [mandatory_everyone, advisory_rank, blank_person],
        policy_id=active['id'], revision=active['revision'],
    )['record'])
    ws_after = _setup_week_duties(h, change_day, count=2)
    findings_after = _rule_findings(h, ws_after, saved_must['id'])
    assert any(f['severity'] == 'error' for f in findings_after), findings_after

    # 3. ALWAYS_MANDATORY_KINDS stay mandatory and reject advisory authoring.
    rest_broad = line(numbers={'min': {'value': 11, 'level': 'mandatory'}})
    rest_blank = line(who=_rank(h.seed['category']), numbers={'min': {'value': 12, 'level': None}})
    rest_check = _check(h, 'rest_between_duties', [rest_broad, rest_blank], day=today_str)
    assert not rest_check['issues']
    assert rest_check['applied_strengths'][rest_blank['id']] == {'min': ['mandatory']}
    assert rest_blank['id'] not in rest_check['strength_changes']

    rest_advisory = line(who=_rank(h.seed['category']), numbers={'min': {'value': 12, 'level': 'medium'}})
    propose(h, 'rest_between_duties', [rest_broad, rest_advisory], status=422)


def test_v2_workload_limit_blank_strength_follows_changing_broader_line_and_shows_schedule(h):
    """Catalogue v2 (workload_limit): a new blank-strength line keeps level=None, reports today's strength and
    the future change date in /check and /detail, and follows the broader line on each date."""
    department = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {'rule_catalogue': True, 'reason': 'Enable v2 catalogue'},
              department['id'], department['revision'])
    today_str = h.get('coordinator', '/api/rules/catalogue?version=2')['day']
    change_str = (date.fromisoformat(today_str) + timedelta(days=10)).isoformat()
    period = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}

    broad_before = line(ends_on=change_str, numbers={'max': {'value': 6, 'level': 'mandatory'}}, **period)
    broad_after = line(starts_on=change_str, numbers={'max': {'value': 6, 'level': 'high'}}, **period)
    active = approve(h, propose(h, 'workload_limit', [broad_before, broad_after], catalogue_version=2)['record'])

    narrow = line(who=_rank(h.seed['category']), numbers={'max': {'value': 1, 'level': None}}, **period)
    checked = _check(h, 'workload_limit', [broad_before, broad_after, narrow], day=today_str, version=2)
    assert not checked['issues']
    assert next(ln for ln in checked['lines'] if ln['id'] == narrow['id'])['numbers']['max']['level'] is None
    assert checked['applied_strengths'][narrow['id']] == {'max': ['mandatory']}
    assert checked['strength_changes'][narrow['id']] == {'max': [{'from': change_str, 'levels': ['high']}]}

    saved = approve(h, propose(
        h, 'workload_limit', [broad_before, broad_after, narrow],
        catalogue_version=2, policy_id=active['id'], revision=active['revision'],
    )['record'])
    assert next(ln for ln in saved['definition']['rule']['lines'] if ln['id'] == narrow['id'])['numbers']['max'] == {
        'value': 1, 'level': None,
    }
    detail = h.get('coordinator', f"/api/rules/catalogue/workload_limit/detail?version=2&day={today_str}&line_id={narrow['id']}")
    assert detail['check']['applied_strengths'][narrow['id']] == {'max': ['mandatory']}
    assert detail['check']['strength_changes'][narrow['id']] == {'max': [{'from': change_str, 'levels': ['high']}]}


def test_default_line_strengths_domain_unit_cases():
    """Direct domain check of default_line_strengths across changing, past-changed, and unchanging broader lines."""
    rule = {'id': 'duties_per_week'}
    broad_before = {'id': str(uuid.uuid4()), 'ends_on': '2026-10-11', 'numbers': {'max': {'value': 6, 'level': 'mandatory'}}}
    broad_after = {'id': str(uuid.uuid4()), 'starts_on': '2026-10-11', 'numbers': {'max': {'value': 6, 'level': 'medium'}}}
    rank_who = _rank(str(uuid.uuid4()))

    # Omitted level beside changing broader lines -> None (follows each date).
    omitted = {'id': str(uuid.uuid4()), 'who': rank_who, 'numbers': {'max': {'value': 1}}}
    out = default_line_strengths(rule, [broad_before, broad_after, omitted], {broad_before['id'], broad_after['id']})
    assert out[2]['numbers']['max']['level'] is None

    # Explicit level=None beside changing broader lines -> None (follows each date).
    explicit_changing = {'id': str(uuid.uuid4()), 'who': rank_who, 'numbers': {'max': {'value': 1, 'level': None}}}
    out_changing = default_line_strengths(rule, [broad_before, broad_after, explicit_changing], {broad_before['id'], broad_after['id']})
    assert out_changing[2]['numbers']['max']['level'] is None

    # Explicit level=None beside an unchanging broader line -> takes that constant strength on first authoring.
    constant_broad = {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 6, 'level': 'mandatory'}}}
    explicit_none = {'id': str(uuid.uuid4()), 'who': rank_who, 'numbers': {'max': {'value': 1, 'level': None}}}
    out_const = default_line_strengths(rule, [constant_broad, explicit_none], {constant_broad['id']})
    assert out_const[1]['numbers']['max']['level'] == 'mandatory'

    # Omitted level beside a single unchanging broader line -> takes that constant strength.
    omitted_const = {'id': str(uuid.uuid4()), 'who': rank_who, 'numbers': {'max': {'value': 1}}}
    out_single = default_line_strengths(rule, [constant_broad, omitted_const], {constant_broad['id']})
    assert out_single[1]['numbers']['max']['level'] == 'mandatory'

    # Omitted level starting on or after the change date -> takes only broad_after's strength.
    after_only = {'id': str(uuid.uuid4()), 'who': rank_who, 'starts_on': '2026-10-11', 'numbers': {'max': {'value': 1}}}
    out_after = default_line_strengths(rule, [broad_before, broad_after, after_only], {broad_before['id'], broad_after['id']})
    assert out_after[2]['numbers']['max']['level'] == 'medium'


def test_client_pre_proposal_preview_shows_strength_and_change_date(client_modules):
    """Compiled client modules: broaderStrengthChoice, numberFields, lineSays, and changeList show
    today's strength and the date it changes before proposing, and stay quiet when strength does not change."""
    run(client_modules, r"""
const {broaderStrengthChoice,broaderStrength}=await mod('rule_check_api.js');
const {numberFields,lineSays,namer}=await mod('rule_catalogue.js');
const {lineWords,changeList,strengthChangeWords}=await mod('rule_words.js');
const {RULE_CATALOGUE}=await mod('generated_tables.js');

const entry=RULE_CATALOGUE.find(e=>e.id==='duties_per_week');
const maxOnly={...entry,numbers:{max:entry.numbers.max}};
const rank={match:'all',conditions:[{field:'category_ids',op:'any',values:['r1']}]};
const testCtx={me:{display_name:'Coordinator',department:{name:'Dept'}},catalogues:{categories:[{id:'r1',name:'Senior'}],tags:[]}};
const names=namer(testCtx);
const tierOf=l=>l.who?.conditions?.length?2:1;

const b1={id:'b1',ends_on:'2026-10-11',numbers:{max:{value:6,level:'mandatory'}}};
const b2={id:'b2',starts_on:'2026-10-11',numbers:{max:{value:6,level:'medium'}}};
const bConst={id:'bc',numbers:{max:{value:6,level:'mandatory'}}};
const bEnded={id:'be',ends_on:'2026-10-11',numbers:{max:{value:6,level:'high'}}};

// 1. broaderStrengthChoice detects changing/incomplete broader lines vs unchanging ones.
const freshRank={id:'n1',who:rank,numbers:{}};
assert.equal(broaderStrengthChoice(freshRank,[b1,b2],'max',tierOf),'inherit');
assert.equal(broaderStrength(freshRank,[b1,b2],'max',tierOf),null);
assert.equal(broaderStrengthChoice(freshRank,[bEnded],'max',tierOf),'inherit');
assert.equal(broaderStrengthChoice(freshRank,[bConst],'max',tierOf),'mandatory');
assert.equal(broaderStrength(freshRank,[bConst],'max',tierOf),'mandatory');
// Starting after past change date: only b2 overlaps and covers all dates.
assert.equal(broaderStrengthChoice({...freshRank,starts_on:'2026-10-20'},[b1,b2],'max',tierOf),'medium');

// 2. numberFields defaults a fresh rank line to Inherit (level=null) when broader lines change,
//    updates when Who changes via refreshBroader(), and renders the schedule hint only when changes exist.
const w={id:'n1',numbers:{}};
const read=[];
let liveApplied={max:['mandatory']};
let liveChanges={max:[{from:'2026-10-11',levels:['medium']}]};
const fields=numberFields(maxOnly,w,true,read,undefined,()=>'',
  k=>broaderStrengthChoice(w,[b1,b2],k,tierOf),()=>liveApplied,true,undefined,()=>liveChanges,'2026-10-01');
main.replaceChildren(fields.node);
// Initially Who is Everyone -> no broader line -> default medium; once Who becomes Senior -> Inherit (null).
w.who=rank;
fields.refreshBroader();
const input=fields.node.querySelector('input[type="number"]');
input.value='1';
read.forEach(r=>r());
assert.deepEqual(w.numbers.max,{value:1,level:null});
const chip=fields.node.querySelector('.rc-strength');
assert.equal(chip.dataset.level,'inherit');
assert.equal(chip.textContent,'↰ Mandatory');
assert.ok(chip.dataset.tip.includes('advisory · medium from 11 Oct 2026'),chip.dataset.tip);
const schedule=fields.node.querySelector('.rc-strength-schedule');
assert.equal(schedule.hidden,false);
assert.equal(schedule.textContent,'Mandatory now; advisory · medium from 11 Oct 2026.');

// 3. lineSays ("This line says") states today's strength and the change date before proposing.
const saysChanging=lineSays(entry,w,names,{who:null,where:null},undefined,{},liveApplied,liveChanges).map(n=>typeof n==='string'?n:n.textContent).join('');
assert.ok(saysChanging.includes('(mandatory; advisory · medium from 11 Oct 2026)'),saysChanging);

// Reverse direction: advisory -> mandatory.
const saysReverse=lineSays(entry,w,names,{who:null,where:null},undefined,{},{max:['medium']},{max:[{from:'2026-10-11',levels:['mandatory']}]}).map(n=>typeof n==='string'?n:n.textContent).join('');
assert.ok(saysReverse.includes('(advisory · medium; mandatory from 11 Oct 2026)'),saysReverse);

// 4. Propose confirmation dialog (changeList / lineWords) shows today's strength and change date.
const diffList=changeList(entry,[b1,b2],[b1,b2,w],names,{},undefined,{},{[w.id]:liveApplied},{},{[w.id]:liveChanges});
assert.ok(diffList.textContent.includes('Mandatory (advisory · medium from 11 Oct 2026)'),diffList.textContent);

// 5. Quiet when broader line changed before today or does not change (no future changes): schedule unmounted from DOM.
liveChanges=undefined;
fields.refreshStrengths();
assert.equal(fields.node.querySelector('.rc-strength-schedule'),null);
const saysSteady=lineSays(entry,w,names,{who:null,where:null},undefined,{},{max:['medium']},undefined).map(n=>typeof n==='string'?n:n.textContent).join('');
assert.ok(saysSteady.includes('(advisory · medium)')&&!saysSteady.includes('from 11 Oct'),saysSteady);
const wordsSteady=lineWords(entry,w,names,4,{},{max:['medium']},undefined);
assert.ok(wordsSteady.includes('Advisory · medium')&&!wordsSteady.includes('from '),wordsSteady);
assert.equal(strengthChangeWords(undefined),'');
""")
