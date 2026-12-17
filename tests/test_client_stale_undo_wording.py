"""D-061: stale Undo refusals name the affected record kind from shared terms, keep the exact rota sentence
for schedule/rota records, and fall back neutrally when the command or record kind is unknown."""
import json
import subprocess

import pytest


ROTA_STALE = 'Already undone, or the rota changed since. Nothing was undone.'
GENERIC_STALE = 'Already undone, or this record changed since. Nothing was undone.'

NODE_PRELUDE = """
globalThis.location = {hash: '', pathname: '/', search: ''};
globalThis.history = {pushState() {}, replaceState() {}};
globalThis.document = {
  cookie: 'rota_csrf=synthetic',
  createElement: () => ({classList: {contains: () => false, add() {}, remove() {}}, setAttribute() {}}),
};
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
"""


def run_node(client_modules, body):
    script = (
        NODE_PRELUDE
        + f"const clientApi = await import({json.dumps((client_modules / 'api.js').as_uri())});\n"
        + body
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_rota_stale_undo_keeps_exact_rota_wording(client_modules):
    got = run_node(
        client_modules,
        """
const rotaTargets = [
  'workspace.undo',
  'workspace.redo',
  'workspace.restore',
  'shift.update',
  'shift.undo_batch',
  'draft.swap',
  'issues.resolve',
  'publication.change.undo',
  'series.expand',
  'generation.apply',
  {kind: 'bulk.apply', payload: {items: [{item_kind: 'shift.undo_batch', target_id: 'ws-1'}]}},
];
const err = new clientApi.ApiError('STALE_UNDO', 'This edit can no longer be undone', 409);
const words = rotaTargets.map(t => clientApi.staleUndoWords(t));
const refused = rotaTargets.map(t => clientApi.undoRefused(err, t).message);
const recoverable = clientApi.undoRefused(
  new clientApi.ApiError('STALE_REVISION', 'Checking', 409, {recoverable: true}),
  'workspace.undo',
);
const passthrough = clientApi.undoRefused(
  new clientApi.ApiError('SCHEMA_INVALID', 'Review the form values.', 422),
  'policy.retire',
);
console.log(JSON.stringify({
  constant: clientApi.STALE_UNDO,
  words,
  refused,
  recoverable: {message: recoverable.message, retry: Boolean(recoverable.retry)},
  passthrough: {code: passthrough.code, message: passthrough.message},
}));
""",
    )
    assert got['constant'] == ROTA_STALE
    assert got['words'] == [ROTA_STALE] * len(got['words'])
    assert got['refused'] == [ROTA_STALE] * len(got['refused'])
    assert got['recoverable'] == {
        'message': 'Not undone: the rota was being checked at the same moment. Nothing changed.',
        'retry': True,
    }
    assert got['passthrough'] == {'code': 'SCHEMA_INVALID', 'message': 'Review the form values.'}


def test_non_rota_stale_undo_names_affected_record_kind_using_shared_terms(client_modules):
    cases = [
        ({'kind': 'policy.decline'}, 'Already undone, or this rule changed since. Nothing was undone.'),
        ({'kind': 'policy.restore'}, 'Already undone, or this rule changed since. Nothing was undone.'),
        ({'kind': 'rule.catalogue.undo'}, 'Already undone, or these rules changed since. Nothing was undone.'),
        ({'kind': 'exception.undo'}, 'Already undone, or this rule exception changed since. Nothing was undone.'),
        ({'kind': 'request.undo', 'payload': {'reason': 'Undo'}}, 'Already undone, or this request changed since. Nothing was undone.'),
        ({'kind': 'request.undo', 'payload': {'batch_id': 'batch-1', 'reason': 'Undo'}}, 'Already undone, or these requests changed since. Nothing was undone.'),
        ({'kind': 'swap.undo'}, 'Already undone, or this swap changed since. Nothing was undone.'),
        ({'kind': 'wish.withdraw'}, 'Already undone, or this wish changed since. Nothing was undone.'),
        ({'kind': 'availability.retract'}, 'Already undone, or this absence or leave record changed since. Nothing was undone.'),
        ({'kind': 'availability_pattern.undo'}, 'Already undone, or this weekly availability changed since. Nothing was undone.'),
        ({'kind': 'person.contact.set'}, 'Already undone, or this person changed since. Nothing was undone.'),
        ({'kind': 'person.workload.undo'}, 'Already undone, or this person changed since. Nothing was undone.'),
        ({'kind': 'calendar.protection.undo'}, 'Already undone, or this protected time changed since. Nothing was undone.'),
        ({'kind': 'catalogue.update', 'payload': {'catalogue': 'people'}}, 'Already undone, or this person changed since. Nothing was undone.'),
        ({'kind': 'catalogue.update', 'payload': {'catalogue': 'department_content'}}, 'Already undone, or this announcement changed since. Nothing was undone.'),
        ({'kind': 'catalogue.update', 'payload': {'catalogue': 'locations'}}, 'Already undone, or this location changed since. Nothing was undone.'),
        ({'kind': 'catalogue.update', 'payload': {'catalogue': 'services'}}, 'Already undone, or this service changed since. Nothing was undone.'),
        ({'kind': 'catalogue.update', 'payload': {'catalogue': 'operating_calendars'}}, 'Already undone, or these opening hours changed since. Nothing was undone.'),
        ({'kind': 'catalogue.bulk_update', 'payload': {'catalogue': 'locations', 'items': [{'id': 'loc-1', 'revision': 1}]}}, 'Already undone, or this location changed since. Nothing was undone.'),
        ({'kind': 'catalogue.bulk_update', 'payload': {'catalogue': 'locations', 'items': [{'id': 'loc-1', 'revision': 1}, {'id': 'loc-2', 'revision': 1}]}}, 'Already undone, or these locations changed since. Nothing was undone.'),
        ({'kind': 'department.settings'}, 'Already undone, or these department settings changed since. Nothing was undone.'),
        ({'kind': 'department.display.restore'}, 'Already undone, or these department settings changed since. Nothing was undone.'),
        ({'kind': 'department.sessions'}, 'Already undone, or these department settings changed since. Nothing was undone.'),
        ({'kind': 'planning.settings.rollback'}, 'Already undone, or these planning settings changed since. Nothing was undone.'),
        ({'kind': 'planning_group.rollback'}, 'Already undone, or this scheduling group changed since. Nothing was undone.'),
        ({'kind': 'notification.policy.undo'}, 'Already undone, or these notification settings changed since. Nothing was undone.'),
        ({'kind': 'notification.unack'}, 'Already undone, or these notifications changed since. Nothing was undone.'),
        ({'kind': 'branding.undo'}, 'Already undone, or the name and logo changed since. Nothing was undone.'),
        ({'kind': 'role.restore'}, 'Already undone, or this role changed since. Nothing was undone.'),
        ({'kind': 'identity.enable'}, 'Already undone, or this sign-in identity changed since. Nothing was undone.'),
        ({'kind': 'self_approval.revoke'}, 'Already undone, or this self-approval permission changed since. Nothing was undone.'),
        ({'kind': 'grant.revoke'}, 'Already undone, or this skill changed since. Nothing was undone.'),
        ({'kind': 'eligibility.update_dates'}, 'Already undone, or this eligibility changed since. Nothing was undone.'),
        ({'kind': 'membership.restore'}, 'Already undone, or this rank changed since. Nothing was undone.'),
        ({'kind': 'bulk.apply', 'payload': {'item_kind': 'catalogue.update', 'items': [{'payload': {'catalogue': 'services'}}]}}, 'Already undone, or this service changed since. Nothing was undone.'),
        ({'kind': 'bulk.apply', 'payload': {'item_kind': 'catalogue.update', 'items': [{'payload': {'catalogue': 'services'}}, {'payload': {'catalogue': 'services'}}]}}, 'Already undone, or these services changed since. Nothing was undone.'),
        ({'kind': 'bulk.apply', 'payload': {'items': [{'item_kind': 'catalogue.update', 'payload': {'catalogue': 'locations'}}, {'item_kind': 'policy.retire'}]}}, 'Already undone, or these records changed since. Nothing was undone.'),
        ({'kind': 'bulk.apply', 'payload': {'items': [None]}}, 'Already undone, or this record changed since. Nothing was undone.'),
    ]
    got = run_node(
        client_modules,
        f"""
const cases = {json.dumps([target for target, _ in cases])};
const err = new clientApi.ApiError('STALE_REVISION', 'Another session changed this record', 409);
const out = cases.map(target => ({{
  direct: clientApi.staleUndoWords(target),
  refused: clientApi.undoRefused(err, target).message,
}}));
console.log(JSON.stringify(out));
""",
    )
    for (target, expected), actual in zip(cases, got, strict=True):
        assert actual['direct'] == expected, (target, actual['direct'])
        assert actual['refused'] == expected, (target, actual['refused'])
        assert 'the rota' not in actual['direct'].lower(), (target, actual['direct'])


def test_unknown_or_missing_command_uses_neutral_fallback_never_rota(client_modules):
    got = run_node(
        client_modules,
        """
const err = new clientApi.ApiError('STALE_REVISION', 'Another session changed this record', 409);
const samples = [
  clientApi.undoRefused(err).message,
  clientApi.staleUndoWords(),
  clientApi.staleUndoWords(undefined),
  clientApi.staleUndoWords(null),
  clientApi.staleUndoWords(''),
  clientApi.staleUndoWords({}),
  clientApi.staleUndoWords('unrecognised.action'),
  clientApi.staleUndoWords({kind: 'catalogue.update'}),
  clientApi.staleUndoWords({kind: 'catalogue.update', payload: {catalogue: 'unknown_catalogue'}}),
];
console.log(JSON.stringify(samples));
""",
    )
    assert got == [GENERIC_STALE] * len(got)
    assert all('the rota' not in msg.lower() for msg in got)


@pytest.mark.parametrize(
    'forward_kind,forward_payload,forward_reply,expected_message',
    [
        (
            'shift.update',
            {'assignments': ['person-1']},
            {'workspace': {'id': 'ws-1', 'revision': 4, 'content_revision': 2, 'undo_change_id': 'chg-1'}},
            ROTA_STALE,
        ),
        (
            'workspace.archive',
            {'reason': 'Archive'},
            {'workspace': {'id': 'ws-1', 'revision': 5}},
            ROTA_STALE,
        ),
        (
            'policy.create',
            {'definition': {'name': 'Synthetic rule'}},
            {'record': {'id': 'pol-1', 'revision': 2}},
            'Already undone, or this rule changed since. Nothing was undone.',
        ),
        (
            'request.decide',
            {'decision': 'approve'},
            {'record': {'id': 'req-1', 'revision': 3}},
            'Already undone, or this request changed since. Nothing was undone.',
        ),
        (
            'catalogue.create',
            {'catalogue': 'locations', 'value': {'name': 'Clinic A', 'active': True}},
            {'record': {'id': 'loc-1', 'revision': 1, 'active': True}},
            'Already undone, or this location changed since. Nothing was undone.',
        ),
        (
            'catalogue.update',
            {'catalogue': 'department_content', 'value': {'title': 'Notice'}},
            {'record': {'id': 'ann-1', 'revision': 2}, 'previous_value': {'title': 'Old notice'}},
            'Already undone, or this announcement changed since. Nothing was undone.',
        ),
        (
            'catalogue.update',
            {'catalogue': 'people', 'value': {'display_name': 'Staff member'}},
            {'record': {'id': 'per-1', 'revision': 2}, 'previous_value': {'display_name': 'Earlier label'}},
            'Already undone, or this person changed since. Nothing was undone.',
        ),
        (
            'department.settings',
            {'week_starts_on': 1},
            {'department': {'id': 'dept-1', 'revision': 2}, 'organisation': {'id': 'org-1', 'revision': 4}, 'previous': {'week_starts_on': 0}},
            'Already undone, or these department settings changed since. Nothing was undone.',
        ),
        (
            'identity.disable',
            {'reason': 'Pause access'},
            {'record': {'id': 'id-1', 'revision': 3}},
            'Already undone, or this sign-in identity changed since. Nothing was undone.',
        ),
    ],
)
def test_take_undo_end_to_end_formats_stale_refusal_for_the_record_kind(
    client_modules, forward_kind, forward_payload, forward_reply, expected_message
):
    got = run_node(
        client_modules,
        f"""
let call = 0;
globalThis.fetch = async () => {{
  call += 1;
  if (call === 1) {{
    return new Response(JSON.stringify({json.dumps(forward_reply)}), {{
      status: 200,
      headers: {{'Content-Type': 'application/json'}},
    }});
  }}
  return new Response(JSON.stringify({{
    error: {{code: 'STALE_REVISION', message: 'Another session changed this record; reload and reconcile'}},
  }}), {{
    status: 409,
    headers: {{'Content-Type': 'application/json'}},
  }});
}};
await clientApi.command({json.dumps(forward_kind)}, {json.dumps(forward_payload)}, 'target-1', 1);
const undo = clientApi.takeUndo();
const message = await undo.run().then(() => 'OK', err => err.message);
console.log(JSON.stringify({{message, calls: call}}));
""",
    )
    assert got == {'message': expected_message, 'calls': 2}


def test_draft_redo_undo_latest_and_multistep_rule_undo_keep_accurate_wording(client_modules):
    got = run_node(
        client_modules,
        """
let phase = 'redo';
let step = 0;
globalThis.fetch = async () => {
  step += 1;
  if (phase === 'policy' && step === 1) {
    return new Response(JSON.stringify({
      record: {id: 'pol-1', revision: 2},
      replaced: [{id: 'pol-old', revision: 4}],
    }), {status: 200, headers: {'Content-Type': 'application/json'}});
  }
  if (phase === 'policy' && step === 2) {
    return new Response(JSON.stringify({
      record: {id: 'pol-1', revision: 3},
    }), {status: 200, headers: {'Content-Type': 'application/json'}});
  }
  return new Response(JSON.stringify({
    error: {code: 'STALE_UNDO', message: 'This edit can no longer be undone'},
  }), {status: 409, headers: {'Content-Type': 'application/json'}});
};
const redoMsg = await clientApi.redoDraft({id: 'ws-1', revision: 3}).then(() => 'OK', e => e.message);
phase = 'latest';
const latestMsg = await clientApi.undoLatestDraft('ws-1', {
  id: 'chg-1', revision: 3, own: true, author: 'Coordinator', label: 'Edit', at: '2026-12-15T00:00:00Z',
}).then(() => 'OK', e => e.message);
phase = 'policy';
step = 0;
// A two-step rule Undo (retire the new version, then restore the one it replaced); a retirement's Undo is one step.
await clientApi.command('policy.activate', {reason: 'Approve'}, 'pol-1', 1);
const multiMsg = await clientApi.takeUndo().run().then(() => 'OK', e => e.message);
console.log(JSON.stringify({redoMsg, latestMsg, multiMsg}));
""",
    )
    assert got == {
        'redoMsg': ROTA_STALE,
        'latestMsg': ROTA_STALE,
        'multiMsg': '1 of 2 undone. Stopped: Already undone, or this rule changed since. Nothing was undone.',
    }
