"""What waits to be drawn in a Home card never comes over something newer (home.ts put): a refusal above all."""
import pytest

from .test_client_app_fragments import cut, node


@pytest.mark.parametrize('waits_for', ['a held button', 'an open menu'])
@pytest.mark.parametrize('then,shown', [
    ("", ['good']),
    ("put(host,['refused'],true);", ['refused']),
    ("put(host,['newer']);", ['newer']),
    ("put(host,['newer']);put(host,['refused'],true);", ['refused']),
    ("put(host,['refused'],true);put(host,['newer']);", ['newer']),
])
def test_only_the_newest_is_drawn_once_nothing_holds_the_card(client_modules, waits_for, then, shown):
    source = (client_modules / 'home.js').read_text(encoding='utf-8')
    code = '\n'.join(cut(source, pattern) for pattern in (
        r'\n(const turns = [^\n]*;\nconst turn = .*?\};)\n', r'\n(const put = .*?\n\};)\n', r'\n(const menuClosed = async .*?;\s*\};)\n'))
    got = node(r"""
let held=""" + ('true' if waits_for == 'a held button' else 'false') + ',menu=' + ('true' if waits_for == 'an open menu' else 'false') + r""",waiting=[];
const unpressed=()=>new Promise(done=>held?waiting.push(done):done());
const drawn=[],redraw=(host,content)=>{drawn.push(content[0]);},swapWhen=()=>{throw new Error('no placeholder here');};
const host={isConnected:true,querySelector:s=>s==='.is-open'&&menu?{}:null};
""" + code + r"""
put(host,['good']);""" + then + r"""
await new Promise(done=>setTimeout(done,20));const before=[...drawn];
held=menu=false;waiting.splice(0).forEach(done=>done());await new Promise(done=>setTimeout(done,400));
console.log(JSON.stringify([before,drawn.slice(-1),drawn.length]));""")
    assert got[1] == shown
    assert got[0] == (['refused'] if 'refused' in then else [])  # a refusal waits for neither
    assert got[2] == 1 + ('refused' in then and shown != ['refused'])
