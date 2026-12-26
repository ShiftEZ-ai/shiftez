"""While the sign-in stands over a kept page, only the sign-in hears the keyboard (the compiled signin_cover.ts in Node)."""
import json
import subprocess
from pathlib import Path

import pytest

from tests.test_client_app_fragments import cut
from tests.test_client_set_password import SET_PASSWORD_DOM
from tests.test_client_toast_save import FAKE_DOM

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r"""
const heard=[],ran=[],listeners=[];let queued=[];
globalThis.Node=class{};globalThis.HashChangeEvent=class{constructor(type){this.type=type;}};
globalThis.setTimeout=run=>{queued.push(run);return 0;};
const flush=()=>{const all=queued;queued=[];for(const run of all)run();};
globalThis.window={addEventListener:(type,run)=>listeners.push([type,run]),dispatchEvent:e=>send(e.type)};
globalThis.MutationObserver=class{constructor(run){MutationObserver.run=run;}observe(){}disconnect(){}};
const element=name=>Object.assign(new Node(),{name,isConnected:true,on:{},addEventListener(type,run){this.on[type]=run;},
  contains(n){return n===this||!!n&&n.host===this;},focus(){document.activeElement=this;}});
const dialog=name=>Object.assign(element(name),{open:false,showModal(){this.open=true;ran.push('shown '+name);},close(){this.open=false;}});
const field=element('field'),root={marks:new Set(),toggleAttribute(n){this.marks.add(n);},removeAttribute(n){this.marks.delete(n);}};
const palette={dispatchEvent:e=>ran.push('search '+e.type)};
globalThis.document={activeElement:field,title:'June rota',documentElement:root,querySelector:q=>q==='dialog.palette'?palette:null,getSelection:()=>({removeAllRanges(){ran.push('selection cleared');}})};
document.body=element('body');
const {covered,coverPage,uncover,onceUncovered}=await import(COVER);
// Any shortcut of the app, on the window and first in line among its own: added after the module, as every one is.
for(const type of ['keydown','copy','drop','popstate','hashchange'])window.addEventListener(type,e=>heard.push(e.key||type));
function send(type,target=document.body,more={}){
  const e={type,target,stopped:false,prevented:false,stopImmediatePropagation(){this.stopped=true;},preventDefault(){this.prevented=true;},...more};
  for(const [t,run] of listeners)if(t===type&&!e.stopped)run(e);return e;}
const said=()=>heard.splice(0),cover=dialog('sign-in'),password=element('password');password.host=cover;
const signIn=()=>coverPage(cover,()=>{document.title='Sign in';});
"""

HELD = ('keydown', 'keypress', 'keyup', 'copy', 'cut', 'paste', 'dragstart', 'dragover', 'drop', 'contextmenu', 'popstate', 'hashchange')
# Which of these the window hears, in the order they are added. The page is a stand-in, so the start fails later: that does not matter here.
PACKED = """const added=[],held=new Set(HELD),any=new Proxy(function(){},{apply:()=>any,construct:()=>any,set:()=>true,
  get:(_,k)=>k===Symbol.toPrimitive?()=>'':k===Symbol.iterator?function*(){}:k==='then'?undefined:any});
Object.assign(globalThis,{window:globalThis,removeEventListener(){},addEventListener(kind,_,how){if(held.has(kind))added.push([kind,how===true]);}});
for(const k of ['document','location','history','localStorage','sessionStorage','matchMedia','MutationObserver','HTMLElement','Element','Node'])globalThis[k]??=any;
await import(APP).catch(()=>{});console.log(JSON.stringify(added));process.exit(0);""".replace('HELD', json.dumps(HELD))


def run(client_modules, body):
    script = SCRIPT.replace('COVER', json.dumps((client_modules / 'signin_cover.js').as_uri())) + body + '\nprocess.exit(0);'
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_no_shortcut_is_heard_until_the_sign_in_is_finished(client_modules):
    got = run(client_modules, r"""
const keys=[['k',{ctrlKey:true}],['k',{metaKey:true}],['F',{ctrlKey:true,shiftKey:true}],['m',{altKey:true}],['F6',{}]];
const press=target=>{for(const [key,held] of keys)send('keydown',target,{key,...held});for(const key of ['?','w','Escape'])send('keydown',document.body,{key});return said();};
const before=press(document.body).length;signIn();
const behind=press(document.body),within=press(password),letter=send('keydown',password,{key:'a'}).stopped;said();
const copied=send('copy').prevented,dropped=send('drop').prevented,own=send('copy',password).prevented;said();
uncover(true);const after=press(document.body).length;
console.log(JSON.stringify({before,behind,within,letter,copied,dropped,own,after,ran:ran.slice(0,3),marks:[...root.marks]}));""")
    assert got == {'before': 8, 'behind': [], 'within': [], 'letter': False, 'copied': True, 'dropped': True, 'own': False,
                   'after': 8, 'ran': ['search cancel', 'shown sign-in', 'selection cleared'], 'marks': []}


@pytest.mark.parametrize('same', [True, False], ids=['signed in', 'signed out'])
def test_what_was_asked_for_meanwhile_follows_the_sign_in(client_modules, same):
    got = run(client_modules, r"""
signIn();const title=document.title;
send('popstate');send('hashchange');const during=said();
onceUncovered(()=>ran.push('first link'));onceUncovered(()=>ran.push('last link'));
document.activeElement=document.body;uncover(SAME);flush();
const links=ran.filter(x=>x.endsWith('link')),focus=document.activeElement.name;
signIn();send('hashchange');uncover(SAME);flush();
console.log(JSON.stringify({title,during,links,focus,steps:said(),now:document.title,covered:covered()}));""".replace('SAME', json.dumps(same)))
    assert got == {'title': 'Sign in', 'during': [], 'links': ['last link'] if same else [], 'focus': 'field' if same else 'body',
                   'steps': ['hashchange'] if same else [], 'now': 'June rota' if same else 'Sign in', 'covered': False}


def test_the_sign_in_stays_on_top(client_modules):
    """A window that opens late goes under it, the typed password keeps the focus, and only the app takes it away."""
    got = run(client_modules, r"""
signIn();document.activeElement=password;ran.length=0;
const late=dialog('late');late.open=true;MutationObserver.run([{target:late}]);const raised=[...ran],focus=document.activeElement.name;
ran.length=0;MutationObserver.run([{target:cover}]);const itself=[...ran];
cover.close();cover.on.close();const again=cover.open;
uncover();cover.on.close();
console.log(JSON.stringify({raised,focus,itself,again,lifted:cover.open}));""")
    assert got == {'raised': ['shown sign-in'], 'focus': 'password', 'itself': [], 'again': True, 'lifted': False}


def test_the_app_hears_the_cover_before_anything_else(client_modules):
    """Listeners on the window are heard in the order they were added, so the module comes first and needs no other."""
    first = next(line for line in (client_modules / 'app.js').read_text(encoding='utf-8').splitlines() if line.startswith('import'))
    assert './signin_cover.js' in first
    assert not [line for line in (client_modules / 'signin_cover.js').read_text(encoding='utf-8').splitlines() if line.startswith('import')]


def test_shortcuts_wait_for_the_sign_in_cover_and_resume_afterwards(client_modules):
    """The page waits while sign-in is open, then its normal keyboard actions work again."""
    script = FAKE_DOM + f"""
globalThis.window = globalThis;
const events = new EventTarget();
window.addEventListener = events.addEventListener.bind(events);
window.removeEventListener = events.removeEventListener.bind(events);
window.dispatchEvent = events.dispatchEvent.bind(events);
document.addEventListener = events.addEventListener.bind(events);
document.removeEventListener = events.removeEventListener.bind(events);
document.dispatchEvent = events.dispatchEvent.bind(events);
const cover = new N('dialog'); cover.className = 'login-resume'; cover.open = true;
const feedback = new N('div'); feedback.className = 'fb-dialog';
body.append(cover, feedback);
const query = document.querySelector.bind(document);
document.querySelector = selector => selector === 'dialog.login-resume' ? cover : selector === '.fb-dialog' ? feedback : query(selector);
const {{installFeedback}} = await import({json.dumps((client_modules / 'feedback.js').as_uri())});
installFeedback({{me: () => ({{identity_id: 'synthetic-id', roles: []}}), navigate() {{}}, zone: () => 'UTC', pageLabel: () => 'Home'}});
const page = [];
document.addEventListener('keydown', event => page.push(event.key));
const press = (key, modifiers) => {{
  const event = Object.assign(new Event('keydown', {{bubbles: true, cancelable: true}}), {{key, ...modifiers}});
  document.dispatchEvent(event);
  return {{prevented: event.defaultPrevented, page: [...page]}};
}};
const coveredK = press('k', {{ctrlKey: true}}), coveredF = press('f', {{ctrlKey: true, shiftKey: true}});
cover.open = false;
const openK = press('k', {{ctrlKey: true}}), openF = press('f', {{ctrlKey: true, shiftKey: true}});
console.log(JSON.stringify({{coveredK, coveredF, openK, openF}}));
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {
        'coveredK': {'prevented': True, 'page': []},
        'coveredF': {'prevented': True, 'page': []},
        'openK': {'prevented': False, 'page': ['k']},
        'openF': {'prevented': True, 'page': ['k', 'f']},
    }


def sign_in_page(client_modules, body):
    """`body` with the app's own sign-in, which asks the server through `answer`."""
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = [cut(app, pattern) for pattern in (r'\n(function showResumeDialog\(.*?\n\})\n', r'\n(async function showLogin\(.*?\n\})\n')]
    script = SET_PASSWORD_DOM + f"const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});" \
        f"const {{busy,working}}=await import({json.dumps((client_modules / 'loading.js').as_uri())});" + r"""
const {el,field,check,select,button,iconButton,note,avatar,announce,readFailed,signedOutCard}=dom,root=document.createElement('div');
let me={deployment:'test'},signinChoice='',recoveryVisit=null,session=0,covers=0,asked=0,known=null,answer;
const get=()=>{asked++;return new Promise((ok,fail)=>{answer={ok,fail};});},sessionKey=()=>session,documentTitle=()=>{},setTableAccount=()=>{},forgetSession=()=>shade()?.remove();
const takeSigninError=()=>'',takePasswordSet=()=>false,rememberedAccount=()=>known,resumeAs=async()=>{},stopSigninRecovery=()=>{},stillLoading=()=>{};
const resuming=()=>!!document.querySelector('dialog.login-resume'),coverPage=d=>{covers++;d.showModal();};
document.body.append(root);globalThis.HTMLAnchorElement??=class{};Object.assign(window,{setInterval,clearInterval});
const shade=()=>document.querySelector('dialog.login-resume');let again;const bootFailure=(_,retry)=>{again=retry;};
const config={password_login:true,institutional_login:false,deployment:'test'};
""" + '\n'.join(parts) + body + '\nprocess.exit(0);'
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_page_is_covered_at_once_whatever_the_form_does(client_modules):
    """The words are there before the form. One that fails says so in the same cover, and trying again never lifts it."""
    got = sign_in_page(client_modules, r"""
const words=()=>shade().textContent,has=text=>words().includes(text);
void showLogin('Your session ended.','who');const first=shade();
const at_once=[has('Your session ended.'),has('Opening sign-in…'),!!first.querySelector('form')];
void showLogin('Your session ended.','who');const once=[asked,covers];
answer.fail(new Error('No answer.'));await settle();
const failed=[shade()===first,has('Your session ended.'),has('Couldn’t load sign-in.'),has('Opening sign-in…')];
first.querySelectorAll('button').find(b=>b.textContent==='Retry').click();
const retried=[shade()===first,has('Opening sign-in…'),asked];
answer.ok(config);await settle();
const form=[shade()===first,has('Opening sign-in…'),!!first.querySelector('form'),covers];
first.remove();void showLogin('Your session ended.','who');shade().remove();session++;  // signed in again before the form came
answer.ok(config);await settle();
console.log(JSON.stringify({at_once,once,failed,again:retried,form,left:!!shade()}));""")
    assert got == {'at_once': [True, True, False], 'once': [1, 1], 'failed': [True, True, True, False],
                   'again': [True, True, 2], 'form': [True, False, True, 1], 'left': False}


@pytest.mark.parametrize('remembered', ['null', "{name:'Anna Sample',username:'anna'}"], ids=['no account', 'a remembered account'])
def test_a_name_typed_in_the_cover_goes_on_with_the_sign_in_page(client_modules, remembered):
    """When the sign-in page takes over, also one that is there only at the second try. It starts at the name again."""
    got = sign_in_page(client_modules, f'known={remembered};' + r"""
const names=box=>box.querySelector('input[autocomplete="username"]'),open=async(...how)=>{void showLogin(...how);answer.ok(config);await settle();};
const seen=async typed=>{
  await open('Your session ended.','who');
  if(known&&typed)shade().querySelectorAll('button').find(b=>b.textContent==='Use another account').click();
  if(typed){names(shade()).value=typed;shade().querySelector('#current-password').value='Typed too';}
  void showLogin('Your session ended.');answer.fail(new Error('No answer.'));await settle();
  again();answer.ok(config);await settle();
  return [!!shade(),names(root).value,names(root).closest('.field').hidden,root.querySelector('#current-password').value,root.textContent.includes('Continue')&&!!root.querySelector('.login-account')];};
console.log(JSON.stringify([await seen('ben'),await seen('')]));""")
    kept = remembered != 'null'
    assert got == [[False, 'ben', False, '', False], [False, 'anna' if kept else '', kept, '', kept]]


def test_the_packed_client_adds_these_listeners_first(client_modules, tmp_path):
    """As the image packs it: files shared by several parts of the app start before app.js."""
    (tmp_path / 'assets').mkdir()
    subprocess.run(['node', 'scripts/bundle_web.mjs', str(client_modules), str(tmp_path)], cwd=ROOT, check=True, timeout=120)
    out = subprocess.run(['node', '--input-type=module', '-e', PACKED.replace('APP', json.dumps((tmp_path / 'assets/app.js').as_uri()))],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    added = json.loads(out.stdout)
    assert len(added) > len(HELD) and added[:len(HELD)] == [[kind, True] for kind in HELD]
