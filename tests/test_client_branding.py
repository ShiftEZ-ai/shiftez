"""Application branding in the client: the public answer is read field by field (only this site's own image paths, the
generated defaults for anything unusable), and the static start-up page and manifest name the generated default app.
Start-up and sign-in never wait for the branding read or a logo's decode, and a late answer never overwrites a newer one."""
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from packages.contracts import schemas as s

ROOT = Path(__file__).resolve().parents[1]


def asset(client_modules, name):
    """A default image as the module resolves it: its file URL's path (`/C:/...` on Windows)."""
    return urlparse((client_modules / name).as_uri()).path


def parse(client_modules, value):
    script = (f"const m=await import({json.dumps((client_modules/'brand.js').as_uri())});"
              "console.log(JSON.stringify(m.parseBranding(JSON.parse(process.argv[1]))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(value)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_public_branding_is_read_field_by_field_with_only_local_images(client_modules):
    good = {'short_name': 'KR', 'app_name': 'Rota', 'institution_name': 'Hospital', 'emblem_url': '/api/branding/images/a',
            'wordmark_url': '/api/branding/images/b', 'emblem_alt': '', 'wordmark_alt': 'Hospital', 'revision': 3}
    assert parse(client_modules, good) == good
    defaults = {**s.BRANDING_DEFAULTS, 'emblem_url': asset(client_modules, s.BRANDING_DEFAULTS['emblem_url']), 'revision': 0}
    for value in (None, [], 'x', {'revision': 0, 'wordmark_url': ''}):
        assert parse(client_modules, value) == defaults
    hostile = {**good, 'short_name': 'x' * 161, 'app_name': '  ', 'emblem_url': '//evil.example/x.png', 'wordmark_url': 'javascript:alert(1)',
               'emblem_alt': 5, 'revision': 1.5}
    assert parse(client_modules, hostile) == {**good, 'short_name': s.BRANDING_DEFAULTS['short_name'],
        'app_name': s.BRANDING_DEFAULTS['app_name'],
        'emblem_url': asset(client_modules, s.BRANDING_DEFAULTS['emblem_url']), 'wordmark_url': s.BRANDING_DEFAULTS['wordmark_url'],
        'emblem_alt': s.BRANDING_DEFAULTS['emblem_alt'], 'revision': 0}
    for url in ('data:image/png;base64,AA', 'https://example.org/a.png', '/a\\b', '/a b'):
        assert parse(client_modules, {**good, 'emblem_url': url})['emblem_url'] == asset(client_modules, s.BRANDING_DEFAULTS['emblem_url'])


def test_static_startup_fallbacks_name_the_generated_default_app():
    name = s.BRANDING_DEFAULTS['short_name']
    html = (ROOT / 'apps/web/public/index.html').read_text(encoding='utf-8')
    assert f' {name}</title>' in html and f'<h1 data-brand-name>{name}</h1>' in html
    # The start-up screen keeps the logo's place empty until the organisation's own is known; the tab icon names the stand-in.
    assert '<img class="brand-logo" width="160" height="160" alt="">' in html
    assert f'<link rel="icon" href="/assets/{s.BRANDING_DEFAULTS["emblem_url"]}"' in html
    # The branding is asked for before the styles, which the start-up script would otherwise wait for.
    asked = html.index('<link rel="preload" href="/api/branding" as="fetch" crossorigin>')
    assert asked < html.index('<script src="/assets/startup.js">') < html.index('<link rel="stylesheet"')
    # The web manifest is generated from the active branding by the API (one owner); the page links it there.
    assert '<link rel="manifest" href="/api/pwa/manifest.webmanifest">' in html
    # startup.ts runs only when app.js failed to load: it names no brand until the configured one is known,
    # when the public branding still answers (C29).
    startup = (ROOT / 'apps/web/src/startup.ts').read_text(encoding='utf-8')
    assert "'The rota can’t be reached'" in startup
    assert "fetch('/api/branding')" in startup and '`${short} can’t be reached`' in startup
    # Reset/invite links and Integrations use the configured app_name from BRANDING_DEFAULTS, not hardcoded names.
    accounts = (ROOT / 'apps/web/src/accounts.ts').read_text(encoding='utf-8')
    assert 'documentTitle(' in accounts
    integrations = (ROOT / 'apps/web/src/integrations.ts').read_text(encoding='utf-8')
    assert '${brand().app_name} warns two weeks before.' in integrations
    assert '${brand().app_name} no longer holds the token' in integrations
    for kind in ('emblem', 'wordmark'):
        path = s.BRANDING_DEFAULTS[kind + '_url']
        if path:
            assert (ROOT / 'apps/web/public/assets' / path).is_file()


APPLY = r"""
const pending={},requests=[];
globalThis.Image=class{set src(u){this.u=u;requests.push(u);}get src(){return this.u;}
  decode(){return new Promise((ok,no)=>{pending[this.u]={ok:()=>{this.naturalWidth=1;this.naturalHeight=1;ok();},no:()=>no(new Error('x'))};});}};
const painted={};const slot=k=>[{set textContent(v){painted[k]=v;}}];
globalThis.document={title:'',querySelectorAll:s=>s==='[data-brand-name]'?slot('name'):s==='[data-brand-short]'?slot('short'):[]};
const m=await import(process.argv[1]);
const tick=()=>new Promise(r=>setImmediate(r));
const out={};const b=(rev,tag)=>({...m.brand(),short_name:'S '+tag,app_name:'App '+tag,emblem_url:'/e/'+tag,wordmark_url:'/w/'+tag,emblem_alt:tag,revision:rev});
// A logo that never loads: the name shows at once, the shown logo stays, and nothing waits for it.
let settled=false;m.applyBranding(b(2,'slow')).then(()=>{settled=true;});const bootTitle=document.title;m.documentTitle('Sign in');
await tick();out.slow={name:m.brand().app_name,painted:painted.name,short:painted.short,bootTitle,title:document.title,emblem:m.brand().emblem_url,settled};
// Newer branding asked for while the older one's logos load: the older late logo never overwrites it.
m.applyBranding(b(3,'new'));pending['/e/new'].ok();await tick();pending['/e/slow'].ok();await tick();
out.race={name:m.brand().app_name,emblem:m.brand().emblem_url,alt:m.brand().emblem_alt};
// An older revision is ignored; a failing logo keeps the one shown.
await m.applyBranding(b(1,'old'));out.older=m.brand().app_name;
const failing=m.applyBranding(b(4,'bad'));pending['/e/bad'].no();pending['/w/bad'].no();await failing;
out.failed={name:m.brand().app_name,emblem:m.brand().emblem_url};
// A supplied wordmark can be removed without loading an empty URL.
const supplied=m.applyBranding(b(5,'custom'));pending['/e/custom'].ok();pending['/w/custom'].ok();await supplied;
const first=m.brand().wordmark_url;
const cleared=m.applyBranding({...m.brand(),wordmark_url:'',revision:6});pending['']?.ok();await cleared;
out.wordmark={first,after:m.brand().wordmark_url,requestedEmpty:requests.includes('')};
console.log(JSON.stringify(out));
"""


def test_branding_never_waits_for_a_logo_and_a_late_answer_never_overwrites_newer(client_modules):
    out = json.loads(subprocess.run(['node', '--input-type=module', '-e', APPLY, (client_modules/'brand.js').as_uri()],
                                    capture_output=True, text=True, check=True, timeout=15).stdout)
    default = asset(client_modules, s.BRANDING_DEFAULTS['emblem_url'])
    assert out['slow'] == {'name': 'App slow', 'painted': 'App slow', 'short': 'S slow', 'bootTitle': 'App slow', 'title': 'Sign in · App slow', 'emblem': default,
                           'settled': False}
    assert out['race'] == {'name': 'App new', 'emblem': '/e/new', 'alt': 'new'}
    assert out['older'] == 'App new'
    assert out['failed'] == {'name': 'App bad', 'emblem': '/e/new'}
    assert out['wordmark'] == {'first': '/w/custom', 'after': '', 'requestedEmpty': False}


def test_start_up_and_sign_in_never_wait_for_the_branding_read():
    # The boot-ready boundary (account read, sign-in config) awaits no branding read or logo: it is started once, unawaited.
    app = (ROOT / 'apps/web/src/start.ts').read_text(encoding='utf-8')
    assert app.count("'/api/branding'") == 1 and app.count('readBranding()') == 1
    assert '\nreadBranding();' in app
    assert not re.search(r'await[^;]*(readBranding|applyBranding|/api/branding)', app)


STARTUP = r"""
const {runInNewContext}=await import('node:vm');const {readFileSync}=await import('node:fs');
const source=readFileSync(process.argv[1],'utf8').replace(/^import .*$/m,'const loadingClock=()=>"";');
const tick=()=>new Promise(r=>setImmediate(r));
async function start(answer,failing=[],waits=[]){
  const logo={src:'',alt:'',cls:'',classList:{toggle(c,on){if(c==='brand-wordmark')logo.cls=on?c:'';else logo.own=on;}}},name={textContent:'Rota'},timers=[],drawn=[],ready=[];
  Object.defineProperty(logo,'src',{get:()=>drawn.at(-1)||'',set:v=>{drawn.push(v);}});
  const world={AbortController,location:{pathname:'/'},localStorage:{getItem:()=>null},performance:{now:()=>0},HTMLScriptElement:class{},
    fetch:()=>answer==='silent'?new Promise(()=>{}):Promise.resolve({ok:answer!==null,json:async()=>answer}),
    Image:class{decode(){return waits.includes(this.src)?new Promise(()=>{}):failing.includes(this.src)?Promise.reject(new Error('x')):Promise.resolve();}},
    setTimeout:(run,ms)=>{timers.push({run,ms});return timers.length;},clearTimeout:id=>{timers[id-1].off=true;},
    document:{cookie:'',readyState:'loading',addEventListener:(type,run)=>{if(type==='readystatechange')ready.push(run);},
      documentElement:{classList:{add(){},remove(){}},setAttribute(){}},
      querySelector:q=>q==='link[rel=icon]'?{href:'/bundled.png'}:q==='#main.boot > .brand-logo'?logo:q==='#main.boot > [data-brand-name]'?name:null}};
  runInNewContext(source,world);for(let i=0;i<4;i++)await tick();
  const before=[...drawn];ready.forEach(run=>run());for(let i=0;i<6;i++)await tick();
  const soon=[...drawn];for(const t of timers)if(t.ms===3000&&!t.off)t.run();
  return {before,soon,after3s:drawn.at(-1),plate:logo.cls,own:logo.own,name:name.textContent};
}
const own={app_name:'Cedar rota',emblem_url:'/e',wordmark_url:'/w',emblem_alt:'',wordmark_alt:'Cedar'};
console.log(JSON.stringify({bundled:await start({...own,wordmark_url:'',emblem_url:'/bundled.png'}),wordmark:await start(own),emblem:await start({...own,wordmark_url:''}),brokenWordmark:await start(own,['/w']),
  broken:await start(own,['/w','/e']),refused:await start(null),silent:await start('silent'),slowLogo:await start({...own,wordmark_url:''},[],['/e']),
  foreign:await start({...own,wordmark_url:'//evil.example/w',emblem_url:'https://evil.example/e'})}));
"""


def test_start_up_draws_the_organisations_one_logo_and_never_the_bundled_one_first(client_modules):
    out = json.loads(subprocess.run(['node', '--input-type=module', '-e', STARTUP, str(client_modules / 'startup.js')],
                                    capture_output=True, text=True, check=True, timeout=15).stdout)
    assert all(case['before'] == [] for case in out.values())  # the page's body is not here yet
    # One logo, the organisation's own: the wordmark when there is one, else the emblem. Nothing else is drawn before it.
    assert out['wordmark'] == {'before': [], 'soon': ['/w'], 'after3s': '/w', 'plate': 'brand-wordmark', 'own': True, 'name': 'Cedar rota'}
    assert out['emblem'] == {'before': [], 'soon': ['/e'], 'after3s': '/e', 'plate': '', 'own': True, 'name': 'Cedar rota'}
    assert out['brokenWordmark']['soon'] == ['/e'] and out['brokenWordmark']['plate'] == ''
    assert out['bundled']['soon'] == ['/bundled.png'] and not out['bundled']['own']  # its round shape is kept
    # Never an empty place for good: the bundled emblem stands in for a refused read, broken logos and another site's.
    for case in ('broken', 'refused', 'foreign'):
        assert out[case]['soon'] == ['/bundled.png'] and not out[case]['own'], case
    # No answer, or a logo that never arrives: after 3 s.
    for case in ('silent', 'slowLogo'):
        assert out[case]['soon'] == [] and out[case]['after3s'] == '/bundled.png', case


def test_one_logo_box_shows_the_wordmark_or_the_emblem(client_modules):
    script = r"""
const images=[];globalThis.Image=class{decode(){this.naturalWidth=this.naturalHeight=1;return this.src.includes('stuck')?new Promise(()=>{}):Promise.resolve();}};
globalThis.document={title:'',createElement:()=>{const on=new Set(),n={className:'',src:'',classList:{toggle:(c,v)=>v?on.add(c):on.delete(c)},on};images.push(n);return n;},
  querySelectorAll:q=>q==='img.brand-logo'?images.filter(n=>n.className==='brand-logo'):[]};
const m=await import(process.argv[1]);const logo=m.brandLogo();const seen=()=>[logo.src,logo.on.has('brand-wordmark')],out={first:seen()};
const own=(o)=>({...m.brand(),emblem_url:'/e',wordmark_url:'',revision:2,...o});
void m.applyBranding(own({emblem_url:'/stuck'}));await new Promise(r=>setImmediate(r));out.stuck=seen();
m.bundledLogos();out.standIn=seen();
await m.applyBranding(own({revision:3}));out.emblem=seen();
await m.applyBranding(own({wordmark_url:'/w',revision:4}));out.wordmark=seen();
await m.applyBranding(own({revision:5}));out.removed=seen();
console.log(JSON.stringify(out));"""
    out = json.loads(subprocess.run(['node', '--input-type=module', '-e', script, (client_modules / 'brand.js').as_uri()],
                                    capture_output=True, text=True, check=True, timeout=15).stdout)
    bundled = asset(client_modules, s.BRANDING_DEFAULTS['emblem_url'])
    assert out == {'first': ['', False], 'stuck': ['', False], 'standIn': [bundled, False], 'emblem': ['/e', False],
                   'wordmark': ['/w', True], 'removed': ['/e', False]}
