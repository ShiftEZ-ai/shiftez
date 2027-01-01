"""What a drawing of the new Schedule or Rules listens to ends with the drawing (#4993; the real compiled dom.ts,
wb_tabs.ts and wb_settings.ts in Node): however it is left, only the drawing on the page still hears its view."""
import json

import pytest

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS

SETUP = r"""
// The stand-in document, with a real tree: who is on the page decides who is let go.
const adopt=(p,n)=>{n.parentNode?.childNodes.splice(n.parentNode.childNodes.indexOf(n),1);n.parentNode=p;return n;};
const kids=nodes=>nodes.flat().filter(n=>n!=null&&n!==false).map(n=>n instanceof N?n:new N('#text',String(n)));
Object.assign(N.prototype,{append(...nodes){for(const n of kids(nodes))this.childNodes.push(adopt(this,n));},
  prepend(...nodes){this.childNodes.unshift(...kids(nodes).map(n=>adopt(this,n)));},
  replaceChildren(...nodes){for(const n of this.childNodes)n.parentNode=null;this.childNodes=[];this.append(...nodes);},
  contains(n){for(;n;n=n.parentNode)if(n===this)return true;return false;},querySelector(){return null;},
  getBoundingClientRect(){return {left:0,right:0,top:0,bottom:0,width:0,height:0};},focus(){},removeAttribute(k){delete this.attributes[k];}});
Object.defineProperties(N.prototype,{isConnected:{get(){return document.documentElement.contains(this);}},
  classList:{get(){return {add(){},remove(){},toggle(){},contains:()=>false};}}});
document.documentElement.append(document.body);globalThis.dispatchEvent=()=>true;
const [api,dom,tabs,settings,views]=await Promise.all(FILES.map(f=>import(f)));
const {el,buildingPage}=dom,heard=new Set();let synced=0;
const view=KIND==='rules'?views.rulesDefaults():views.scheduleDefaults(),meta={id:'own',name:'Own view',icon:'list',scope:'personal',builtin:true,canEdit:true};
const store={page:KIND,view,meta,tabs:[meta],hiddenTabs:[],tabStyle:'both',dirty:false,error:null,isDirty:()=>false,isDefault:()=>false,
  on(f){heard.add(f);return ()=>void heard.delete(f);},leaving(f){heard.add(f);return ()=>void heard.delete(f);}};
const host={planner:true,fields:()=>[],counts:()=>({shown:1,of:1,noun:['session','sessions']}),search:{label:'Search',off:()=>{synced++;return '';}}};
const parts=()=>[tabs.viewTabs(store,{planner:true}),tabs.viewTools(store,host),settings.settingsPanel(store,host)];
const later=()=>new Promise(done=>setImmediate(done)),build=()=>{const page=el('div',{});buildingPage(page);page.append(...parts());return page;};
const show=page=>{document.body.replaceChildren(page);buildingPage(null);};
/** Listeners of the view, and the toolbars that hear its settings open or close (0 and '' both draw no page of them). */
const hears=async()=>{await later();synced=0;settings.openSettings(store,settings.settingsPage(store)===''?0:'');return [heard.size,synced];};
"""


def left(client_modules, kind, body):
    files = [(client_modules / name).as_uri() for name in ('api.js', 'dom.js', 'wb_tabs.js', 'wb_settings.js', 'wb_view.js')]
    return node(DOM_GLOBALS + f'const FILES={json.dumps(files)},KIND={json.dumps(kind)};' + SETUP + body)


ONE, NONE = [4, 1], [0, 0]  # the tabs, the tools (also before another view opens) and the settings of one drawing


@pytest.mark.parametrize('kind', ['schedule', 'rules'])
def test_only_the_drawing_on_the_page_hears_its_view(client_modules, kind):
    got = left(client_modules, kind, r"""
const out={};
for(let i=0;i<20;i++)show(build());
out.refreshed=await hears();
// Given up before they were shown, each for the next; the one on the page goes on meanwhile.
for(let i=0;i<20;i++)build();
buildingPage(null);out.givenUp=await hears();
// A read that failed: the page left its place and is put back.
const before=document.body.childNodes[0];document.body.replaceChildren(el('div',{}));buildingPage(el('div',{}));buildingPage(null);
document.body.replaceChildren(before);out.putBack=await hears();
// Drawn into the page on screen, which nothing announces.
for(let i=0;i<20;i++){before.replaceChildren(...parts());await later();}
out.inPlace=await hears();
// The next page is being built, its parts made and not yet placed, while the one on the page draws its own again.
const next=el('div',{});buildingPage(next);const ahead=parts();before.replaceChildren(...parts());out.bothHear=await hears();
next.append(...ahead);show(next);out.shownAfter=await hears();
// Overtaken: a draw that goes on after the next one began has parts nobody will see.
buildingPage(el('div',{}));const newer=el('div',{});buildingPage(newer);const late=el('div',{});late.append(...parts());newer.append(...parts());
show(newer);out.overtaken=await hears();
const other=el('div',{});buildingPage(other);out.leaving=await hears();show(other);out.otherPage=await hears();
show(build());out.back=await hears();
api.clearSessionState();out.signedOut=await hears();
console.log(JSON.stringify(out));
""")
    assert got == {'refreshed': ONE, 'givenUp': ONE, 'putBack': ONE, 'inPlace': ONE, 'bothHear': [8, 2],
                   'shownAfter': ONE, 'overtaken': ONE, 'leaving': ONE, 'otherPage': NONE,
                   'back': ONE, 'signedOut': NONE}
