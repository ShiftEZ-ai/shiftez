"""Deterministic layout guards for legend fitting and toast stacking."""
import json
import subprocess

from .test_client_toast_save import FAKE_DOM


def run_node(script: str):
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_unchanged_legend_does_not_repeat_layout_and_width_or_keys_refit(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        FAKE_DOM
        + r'''let frames = [];
globalThis.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
globalThis.CSS = {escape: s => s};
globalThis.ResizeObserver = class {
  constructor(cb) { this.cb = cb; globalThis.legendResize = this; }
  observe() {}
  unobserve() {}
  disconnect() {}
};
'''
        + f"const d = await import({json.dumps(uri)});"
        + r'''
const key = d.legend('Key');
const host = d.el('div', {}, key.root);
document.body.append(host);
let reads = 0;
Object.defineProperty(key.root, 'clientWidth', {configurable: true, get: () => 200});
Object.defineProperty(key.root, 'scrollWidth', {get: () => { reads++; return 200; }});
key.mark(d.el('span'), 'one', 'swatch', 'One');
key.mark(d.el('span'), 'two', 'swatch', 'Two');
await Promise.resolve();
const afterPaint = reads;
d.buildingPage(host);
d.buildingPage(null);
const afterMount = reads;
d.buildingPage(host);
d.buildingPage(null);
const afterUnchanged = reads;
key.mark(d.el('span'), 'three', 'swatch', 'Three');
await Promise.resolve();
const afterKeyChange = reads;
Object.defineProperty(key.root, 'clientWidth', {configurable: true, get: () => 160});
legendResize.cb([{target: key.root, contentRect: {width: 160, height: 10}}]);
for (const frame of frames.splice(0)) frame();
const afterResize = reads;
console.log(JSON.stringify({afterPaint, afterMount, afterUnchanged, afterKeyChange, afterResize}));
''',
    )
    assert out['afterPaint'] > 0
    assert out['afterMount'] == out['afterPaint']
    assert out['afterUnchanged'] == out['afterMount']
    assert out['afterKeyChange'] > out['afterUnchanged']
    assert out['afterResize'] > out['afterKeyChange']


def test_rapid_notifications_stack_once_per_animation_frame(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        FAKE_DOM
        + r'''globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
'''
        + f"const d = await import({json.dumps(uri)});"
        + r'''
let frames = [];
globalThis.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
let trayReads = 0;
const originalRect = HTMLElement.prototype.getBoundingClientRect;
HTMLElement.prototype.getBoundingClientRect = function() {
  if (this.id === 'toast-tray') trayReads++;
  return originalRect.call(this);
};
const done = [d.notify('One', 'info'), d.notify('Two', 'info'), d.notify('Three', 'info')];
const before = trayReads;
for (const frame of frames.splice(0)) frame();
const after = trayReads;
console.log(JSON.stringify({frames: frames.length, readsBefore: before, readsAfter: after,
  text: document.querySelector('#toast-tray').textContent}));
for (const close of done) close(false);
''',
    )
    assert out['frames'] == 0
    assert out['readsBefore'] == 0
    assert out['readsAfter'] == 1
    assert out['text'].startswith('Three')
