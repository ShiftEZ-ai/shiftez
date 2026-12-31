"""What an auto-schedule result's review offers changes the draft: the server refuses each of these changes to everybody
without planning.draft, whatever a page shows (issue 4548). The client draws none of them for these roles
(tests/test_client_autoschedule_result.py)."""
import pytest

from packages.contracts.schemas import PERMISSIONS

from .governance_support import identity
from .test_be5_governance import binding_fixture
from .test_be5_rota_adjustments import scoped_payload

READERS = ['approver', 'programme_lead', 'auditor']


@pytest.mark.parametrize('role', READERS)
def test_who_only_reads_a_draft_cannot_make_any_change_a_runs_review_offers(h, role):
    assert role in PERMISSIONS['planning.read'] and role not in PERMISSIONS['planning.draft']
    binding, policy, rota = binding_fixture(h)
    if role not in h.seed['identities']:
        identity(h, role, [role])
    person = h.seed['people'][0]
    relax = scoped_payload(policy, binding, person)
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation'}, revision=rota['revision'])['job']
    before = h.detail(rota)['workspace']
    refused = {
        'Relax or Allow for this rota': ('workspace.rule_adjust', relax, rota['id'], before['revision']),
        'Allow an exception': ('exception.create', {'policy_id': policy['id'], 'person_id': person, 'starts_on': '2026-10-05',
                                                    'ends_on': '2026-10-06', 'reason': 'Synthetic exception'}, None, None),
        'Run again': ('job.create', {'workspace_id': rota['id'], 'kind': 'generation'}, None, before['revision']),
        'Leave open and fill the rest': ('job.continue', {'reason': 'Synthetic continue'}, job['id'], None),
        'Apply': ('generation.apply', {'workspace_id': rota['id'], 'job_id': job['id'], 'reason': 'Synthetic apply'}, None, before['revision']),
        'Discard': ('job.dismiss', {'reason': 'Synthetic discard'}, job['id'], job['revision']),
    }
    for offered, (kind, payload, target, revision) in refused.items():
        reply = h.command(role, kind, payload, target, revision, status=403)
        assert reply['error']['code'] == 'FORBIDDEN', (offered, reply)
    # The two reads behind the relax form say what a change would do: refused as well.
    effect = h.client(role).post(f"/api/workspaces/{rota['id']}/adjustment-effect", json={'expected_revision': before['revision'], 'adjustment': relax})
    seed = h.client(role).post(f"/api/policies/{policy['id']}/relax", json={'person_id': person, 'binding_line_id': binding['id'], 'workspace_id': rota['id'],
                                                                                   'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})
    assert (effect.status_code, seed.status_code) == (403, 403), (effect.text, seed.text)
    after = h.detail(rota)['workspace']
    assert (after['revision'], after['content_revision'], after.get('rule_adjustments')) == (
        before['revision'], before['content_revision'], before.get('rule_adjustments'))
    assert [j['id'] for j in h.get('coordinator', '/api/jobs?workspace_id=' + rota['id'])['jobs'] if j['kind'] == 'generation'] == [job['id']]
