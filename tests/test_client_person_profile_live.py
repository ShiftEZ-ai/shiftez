"""The open staff profile refreshes its own records in place after live catalogue changes."""
import json

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS


def test_your_records_stays_until_the_new_profile_read_arrives_and_batches_changes(client_modules):
    script = DOM_GLOBALS + f"""
Object.defineProperty(N.prototype,'classList',{{value:{{add(){{}},remove(){{}},toggle(){{}},contains(){{return false;}}}}}});
N.prototype.isConnected=true;N.prototype.contains=function(n){{return n===this||this.childNodes.includes(n);}};N.prototype.closest=()=>null;N.prototype.focus=()=>{{}};
const at=p=>import({json.dumps(client_modules.as_uri())}+'/'+p),heard={{}};globalThis.addEventListener=(k,f)=>{{(heard[k]||=[]).push(f);}};globalThis.dispatchEvent=e=>{{for(const f of heard[e.type]||[])f(e);return true;}};
const ticks=[];globalThis.setInterval=f=>{{ticks.push(f);return 1;}};globalThis.clearInterval=()=>{{}};globalThis.document.querySelector=()=>null;
const dom=await at('dom.js'),api=await at('api.js'),profile=await at('person_profile.js');
let answer='First',slow=0,reads=0;
globalThis.fetch=async path=>{{if(String(path).includes('/api/me/profile')){{reads++;if(slow)await new Promise(r=>setTimeout(r,slow));return new Response(JSON.stringify({{person_id:'p1',catalogues:{{answer}}}}),{{status:200}});}}return new Response('{{}}',{{status:200}});}};
const ctx={{catalogues:{{}},me:{{person_id:'p1',identity_id:'i1',department:{{id:'d1'}},organisation:{{timezone:'UTC'}},roles:['staff']}},permits:()=>true}};
const parts={{contact:()=>dom.el('span',{{}},'Contact'),records:source=>[dom.el('p',{{}},source.answer)],feed:()=>dom.el('div')}};
const panels=profile.personProfilePanels(ctx,{{id:'p1',display_name:'Synthetic'}},parts),box=panels[0][2]();document.body.append(box);
const wait=ms=>new Promise(r=>setTimeout(r,ms));await wait(40);const first=box.textContent;
answer='Second';slow=140;api.forgetReads(new Set(['catalogue']));api.forgetReads(new Set(['people']));await wait(360);const during=box.textContent;await wait(180);const last=box.textContent;
console.log(JSON.stringify({{first,during,last,reads}}));process.exit(0);
"""
    got = node(script)
    assert got == {"first": "ContactFirst", "during": "ContactFirst", "last": "ContactSecond", "reads": 2}
