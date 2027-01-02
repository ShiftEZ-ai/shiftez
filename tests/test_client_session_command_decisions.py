"""Every rota command in the contract says what a person sees when a record it needs is unavailable."""
import json

import pytest

from apps.api.commands import COMMAND_PERMISSIONS
from apps.api.services.planner_tools import PREVIEW_KINDS
from apps.api.services.planning_preparation import KINDS as PREPARED_KINDS
from packages.contracts import schemas as s
from tests.test_client_read_recovery import run

NAMED = s.AUDIT_ACTION_CATALOGUE.keys() | set(s.BULK_ITEM_KINDS)
# The contract's rota commands, those only a draft's coordinator may send, the previewed or prepared draft changes, and
# the batches that can carry any of them.
DECIDED = ({kind for kind, row in s.AUDIT_ACTION_CATALOGUE.items() if row['group'] == 'rotas'}
           | {kind for kind, permission in COMMAND_PERMISSIONS.items() if permission == 'planning.draft'}
           | PREVIEW_KINDS | PREPARED_KINDS | {'bulk.apply', 'bulk.stage'})


def test_the_contract_names_every_command_the_server_permits():
    assert COMMAND_PERMISSIONS.keys() <= NAMED


def test_every_rota_command_has_a_refusal_decision(client_modules):
    # A new command fails here until apps/web/src/api.ts SESSION_GUIDANCE says whether it changes draft sessions.
    run(client_modules, f"const wanted={json.dumps(sorted(DECIDED))};" + r"""
const decided=Object.keys(api.SESSION_GUIDANCE);
assert.deepEqual(wanted.filter(kind=>!decided.includes(kind)),[],'commands with no refusal decision');
assert.deepEqual(decided.filter(kind=>!wanted.includes(kind)),[],'decisions for commands that no longer exist');
""")


REFUSAL = r"""
const refusal=()=>new api.ApiError('NOT_FOUND','Private record 73',404,{recoverable:true});
const guided=(kind,payload)=>{
  const shown=api.sessionRefusal(refusal(),kind,payload);
  if(!(shown instanceof api.UnavailableChange)){assert.equal(shown.message,'Private record 73');return false;}
  assert.doesNotMatch(shown.message,/Private|73/);assert.equal(shown.details,undefined);
  return true;
};
"""


def test_draft_session_commands_are_guided_and_other_commands_keep_their_words(client_modules):
    sessions = sorted(PREVIEW_KINDS | {
        'shift.undo_batch', 'issues.resolve', 'generation.apply', 'import.apply',
        'workspace.merge.preview', 'workspace.merge.apply', 'workspace.reconcile_closures'})
    others = sorted(NAMED - DECIDED)
    run(client_modules, f"const sessions={json.dumps(sessions)},others={json.dumps(others)};" + REFUSAL + r"""
assert.deepEqual(sessions.filter(kind=>!guided(kind)),[]);
assert.deepEqual(others.filter(kind=>guided(kind)),[]);
assert.ok(!guided('issues.resolve',{action:'accept'}));
for(const action of ['replace','unassign','remove'])assert.ok(guided('issues.resolve',{action}),action);
for(const kind of ['workspace.submit','workspace.archive','publication.change','job.create','series.occurrence.cancel',
  'score_extraction.completed','score_extraction.denied','score_extraction.failed',
  'workspace.input.preview','workspace.input.use_default','workspace.input.keep','workspace.input.use_all_defaults'])
  assert.ok(!guided(kind),kind);
for(const kind of ['bulk.apply','bulk.stage']){
  const wrap=payload=>kind==='bulk.stage'?{payload}:payload;
  assert.ok(guided(kind,wrap({items:[{item_kind:'shift.action'}]})));
  assert.ok(!guided(kind,wrap({items:[{item_kind:'grant.create'}]})));
}
""")


@pytest.mark.parametrize('kind', ['shift.new_action', 'draft.new_action', 'score_extraction.new_action', 'unlisted.command'])
def test_a_command_nobody_decided_on_gets_guidance_only(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + REFUSAL + r"""
assert.ok(guided(kind));
assert.ok(guided('bulk.apply',{items:[{item_kind:kind}]}));
assert.ok(guided('bulk.apply',{selection:{collection:'sessions'},changes:[{action:'new_action'}]}));
""")
