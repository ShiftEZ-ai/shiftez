"""An open person card follows its own answer (person_card.ts), in Node: a burst of changes is one read, the old card
stands until the new one is there, a new day asks again, and a new session leaves nothing of it. Synthetic names."""
import json

import pytest

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS
from .test_client_person_summary import CARD, LISTS


def live(client_modules, steps):
    """`steps`: a body that uses say(name), change(...scopes), wait(ms); returns what was said and how often it read."""
    return node(DOM_GLOBALS + f"""
Object.defineProperty(N.prototype,'classList',{{value:{{add(){{}},remove(){{}},toggle(){{}},contains(){{return false;}}}}}});
N.prototype.isConnected=true;N.prototype.after=()=>{{}};N.prototype.contains=()=>false;N.prototype.prepend=function(...n){{this.childNodes.unshift(...n);}};
N.prototype.querySelector=function(q){{return q.includes('pc-failed')?this.childNodes.find(n=>n.className==='pc-failed')||null:null;}};
Object.defineProperty(N.prototype,'outerHTML',{{get(){{return this.textContent;}}}});
const heard={{}};globalThis.addEventListener=(k,f)=>{{(heard[k]||=[]).push(f);}};globalThis.dispatchEvent=e=>{{for(const f of heard[e.type]||[])f(e);return true;}};
globalThis.document.querySelector=()=>null;const ticks=[];globalThis.setInterval=f=>{{ticks.push(f);return 1;}};globalThis.clearInterval=()=>{{}};
globalThis.CustomEvent=class{{constructor(type,o){{this.type=type;this.detail=o?.detail;}}}};
let now=Date.parse('2026-12-24T09:00:00Z');const Real=Date;globalThis.Date=class extends Real{{constructor(...a){{super(...(a.length?a:[now]));}}static now(){{return now;}}}};
const at=p=>import({json.dumps(client_modules.as_uri())}+'/'+p),api=await at('api.js'),pc=await at('person_card.js');
const base={json.dumps(CARD)};let tags=['First'],status=200,reads=0,slow=0;
globalThis.fetch=async path=>{{if(String(path).includes('/card?')){{reads++;const body=JSON.stringify({{...base,person:{{...base.person,tags}}}}),code=status;if(slow)await new Promise(r=>setTimeout(r,slow));
  return new Response(code===200?body:JSON.stringify({{error:{{code:'X',message:'It did not work this time.'}}}}),{{status:code}});}}return new Response('{{}}',{{status:200}});}};
const ctx={{catalogues:{json.dumps(LISTS)},navigate(){{}},me:{{person_id:'me',roles:['staff'],organisation:{{timezone:'UTC'}}}}}};
const box=pc.personCard(ctx,{{id:'p1',revision:1,display_name:'Dr Synthetic Person'}}),out=[],wait=ms=>new Promise(r=>setTimeout(r,ms));
const say=()=>out.push([['First','Second','Third'].filter(t=>box.textContent.includes(t)).join('+')||(box.textContent.trim()?'other':'empty'),reads]);
const change=(...s)=>api.forgetReads(new Set(s));
await wait(60);{steps}
console.log(JSON.stringify(out));process.exit(0);""")


def test_a_burst_of_changes_is_one_read_and_the_old_card_stands_until_then(client_modules):
    got = live(client_modules, """say();tags=['Second'];slow=120;for(let i=0;i<12;i++)change('people','catalogue');say();
      await wait(360);say();await wait(200);say();""")
    assert got == [['First', 1], ['First', 1], ['First', 2], ['Second', 2]]


def test_news_that_cannot_change_a_card_asks_nothing(client_modules):
    assert live(client_modules, "tags=['Second'];change('inbox');change('feedback');await wait(500);say();") == [['First', 1]]


def test_a_change_during_a_read_is_read_after_it(client_modules):
    got = live(client_modules, """slow=150;tags=['Second'];change('people');await wait(360);tags=['Third'];change('people');await wait(1100);say();""")
    assert got == [['Third', 3]]


def test_a_save_here_and_a_new_department_day_ask_again(client_modules):
    got = live(client_modules, """tags=['Second'];dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'person.contact.set',payload:{}}}));await wait(500);say();
      tags=['Third'];for(const tick of ticks)tick();await wait(500);say();
      now=Date.parse('2026-12-25T00:00:30Z');for(const tick of ticks)tick();await wait(500);say();""")
    assert got == [['Second', 2], ['Second', 2], ['Third', 3]]  # the clock alone asks nothing until the day turns


@pytest.mark.parametrize('status,left', [(503, 'First'), (403, 'other')])
def test_a_failed_read_keeps_the_card_but_lost_access_leaves_nothing_of_it(client_modules, status, left):
    got = live(client_modules, f"status={status};change('people');await wait(700);say();status=200;tags=['Second'];change('people');await wait(700);say();")
    assert got[0][0] == left and got[1][0] == 'Second'


HOVER = "const sum=await at('person_summary.js');"


def test_pointing_at_the_name_while_the_card_reads_never_keeps_an_answer_from_before_a_change(client_modules):
    """Change A: the open card reads. Change B while that read is on its way, then somebody points at the same name: the
    hover does not take the older answer for the new one, and neither does the card."""
    got = live(client_modules, HOVER + """slow=250;tags=['Second'];change('people');await wait(330);say();
      tags=['Third'];change('people');const hover=sum.cardRead('p1',true);await wait(1500);say();
      out.push((await hover).person.tags,(await sum.cardRead('p1',true)).person.tags);""")
    assert got[0] == ['First', 2]  # the read for change A is on its way
    assert got[1][0] == 'Third' and got[1][1] <= 4
    assert got[2] == got[3] == ['Third']


def test_a_hover_of_the_new_day_never_joins_a_read_of_yesterday_from_before_a_change(client_modules):
    """The open card reads, a change arrives, and the department's day turns before the read ends: then somebody points."""
    got = live(client_modules, HOVER + """slow=600;tags=['Second'];change('people');await wait(330);
      tags=['Third'];change('people');now=Date.parse('2026-12-25T00:00:30Z');sum.cardRead('p1',true).catch(()=>{});for(const tick of ticks)tick();
      await wait(2600);say();out.push((await sum.cardRead('p1',true)).person.tags);""")
    assert got[0][0] == 'Third' and got[1] == ['Third']


def test_a_card_opened_on_the_new_day_never_joins_a_read_of_yesterday_from_before_a_change(client_modules):
    """The same with the hover first: its read is on its way over the change and midnight, then the name is opened."""
    got = live(client_modules, HOVER + """slow=600;tags=['Second'];sum.cardRead('p2',true).catch(()=>{});await wait(50);
      tags=['Third'];change('people');now=Date.parse('2026-12-25T00:00:30Z');const later=pc.personCard(ctx,{id:'p2',revision:1,display_name:'Dr Synthetic Person'});
      await wait(2600);out.push(['Second','Third'].filter(t=>later.textContent.includes(t)));""")
    assert got == [['Third']]


@pytest.mark.parametrize('pointing', [False, True], ids=['card alone', 'and a hover'])
def test_a_change_during_a_read_that_then_fails_is_still_read(client_modules, pointing):
    hover = "sum.cardRead('p1',true).catch(()=>{});" if pointing else ''
    got = live(client_modules, HOVER + f"""slow=700;status=503;tags=['Second'];change('people');await wait(330);
      status=200;tags=['Third'];change('people');{hover}await wait(2600);say();""")
    assert got[0][0] == 'Third'


@pytest.mark.parametrize('then,left', [('', ['Second', 1]), ("ctx.me.identity_id='another';", ['empty', 0]), ("ctx.me.department={id:'elsewhere'};", ['empty', 0])],
                         ids=['same person', 'another account', 'another department'])
def test_a_new_sign_in_empties_the_card_at_once_and_only_the_same_person_gets_it_back(client_modules, then, left):
    got = live(client_modules, f"""ctx.me.identity_id='i1';ctx.me.department={{id:'d1'}};pc.personCard(ctx,{{id:'p2'}});
      document.querySelector=()=>null;const own=pc.personCard(ctx,{{id:'p1',revision:1,display_name:'Dr Synthetic Person'}});await wait(80);
      const own_=()=>['First','Second'].filter(t=>own.textContent.includes(t)).join('+')||(own.textContent.trim()?'other':'empty');
      const asked=[];const f=globalThis.fetch;globalThis.fetch=async p=>{{if(String(p).includes('/p1/card?'))asked.push(p);return f(p);}};
      tags=['Second'];const n=own_();{then}api.clearSessionState();const at_once=own_();
      await wait(800);out.length=0;out.push([n,at_once,own_(),asked.length]);""")
    assert got == [['First', 'empty', *left]]
