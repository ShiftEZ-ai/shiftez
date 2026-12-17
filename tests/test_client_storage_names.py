"""Issue 1269: browser state under the previous and the neutral storage names (storage_names.ts), run in Node from the
compiled client. The previous prefix is the deployment's (served in a meta tag); these tests use a synthetic one. The
neutral copy is read only while the previous-name value it recorded still holds; a refused write or clear leaves the
state that one of the two bundles reads as current, never a stale copy. With no previous prefix, only the neutral name
is used."""
import json
import shutil
import subprocess

import pytest

PRIOR = 'prior_app'

# A storage that can refuse a write or a removal of one key (a full quota, a blocked store).
STORAGE = """const data=new Map(),refuse={set:new Set(),remove:new Set()};
const storage={getItem:k=>data.has(k)?data.get(k):null,
  setItem:(k,v)=>{if(refuse.set.has(k))throw new Error('refused');data.set(k,String(v));},
  removeItem:k=>{if(refuse.remove.has(k))throw new Error('refused');data.delete(k);}};
const attempt=f=>{try{f();return 'ok';}catch{return 'refused';}};
const copy=(value,legacyValue)=>JSON.stringify({value,legacy:legacyValue});
"""


@pytest.fixture(scope='module')
def run(client_modules):
    module = (client_modules / 'storage_names.js').as_uri()

    def go(body, prefix=PRIOR):
        page = ("globalThis.document={querySelector:q=>q==='meta[name=\"rota-legacy-client-prefix\"]'&&prefix?{content:prefix}:null};"
                f"const prefix={json.dumps(prefix)};")
        script = (f"{STORAGE}{page}const m=await import({json.dumps(module)});"
                  "const legacy=prefix&&prefix+'.state',neutral='rota.state';"
                  f"console.log(JSON.stringify((()=>{{{body}}})()));")
        out = subprocess.run([shutil.which('node'), '--input-type=module', '-e', script],
                             capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)
    return go


@pytest.mark.parametrize('legacy_value,neutral_value,expected', [
    (None, None, None),  # nothing kept
    ('old', None, 'old'),  # the previous bundle's value, read after the deploy
    ('same', ('same', 'same'), 'same'),  # as this bundle writes it
    ('previous wrote since', ('mine', 'mine'), 'previous wrote since'),  # a stale neutral copy is never read
    (None, ('mine', 'mine'), None),  # the previous bundle cleared it since
    (None, ('later', None), 'later'),  # a later bundle that writes the neutral name only
    ('kept', ('later', 'kept'), 'later'),  # ...and records the previous-name value it left unchanged
    ('old', 'not a copy', 'old'),  # an unreadable neutral copy: the previous name holds the value
], ids=['none', 'previous', 'this', 'stale', 'cleared', 'later', 'later-kept', 'unreadable'])
def test_the_current_value_is_read_under_either_name(run, legacy_value, neutral_value, expected):
    seed = json.dumps([legacy_value, neutral_value])
    assert run(f"const [old,fresh]={seed};if(old!==null)data.set(legacy,old);"
               "if(fresh!==null)data.set(neutral,Array.isArray(fresh)?copy(...fresh):fresh);"
               "return m.stored(storage,'state');") == expected


def test_a_write_goes_under_both_names_and_reads_back(run):
    assert run("m.store(storage,'state','v');return [data.get(legacy),JSON.parse(data.get(neutral)),m.stored(storage,'state')];") \
        == ['v', {'value': 'v', 'legacy': 'v'}, 'v']


@pytest.mark.parametrize('refused,expected', [
    ('neutral', ['refused', 'new', 'new']),  # the previous name took it: the mismatch makes the new value current
    ('legacy', ['refused', 'old', 'old']),  # refused first: nothing changed, the old value still current
])
def test_a_refused_write_leaves_one_current_value(run, refused, expected):
    assert run(f"m.store(storage,'state','old');refuse.set.add({refused});"
               "return [attempt(()=>m.store(storage,'state','new')),data.get(legacy),m.stored(storage,'state')];") == expected


@pytest.mark.parametrize('refused,expected', [
    # The neutral copy is still removed; only the value the store refused to remove can remain.
    ('legacy', {'result': 'refused', 'left': [True, False], 'read': 'old'}),
    # The previous name is still removed, so the remaining neutral copy no longer matches and nothing is read.
    ('neutral', {'result': 'refused', 'left': [False, True], 'read': None}),
])
def test_clearing_tries_both_names_when_one_refuses(run, refused, expected):
    assert run(f"m.store(storage,'state','old');refuse.remove.add({refused});"
               "const result=attempt(()=>m.store(storage,'state',null));"
               "return {result,left:[data.has(legacy),data.has(neutral)],read:m.stored(storage,'state')};") == expected


def test_the_deployments_previous_prefix_names_the_sign_out_marker_and_channel(run):
    names = "return [m.LEGACY_PREFIX,m.SIGNED_OUT_KEYS,m.SESSION_CHANNELS];"
    assert run(names) == [PRIOR, ['rota.signed-out-at', f'{PRIOR}.signed-out-at'], ['rota-session', f'{PRIOR}-session']]
    assert run(names, prefix=None) == [None, ['rota.signed-out-at'], ['rota-session']]


@pytest.mark.parametrize('neutral_value,expected', [
    (None, None),
    (('v', None), 'v'),  # as this bundle writes it with no previous prefix
    (('v', 'v'), 'v'),  # written during the transition, read after it ended
    ('not a copy', None),
], ids=['none', 'neutral', 'after-transition', 'unreadable'])
def test_with_no_previous_prefix_only_the_neutral_name_is_read(run, neutral_value, expected):
    seed = json.dumps(neutral_value)
    assert run(f"const fresh={seed};data.set('{PRIOR}.state','another bundle');"
               "if(fresh!==null)data.set(neutral,Array.isArray(fresh)?copy(...fresh):fresh);"
               "return m.stored(storage,'state');", prefix=None) == expected


def test_with_no_previous_prefix_writes_and_clears_touch_only_the_neutral_name(run):
    assert run(f"data.set('{PRIOR}.state','another bundle');m.store(storage,'state','v');"
               "const written=Object.fromEntries(data);m.store(storage,'state',null);"
               "return [written,Object.fromEntries(data)];", prefix=None) == [
        {f'{PRIOR}.state': 'another bundle', 'rota.state': json.dumps({'value': 'v', 'legacy': None}, separators=(',', ':'))},
        {f'{PRIOR}.state': 'another bundle'}]
