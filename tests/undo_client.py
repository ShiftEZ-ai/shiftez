"""The compiled client's own command and Undo path, run in Node against the in-process API.

Node loads apps/web/src/api.ts as compiled; its `fetch` is answered here by the harness, so a command, the Undo the
client then offers and every reverse command it sends are the product's own, not a copy written for a test."""
import json
import re
import subprocess

from packages.domain.time import now

GLOBALS = """
globalThis.location = {hash: ''};
globalThis.history = {pushState() {}, replaceState() {}};
globalThis.document = {cookie: '', addEventListener() {}, createElement: () => ({
  classList: {contains: () => false, add() {}, remove() {}}, setAttribute() {}})};
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
// The test takes the Undo, as a page's own message does: the client never shows its fallback message, however slow the host.
window.addEventListener('undo-unclaimed', event => event.stopImmediatePropagation());
"""
BRIDGE = GLOBALS + """
import {createInterface} from 'node:readline';
const Clock = Date, ahead = Clock.parse(process.argv[2]) - Clock.now();  // the suite's pinned time, still flowing
globalThis.Date = class extends Clock {
  constructor(...parts) { super(...(parts.length ? parts : [Clock.now() + ahead])); }
  static now() { return Clock.now() + ahead; }
};
const lines = createInterface({input: process.stdin})[Symbol.asyncIterator]();
const say = value => process.stdout.write(JSON.stringify(value) + '\\n');
const answers = [];
globalThis.fetch = (path, options = {}) => new Promise(answer => {
  answers.push(answer);
  say({fetch: {path: String(path), method: options.method || 'GET', body: options.body ?? null,
               headers: Object.fromEntries(new Headers(options.headers))}});
});
const api = await import(process.argv[1]);
const jobs = {
  command: async ({kind, payload, target, revision, fingerprint}) =>
    api.command(kind, payload, target ?? undefined, revision ?? undefined, fingerprint ?? undefined),
  undo: async () => {
    const offered = api.takeUndo();
    return offered && {said: offered.said, done: (await offered.run()).map(step => step.kind)};
  },
};
say({ready: true});
for await (const line of lines) {
  const message = JSON.parse(line);
  if (message.answer) {
    const {status, body, headers} = message.answer;
    answers.shift()(new Response([204, 304].includes(status) ? null : body, {status, headers}));
  } else {
    jobs[message.job](message).then(result => say({result: result ?? null}),
      error => say({error: `${error?.code || error?.name}: ${error?.message}`}));
  }
}
"""


def undo_registry(client_modules):
    """The command kinds in the compiled client's Undo registry (api.ts UNDO, a module-private constant)."""
    source = (client_modules / 'api.js').read_text(encoding='utf-8')
    assert len(re.findall(r'^const UNDO = \{', source, re.M)) == 1
    base = client_modules.as_uri()
    source = re.sub(r"""(from\s*|import\s*\(?\s*)(['"])\./""", rf'\1\2{base}/', source)
    script = GLOBALS + source + '\nconsole.log(JSON.stringify(Object.keys(UNDO)));process.exit(0);'
    run = subprocess.run(['node', '--input-type=module'], input=script, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return set(json.loads(run.stdout.splitlines()[-1]))


class UndoClient:
    """One page of the client, signed in as `role`: what it saved is what its next Undo takes back."""

    def __init__(self, client_modules, h, role):
        self.http = h.client(role)
        self.sent = []
        self.node = subprocess.Popen(
            ['node', '--input-type=module', '-e', BRIDGE, (client_modules / 'api.js').as_uri(), now().isoformat()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8')
        assert self._read() == {'ready': True}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.node.kill()
        self.node.communicate()

    def _read(self):
        line = self.node.stdout.readline()
        assert line, 'The client process ended early'
        return json.loads(line)

    def _run(self, **job):
        self._write(job)
        while True:
            message = self._read()
            if 'fetch' not in message:
                assert 'error' not in message, message['error']
                return message['result']
            asked = message['fetch']
            if asked['path'] == '/api/commands':
                self.sent.append(json.loads(asked['body']))
            headers = {key: value for key, value in asked['headers'].items() if key != 'x-csrf-token'}
            reply = self.http.request(asked['method'], asked['path'], content=asked['body'], headers=headers)
            self._write({'answer': {'status': reply.status_code, 'body': reply.text,
                                    'headers': {'content-type': reply.headers.get('content-type', 'application/json')}}})

    def _write(self, value):
        self.node.stdin.write(json.dumps(value) + '\n')
        self.node.stdin.flush()

    def command(self, kind, payload, target=None, revision=None, fingerprint=None):
        return self._run(job='command', kind=kind, payload=payload, target=target, revision=revision, fingerprint=fingerprint)

    def undo(self):
        """Run the Undo the client offers for what it just saved; None when it offers none."""
        return self._run(job='undo')
