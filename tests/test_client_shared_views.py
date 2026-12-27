"""Saved views that somebody else shares, changes or removes: asked for again when their menu opens (#4515)."""
import json

import pytest

from .test_client_app_fragments import DOM_GLOBALS, node


def views(client_modules, body):
    """`server`: the views the server has; `reads`: how often they were asked for; `sent`: the commands sent."""
    return node(DOM_GLOBALS + f"""
globalThis.location={{hash:'',origin:'http://test',pathname:'/'}};document.cookie='';
const tv=await import({json.dumps((client_modules / 'table_view.js').as_uri())});
""" + r"""
let now=1_000_000;Date.now=()=>now;
const view=(id,revision,mode,name=id)=>({id,revision,name,scope:'department',can_edit:true,definition:{planner:{mode}}});
let server=[view('a',1,'week'),view('b',1,'month')],reads=0,sent=0,down=false;
globalThis.fetch=async(url,o)=>{if(o?.method==='POST')sent++;else reads++;
  return down?new Response(JSON.stringify({error:{code:'DATABASE_UNAVAILABLE',message:'Synthetic failure'}}),{status:503,headers:{'Content-Type':'application/json'}})
    :new Response(JSON.stringify({views:server,defaults:{}}),{headers:{'Content-Type':'application/json'}});};
const known=await tv.fetchViews('planner');
""" + body)


def test_the_menu_asks_once_when_it_opens_and_a_failed_read_keeps_the_known_views(client_modules):
    got = views(client_modules, r"""
const ids=async()=>(await tv.viewsNow('planner')).map(x=>x.id).join();
const out=[[await ids(),reads]];                                   // only just read: not asked again
now+=6000;server=[view('b',1,'month'),view('c',1,'week')];
out.push([await ids(),reads],[await ids(),reads]);                   // shared and removed meanwhile
out.push([(await tv.fetchViews('planner')).length,reads]);          // a redraw joins it
now+=6000;down=true;out.push([await tv.viewsNow('planner').then(()=>'read',()=>'failed')]);
out.push([(await tv.fetchViews('planner')).map(x=>x.id).join()]);
console.log(JSON.stringify(out));""")
    assert got == [['a,b', 1], ['b,c', 2], ['b,c', 2], [2, 2], ['failed'], ['b,c']]


@pytest.mark.parametrize('next_view,kept', [
    ("view('a',2,'person')", [1, 2]),       # what it shows changed: still at the revision shown
    ("view('a',2,'week','Renamed')", [2, None]),  # only its name: nothing on screen could be lost
    ("view('a',1,'week')", [1, None]),
])
def test_a_view_on_screen_keeps_the_revision_it_was_shown_with_until_it_is_chosen_again(client_modules, next_view, kept):
    got = views(client_modules, r"""
const next=[""" + next_view + r""",view('b',7,'year')],shown=tv.keepShown(next,known,'a'),again=tv.keepShown(next,shown,'a'),taken=tv.takeView(shown,'a');
const of=x=>[x.revision,x.latest??null];
console.log(JSON.stringify([of(shown[0]),of(again[0]),shown[0].name===next[0].name,of(shown[1]),of(taken[0])]));""")
    newest = kept[1] or kept[0]
    assert got == [kept, kept, True, [7, None], [newest, None]]


@pytest.mark.parametrize('act', ['update', 'remove', 'rename'])
def test_a_shared_view_changed_meanwhile_is_not_saved_over(client_modules, act):
    got = views(client_modules, r"""
const act=""" + json.dumps(act) + r""";
const saved=tv.keepShown([view('a',2,'person')],known,'a');let done=0;
document.body.appendChild=()=>{throw new Error('a message');};
const end=await tv.viewActions({key:'planner',noun:'sessions',saved,activeId:'a',current:()=>({}),dirty:()=>true,done:()=>{done++;}})[act]('Other name').catch(e=>e.message);
console.log(JSON.stringify([end,sent,done]));""")
    assert got == ['a message', 0, 0]  # its words: test_browser_access_and_views_follow.py


def test_groups_hidden_in_a_view_belong_to_its_grouping(client_modules):
    got = views(client_modules, r"""
const by=(group_by,look)=>({planner:{mode:'week',group_by},...look}),look={look:{schedule:{layout:'grid',hiddenGroups:['a']}}},saved={...view('v',1),definition:by('service',look)};
console.log(JSON.stringify([tv.keptLook(saved,by('service')),tv.keptLook(saved,by('person')),saved.definition.look.schedule.hiddenGroups,tv.keptLook(view('w',1,'week'),by('person'))]));""")
    kept = {'look': {'schedule': {'layout': 'grid', 'hiddenGroups': ['a']}}}
    assert got == [kept, {'look': {'schedule': {'layout': 'grid'}}}, ['a'], {}]
