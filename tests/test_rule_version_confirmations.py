"""The retire and restore confirmations, and a retired rule's impact preview, say what the change itself then does.

GET /api/policies/{id}/retirement answers what a retire brings back, and GET /api/policies/{id}/restoration whether a
restore applies the rule again and which versions it retires again: each read runs the change's own rule. The change
refuses (STALE_PREVIEW), changing nothing, when it would do anything other than what its confirmation showed."""
import pytest

from packages.contracts.schemas import ENDED_REASON, MAX_MERGED_RULES, PolicyDefinition

from .test_rule_catalogue_api import approve, propose
from .test_rule_version_retire_undo import ENTRY, active_row, grouped, in_force, now, statuses, versions


@pytest.fixture(autouse=True)
def provenance_writer(monkeypatch):
    """These tests prove the new history format (common.RULE_PROVENANCE_WRITER: off, writing the previous format, until
    its follow-up switches it on); a test of the previous format switches it off again."""
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', True)


def brings_back(h, row, role='approver'):
    return h.client(role).get(f"/api/policies/{row['id']}/retirement")


def restoration(h, row, role='approver'):
    return h.client(role).get(f"/api/policies/{row['id']}/restoration")


def shown(rows):
    return [{'id': r['id'], 'revision': r['revision']} for r in rows]


def test_retirement_read_matches_what_the_retire_brings_back(h):
    a, b, c = versions(h)
    response = brings_back(h, c)
    assert response.status_code == 200, response.text
    assert [r['id'] for r in response.json()['brings_back']] == [b['id']]
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    assert retired['restored_ids'] == [b['id']]
    # A to B to C, C retired: C, a later approved version, replaced B, so retiring B brings back no predecessor (never
    # A), and the read says so first.
    b = active_row(h, b)
    assert brings_back(h, b).json() == {'brings_back': []}
    retired = h.command('approver', 'policy.retire', {'reason': 'No longer needed', 'brings_back': []}, b['id'], b['revision'])
    assert retired['restored_ids'] == []
    assert statuses(h, a, b, c) == ['retired', 'retired', 'retired']


def test_confirmation_reads_are_for_approvers(h):
    a, b, c = versions(h)
    assert brings_back(h, c, 'coordinator').status_code == 403
    h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    assert restoration(h, c, 'coordinator').status_code == 403
    assert restoration(h, c).status_code == 200
    # Only a rule that was in force and is retired now can be restored.
    assert restoration(h, active_row(h, b)).status_code == 409


def test_confirmation_reads_name_each_version_as_its_history_does(h):
    a, b, c = versions(h)
    [row] = brings_back(h, c).json()['brings_back']
    [listed] = [v for v in h.get('approver', f'/api/rules/catalogue/{ENTRY}/history?version=2')['policies'] if v['id'] == b['id']]
    keys = ('id', 'revision', 'name', 'created_at', 'starts_on', 'approved_by', 'approved_by_name', 'definition')
    # And whether it applies to rotas once the change is made (`active`).
    assert row == {**{key: listed[key] for key in keys}, 'active': True}
    assert row['approved_by_name'] and row['created_at'] and row['definition']['rule']['lines']
    h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    [row] = restoration(h, c).json()['retiring']
    [listed] = [v for v in h.get('approver', f'/api/rules/catalogue/{ENTRY}/history?version=2')['policies'] if v['id'] == b['id']]
    assert row == {**{key: listed[key] for key in keys}, 'active': True}


def test_a_retire_does_what_its_confirmation_showed_or_nothing(h):
    a, b, c = versions(h)
    [back] = shown(brings_back(h, c).json()['brings_back'])
    # Shown "B comes back", but this reason (a rule that has ended) brings nothing back: refused, nothing changes.
    for payload in ({'reason': f'{ENDED_REASON}: synthetic', 'brings_back': [back]},
                    {'reason': 'Back to the earlier limit', 'brings_back': []},
                    {'reason': 'Back to the earlier limit', 'brings_back': [{**back, 'revision': back['revision'] + 1}]}):
        refused = h.command('approver', 'policy.retire', payload, c['id'], c['revision'], status=409)
        assert refused['error']['code'] == 'STALE_PREVIEW'
    assert statuses(h, a, b, c) == ['retired', 'retired', 'active']
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit', 'brings_back': [back]},
                        c['id'], c['revision'])
    assert retired['restored_ids'] == [b['id']] and in_force(h) == (b['id'], 4)


def test_an_ended_rule_retire_without_a_confirmation_brings_nothing_back(h):
    a, b, c = versions(h)
    retired = h.command('approver', 'policy.retire', {'reason': f'{ENDED_REASON}: synthetic'}, c['id'], c['revision'])
    assert retired['restored_ids'] == [] and statuses(h, a, b, c) == ['retired', 'retired', 'retired']


def test_retirement_read_after_a_returned_version_is_revised_again(h):
    """A to B to C; retiring C brings B back; B is revised to D. Retiring D brings B back, and the read says so."""
    a, b, c = versions(h)
    h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    b = active_row(h, b)
    lines = [{**line, 'numbers': {'max': {'value': 2, 'level': 'mandatory'}}} if line.get('who') else line
             for line in b['definition']['rule']['lines']]
    check = h.client('coordinator').post(f'/api/rules/catalogue/{ENTRY}/check', json={'catalogue_version': 2, 'lines': lines})
    assert check.status_code == 200, check.text
    d = approve(h, propose(h, ENTRY, lines, catalogue_version=2, reason='Synthetic run limit', policy_id=b['id'],
                           revision=b['revision'], acknowledged=[o['line_id'] for o in check.json()['overlaps']])['record'])
    assert in_force(h) == (d['id'], 2)
    back = brings_back(h, d).json()['brings_back']
    assert [r['id'] for r in back] == [b['id']]
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit', 'brings_back': shown(back)},
                        d['id'], d['revision'])
    assert retired['restored_ids'] == [b['id']] and in_force(h) == (b['id'], 4)


def test_a_restore_does_what_its_confirmation_showed_or_nothing(h):
    a, b, c = versions(h)
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])['record']
    plan = restoration(h, c).json()
    assert plan['active'] is True and [r['id'] for r in plan['retiring']] == [b['id']]
    [leaving] = shown(plan['retiring'])
    for retiring in ([], [{**leaving, 'revision': leaving['revision'] + 1}], [leaving, {'id': a['id'], 'revision': 1}]):
        refused = h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit', 'retiring': retiring},
                            c['id'], retired['revision'], status=409)
        assert refused['error']['code'] == 'STALE_PREVIEW'
    assert in_force(h) == (b['id'], 4) and statuses(h, a, b, c) == ['retired', 'active', 'retired']
    restored = h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit', 'retiring': [leaving]},
                         c['id'], retired['revision'])
    assert [r['id'] for r in restored['retired']] == [b['id']] and in_force(h) == (c['id'], 3)


def test_restoration_read_says_when_a_rule_comes_back_inactive(h):
    # G23 review finding 4 (seventh round): a real version approved switched off (not a patched reader). Its
    # restoration read says it comes back switched off, and the restore leaves it so.
    proposed = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic switched-off cap', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'active': False, 'definition': {'rule': {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}}})['record']
    approved = approve(h, proposed)
    assert approved['status'] == 'active' and approved['active'] is False
    retired = h.command('approver', 'policy.retire', {'reason': 'Ended for the test'}, approved['id'],
                        approved['revision'])['record']
    plan = restoration(h, approved).json()
    assert plan['active'] is False and plan['retiring'] == []
    restored = h.command('approver', 'policy.restore', {'reason': 'Back again', 'retiring': []}, approved['id'],
                         retired['revision'])['record']
    assert restored['status'] == 'active' and restored['active'] is False


def test_impact_preview_of_a_retired_rule_is_what_its_restore_leaves(h, monkeypatch):
    from apps.api import main
    a, b, c = versions(h)
    calls = []
    real = main.policy_impact

    def recorded(db, actor, policy, **options):
        calls.append((policy.id, options))
        return real(db, actor, policy, **options)
    monkeypatch.setattr(main, 'policy_impact', recorded)
    # In force: the rule as it applies now.
    assert 'restoration' not in h.get('approver', f"/api/policies/{c['id']}/impact")
    assert calls.pop() == (c['id'], {})
    h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    # Retired: as restoring it leaves the rotas being planned, in force as approved and without B, which it retires again.
    preview = h.get('approver', f"/api/policies/{c['id']}/impact")
    assert preview['restoration'] == {'active': True, 'retiring': [b['id']]}
    policy_id, options = calls.pop()
    # The rotas the restore changes, compared before and after.
    assert policy_id == c['id'] and isinstance(options.pop('workspaces'), list)
    assert options == {'retired_ids': [b['id']], 'active': True, 'compare': True}
    assert now(h, c)['status'] == 'retired' and in_force(h) == (b['id'], 4)


def test_retire_and_restore_confirmation_words(client_modules):
    import json
    import subprocess
    policy = {'id': 'pol-c', 'name': 'Days in a row', 'definition': {'merged_ids': ['pol-b'], 'rule': {'kind': 'catalogue'}}}
    version = {'id': 'pol-b', 'revision': 4, 'name': 'Days in a row', 'created_at': '2026-11-02T09:00:00Z',
               'approved_by': 'approver-id', 'approved_by_name': 'Second approver', 'definition': {'rule': {}}}
    other = {**version, 'id': 'pol-x', 'name': 'Duty cap', 'approved_by_name': None}
    script = (
        f"const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
        "const [p,v,o]=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify([m.retireWords(p,[v]).words,m.retireWords(p,[]).words,"
        "m.restoreWords(p,{active:true,retiring:[v]}).words,m.restoreWords(p,{active:false,retiring:[v,o]},'approver-id').words,"
        "m.restoreWords(p,{active:true,retiring:[]}).words]));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([policy, version, other])],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    retire_one, retire_none, restore_one, restore_inactive, restore_alone = json.loads(result.stdout)
    assert retire_one.startswith('This version stops applying and the version it replaced applies again, as approved: the version of ')
    assert retire_one.endswith(', approved by Second approver. Published rotas keep the rules they were approved under.')
    # No predecessor comes back: it says so, never that the version it replaced applies again.
    assert 'No earlier version comes back: the version it replaced stays retired.' in retire_none
    assert 'applies again' not in retire_none
    assert restore_one.startswith('It applies again as it was approved, to rotas being planned. '
                                  'The version in force now is retired again: the version of ')
    assert restore_inactive.startswith('It comes back inactive, as it was before it was retired: it does not apply to '
                                       'rotas being planned. The 2 versions in force now are retired again: the version of ')
    assert '; Duty cap, the version of ' in restore_inactive and restore_inactive.count('approved by you') == 1
    assert restore_alone == ('It applies again as it was approved, to rotas being planned. '
                             'Published rotas keep the rules they were approved under.')


def test_confirmation_reads_say_whether_each_version_applies_again_as_approved(h):
    # G23 review finding 2: a version approved inactive comes back inactive. The retirement read says so for each
    # version (a mixed group: one inactive, one in force), as the retire then sets them; the restoration read names
    # each version it retires again with the state it has now.
    (a, b), g = grouped(h, (False, True))
    back = brings_back(h, g).json()['brings_back']
    assert {r['id']: r['active'] for r in back} == {a['id']: False, b['id']: True}
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules', 'brings_back': shown(back)},
                        g['id'], g['revision'])
    assert {r['id']: r['active'] for r in retired['restored']} == {a['id']: False, b['id']: True}
    assert [now(h, row)['active'] for row in (a, b)] == [False, True]
    plan = restoration(h, now(h, g)).json()
    assert plan['active'] is True and {r['id']: r['active'] for r in plan['retiring']} == {a['id']: False, b['id']: True}
    # The Undo of the restore brings them back as they were again: one inactive, one in force.
    restored = h.command('approver', 'policy.restore', {'reason': 'One rule again', 'retiring': shown(plan['retiring'])},
                         g['id'], now(h, g)['revision'])
    assert restored['record']['active'] is True and statuses(h, a, b, g) == ['retired', 'retired', 'active']
    undone = h.command('approver', restored['undo']['kind'], restored['undo']['payload'], restored['undo']['target_id'],
                       restored['undo']['expected_revision'])
    assert {r['id']: r['active'] for r in undone['restored']} == {a['id']: False, b['id']: True}


def test_a_rule_approved_inactive_is_restored_inactive_as_its_confirmation_says(h):
    # G23 review finding 2: the restoration read and the restore agree that a group approved inactive comes back
    # inactive (the page's Restore message reads the restore's record).
    (a,), g = grouped(h, (True,), group_enabled=False)
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    plan = restoration(h, now(h, g)).json()
    assert plan['active'] is False and [(r['id'], r['active']) for r in plan['retiring']] == [(a['id'], True)]
    restored = h.command('approver', 'policy.restore', {'reason': 'One rule again', 'retiring': shown(plan['retiring'])},
                         g['id'], now(h, g)['revision'])
    assert restored['record']['active'] is False and statuses(h, a, g) == ['retired', 'active']


@pytest.mark.parametrize('count', [1001, MAX_MERGED_RULES])
def test_a_confirmation_names_as_many_versions_as_a_group_replaces(h, count):
    # G23 review finding 4: a retire or restore names up to as many versions as a grouped rule replaces (one bound for
    # both); a valid list that is not what the change does is refused as stale, changing nothing.
    import uuid
    from apps.api.services.policies import RestoreDecision, RetireDecision
    ids = [str(uuid.uuid4()) for _ in range(count)]
    PolicyDefinition.model_validate({'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, 'merged_ids': ids})
    refs = [{'id': i, 'revision': 2} for i in ids]
    assert len(RetireDecision.model_validate({'reason': 'Synthetic', 'brings_back': refs}).brings_back) == count
    assert len(RestoreDecision.model_validate({'reason': 'Synthetic', 'retiring': refs}).retiring) == count
    a, b, c = versions(h)
    refused = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit', 'brings_back': refs},
                        c['id'], c['revision'], status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW'
    h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    refused = h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit', 'retiring': refs},
                        c['id'], now(h, c)['revision'], status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW'
    assert statuses(h, a, b, c) == ['retired', 'active', 'retired']


def test_a_confirmation_over_the_bound_is_refused(h):
    import uuid
    from pydantic import ValidationError
    from apps.api.services.policies import RestoreDecision, RetireDecision
    ids = [str(uuid.uuid4()) for _ in range(MAX_MERGED_RULES + 1)]
    refs = [{'id': i, 'revision': 2} for i in ids]
    for model, field in ((RetireDecision, 'brings_back'), (RestoreDecision, 'retiring')):
        with pytest.raises(ValidationError):
            model.model_validate({'reason': 'Synthetic', field: refs})
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate({'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, 'merged_ids': ids})
    a, b, c = versions(h)
    refused = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit', 'brings_back': refs},
                        c['id'], c['revision'], status=422)
    assert refused['error']['code'] != 'STALE_PREVIEW'
    assert statuses(h, a, b, c) == ['retired', 'retired', 'active']


def test_mixed_and_inactive_confirmation_and_message_words(client_modules):
    # G23 review finding 2: each view's retire and restore words and messages say which versions apply again and which
    # come back inactive (the server's `active`), never that an inactive version applies.
    import json
    import subprocess
    policy = {'id': 'pol-g', 'name': 'Duty cap', 'definition': {'merged_ids': ['pol-a', 'pol-b'], 'rule': {'kind': 'max_duties'}}}
    on = {'id': 'pol-b', 'revision': 4, 'name': 'Duty cap B', 'created_at': '2026-11-02T09:00:00Z', 'approved_by': 'x',
          'approved_by_name': 'Second approver', 'definition': {'rule': {}}, 'active': True}
    off = {**on, 'id': 'pol-a', 'name': 'Duty cap A', 'active': False}
    script = (
        f"const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
        "const [p,on,off]=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify([m.retireWords(p,[off,on]).words,m.retireWords(p,[off]).words,m.retireWords(p,[on]).words,"
        "m.returnedWords(p,[off,on],[{id:'pol-a',active:false},{id:'pol-b',active:true}]),"
        "m.returnedWords(p,[on],[{id:'pol-b',active:true}]),"
        "m.restoreWords(p,{active:true,retiring:[off,on]}).words,"
        "m.restoredWords({active:false},0),m.restoredWords({active:true},2)]));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([policy, on, off])],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    mixed, inactive, active, returned_mixed, returned_one, restore_mixed, restored_inactive, restored = json.loads(result.stdout)
    assert mixed.startswith('It stops applying to rotas being planned. The 2 rules it replaced come back as they were '
                            'approved. Applies again: Duty cap B, the version of ')
    assert '. Back inactive or switched off, not applying to rotas being planned: Duty cap A, the version of ' in mixed
    assert inactive.startswith('This version stops applying. The version it replaced comes back as it was approved, '
                               'inactive or switched off: it does not apply to rotas being planned: Duty cap A, ')
    assert 'applies again' not in inactive and 'apply again' not in inactive
    assert active.startswith('This version stops applying and the version it replaced applies again, as approved: Duty cap B')
    assert returned_mixed.startswith('The 2 rules it replaced come back as they were approved. Applies again: Duty cap B')
    assert 'Back inactive or switched off, not applying to rotas being planned: Duty cap A' in returned_mixed
    assert returned_one.startswith('The version it replaced applies again: Duty cap B, the version of ')
    assert 'Duty cap A, the version of ' in restore_mixed and ' (not applying now); Duty cap B, ' in restore_mixed
    assert restored_inactive == ('Rule restored, inactive as it was before it was retired (it does not apply to rotas '
                                 'being planned).')
    assert restored == 'Rule restored. It applies again to rotas being planned, and the 2 versions it replaced are retired again.'


def test_switched_off_versions_are_named_as_not_applying(client_modules):
    # G23 review finding 2 (second round): a version enabled (active) but switched off (its rule's `on` is false)
    # applies nothing (packages/domain/rule_lines.py _expand); the words say so, as for an inactive one.
    import json
    import subprocess
    off = {'definition': {'merged_ids': ['pol-b'], 'rule': {'kind': 'catalogue', 'on': False}}}
    policy = {'id': 'pol-c', 'name': 'Days in a row', **off}
    on_policy = {**policy, 'definition': {'merged_ids': ['pol-b'], 'rule': {'kind': 'catalogue'}}}
    switched = {'id': 'pol-b', 'revision': 4, 'name': 'Days in a row', 'created_at': '2026-11-02T09:00:00Z',
                'approved_by': 'x', 'approved_by_name': 'Second approver', 'active': True,
                'definition': {'rule': {'kind': 'catalogue', 'on': False}}}
    script = (
        f"const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
        "const [p,q,v]=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify([m.retireWords(q,[v]).words,m.retireWords(p,[]).words,"
        "m.returnedWords(q,[v],[{id:'pol-b',active:true,definition:v.definition}]),"
        "m.restoreWords(p,{active:true,retiring:[]}).words,m.restoredWords({active:true,definition:p.definition},0),"
        "m.applies(v),m.applies({active:true,definition:q.definition})]));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([policy, on_policy, switched])],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    retire_back, retire_off, returned, restore_off, restored_off, applies_off, applies_on = json.loads(result.stdout)
    assert retire_back.startswith('This version stops applying. The version it replaced comes back as it was approved, '
                                  'inactive or switched off: it does not apply to rotas being planned: ')
    assert 'applies again' not in retire_back and 'applies again' not in returned
    assert retire_off.startswith('It is retired (it applies to no rota now: inactive or switched off).')
    assert 'stops applying' not in retire_off
    assert restore_off.startswith('It comes back switched off, as it was before it was retired: it does not apply')
    assert restored_off == ('Rule restored, switched off as it was before it was retired (it does not apply to rotas '
                            'being planned).')
    assert (applies_off, applies_on) == (False, True)


def test_restore_preview_shows_what_retiring_the_returned_versions_clears(h):
    # G23 review finding 3: G (approved inactive) replaced A (a restriction that gives person 1's duty an issue) and B.
    # G retired brings A and B back; restoring G retires them again, so A's issue clears while G adds none. The
    # preview compares the rota before and after and says so (never that the restore changes nothing).
    workspace = h.shift(h.workspace())['workspace']
    person = h.seed['people'][0]

    def made(name, rule, scope, active=True, merged=()):
        return approve(h, h.command('coordinator', 'policy.create', {
            'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'active': active,
            'definition': {'rule': rule, 'scope': scope, 'severity': 'mandatory', 'merged_ids': list(merged)}})['record'])
    a = made('Synthetic restriction', {'kind': 'restriction'}, {'person_id': person})
    b = made('Synthetic duty cap', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, {'person_ids': [person]})
    g = made('Synthetic inactive group', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, {}, False, [a['id'], b['id']])
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    preview = h.get('approver', f"/api/policies/{g['id']}/impact")
    assert preview['restoration']['active'] is False and sorted(preview['restoration']['retiring']) == sorted([a['id'], b['id']])
    [row] = preview['impact']
    assert row['workspace_id'] == workspace['id'] and row['findings'] == []
    assert [(f['code'], f['rule_id']) for f in row['cleared'] if f['rule_id'] == a['id']] == [('RESTRICTION', a['id'])]
    # The preview changed nothing; the restore then clears that issue, as previewed. Retiring A (a safety rule) again
    # waits for a second, independent approver.
    from .governance_support import identity
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    plan = restoration(h, now(h, g)).json()
    identity(h, 'second_approver', ['approver'])
    payload = {'reason': 'One rule again', 'retiring': shown(plan['retiring'])}
    waiting = h.command('approver', 'policy.restore', payload, g['id'], now(h, g)['revision'])
    assert waiting['approval']['complete'] is False and statuses(h, a, b, g) == ['active', 'active', 'retired']
    assert h.command('second_approver', 'policy.restore', payload, g['id'], now(h, g)['revision'])['approval']['complete']
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    after = h.lifecycle(h.detail(workspace)['workspace'], 'validate')['workspace']['validation']
    assert not [f for f in after['findings'] if f['rule_id'] == a['id']]
    # Who may read it is unchanged: staff may not.
    h.get('staff', f"/api/policies/{g['id']}/impact", status=403)


@pytest.mark.parametrize('adjustment', [{'mode': 'off'}, {'mode': 'set', 'amount': 5}])
def test_restore_preview_keeps_the_rotas_saved_adjustments_of_the_rule(h, adjustment):
    # G23 review finding 4: G (at most 0 duties a week for person 1) is switched off, or given another number, on this
    # rota; G is retired (A and B come back). Restoring G applies those saved adjustments again, so its preview adds
    # exactly the issues the restore then adds on that rota (none), and clears what it then clears.
    from packages.domain.finding_identity import finding_index
    workspace = h.shift(h.workspace())['workspace']
    person = h.seed['people'][0]

    def made(name, maximum, merged=()):
        return approve(h, h.command('coordinator', 'policy.create', {
            'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {'rule': {'kind': 'max_duties', 'maximum': maximum, 'window': 'week'},
                           'scope': {'person_ids': [person]}, 'merged_ids': list(merged)}})['record'])
    a, b = made('Synthetic cap A', 6), made('Synthetic cap B', 6)
    g = made('Synthetic strict group', 0, [a['id'], b['id']])
    w = h.detail(workspace)['workspace']
    h.command('coordinator', 'workspace.rule_adjust', {'policy_id': g['id'], 'reason': 'Synthetic local change', **adjustment},
              w['id'], w['revision'])
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    before = finding_index(h.lifecycle(h.detail(workspace)['workspace'], 'validate')['workspace']['validation'])
    [row] = h.get('approver', f"/api/policies/{g['id']}/impact")['impact'] or [{'findings': [], 'cleared': []}]
    plan = restoration(h, now(h, g)).json()
    h.command('approver', 'policy.restore', {'reason': 'One rule again', 'retiring': shown(plan['retiring'])},
              g['id'], now(h, g)['revision'])
    after = finding_index(h.lifecycle(h.detail(workspace)['workspace'], 'validate')['workspace']['validation'])
    from packages.domain.finding_identity import finding_key
    assert sorted(finding_key(f) for f in row['findings']) == sorted(after.keys() - before.keys())
    assert sorted(finding_key(f) for f in row['cleared']) == sorted(before.keys() - after.keys())
    assert not [f for f in row['findings'] if f['rule_id'] == g['id']]
