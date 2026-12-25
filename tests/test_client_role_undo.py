"""Exercise the client Undo registry through the compiled command path."""
import json
import subprocess


def test_undo_role_revoke_restores_the_binding_at_its_revoked_revision(client_modules):
    script = """
globalThis.location = {hash: ''};
globalThis.history = {pushState() {}, replaceState() {}};
globalThis.document = {
  cookie: '',
  createElement: () => ({classList: {contains: () => false, add() {}, remove() {}}, setAttribute() {}})
};
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
const requests = [];
globalThis.fetch = async (_path, options) => {
  requests.push(JSON.parse(options.body));
  return Response.json({record: {id: 'binding-1', revision: 3, revoked: true}});
};
const api = await import(process.argv[1]);
await api.command('role.revoke', {reason: 'End access'}, 'binding-1', 2);
await api.takeUndo().run();
console.log(JSON.stringify(requests[1]));
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script, (client_modules / 'api.js').as_uri()],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {
        'kind': 'role.restore', 'payload': {'reason': 'Undo'},
        'target_id': 'binding-1', 'expected_revision': 3,
    }


def test_the_undo_of_an_agreed_swap_says_that_the_offers_it_ended_stay_ended(client_modules):
    script = """
globalThis.location = {hash: ''};
globalThis.history = {pushState() {}, replaceState() {}};
globalThis.document = {
  cookie: '',
  createElement: () => ({classList: {contains: () => false, add() {}, remove() {}}, setAttribute() {}})
};
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
let reply;
globalThis.fetch = async () => Response.json(reply);
const api = await import(process.argv[1]);
const words = async extra => {
  reply = {swap: {id: 'swap-1', revision: 3, workspace_id: null}, ...extra};
  await api.command('swap.confirm', {reason: ''}, 'swap-1', 2);
  return api.takeUndo().done || null;
};
console.log(JSON.stringify([await words({ended_offers: 1}), await words({})]));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script, (client_modules / 'api.js').as_uri()],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == ['Undone. Other offers for this duty stay ended; you can offer it again now.', None]
