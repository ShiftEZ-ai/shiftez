"""Every client module loads in Node, where there is no window. The client tests of one module load all it imports: one
listener added while a module loads stops tests that never name it, and a pull request's own run does not pick those."""
import json
import subprocess

# What each of these needs while it loads. Names without their ending: this file then names no module, and is picked for
# every change to the client (scripts/ci_select_tests.py client_tests). A new one belongs here only if it is the page.
NEEDS_A_PAGE = {
    'app': 'starts the app',
    'startup': 'draws the start-up screen',
    'start': 'starts the page',
    'sign_in': 'draws in the page',
    'drafts': 'listens to the window',
    'sheet': 'listens to the window',
    'wb_rules': 'asks how wide the screen is',
    'config_pages': 'loads sheet',
    'planner_pages': 'loads drafts',
}
LOAD = """
const failed = {};
for (const [name, url] of Object.entries(MODULES)) try { await import(url); } catch (e) { failed[name] = String(e.stack).slice(0, 400); }
console.log(JSON.stringify(failed)); process.exit(0);"""


def test_every_client_module_loads_without_a_page(client_modules):
    modules = {path.stem: path.as_uri() for path in sorted(client_modules.glob('*.js'))}
    assert NEEDS_A_PAGE.keys() < modules.keys()
    out = subprocess.run(['node', '--input-type=module', '-e', f'const MODULES={json.dumps(modules)};{LOAD}'],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    failed = {name: why for name, why in json.loads(out.stdout).items() if name not in NEEDS_A_PAGE}
    assert not failed, 'These need a page while they load. Ask for it inside a function, or behind `typeof window`: ' + json.dumps(failed, indent=2)
