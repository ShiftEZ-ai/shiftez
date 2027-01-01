"""#4251: a reload of the page never drops an own save. api.ts openSaveNow says whether one is open, stale_bundle.ts waits
for it before the reload onto a new version and then decides again."""
from .test_client_app_fragments import cut, node
from .test_client_submit_save_hold import HELD_REPLIES, run_api


def test_every_open_own_save_counts_and_nothing_else(client_modules):
    """Waiting for the edit's check, on its way, queued behind another, being confirmed, a closure and a saved view; not an
    automatic check, not a merge's worker job, and nothing once each has ended."""
    got = run_api(client_modules, HELD_REPLIES + r"""
const got={},open=()=>api.openSaveNow(),edit=n=>api.command('shift.update',{workspace_id:'A',n},'s1',1).then(()=>'ok',e=>e.code);
const next=async()=>{await until('write sent',()=>held.length);return held.shift();};
let allow;api.guardDraftEdits(()=>new Promise(r=>{allow=r;}));
let save=edit(1);await until('edit check asked',()=>allow);got.guard=[open(),held.length];allow(true);api.guardDraftEdits(null);
let reply=await next();got.sent=open();
const second=edit(2);let between=[];window.addEventListener('rota-saved',()=>between.push(open()),{once:true});
reply.ok();await save;got.queued=[...between,open()];(await next()).ok();await second;got.done=open();
save=edit(3);(await next()).lose();await until('checking',()=>api.confirmingNow());got.confirming=open();
virtualClock=true;setTimeout(()=>{},0);await until('write sent',()=>held.length);virtualClock=false;held.shift().ok();await save;got.confirmed=open();
save=closure();reply=await next();got.closure=open();reply.ok();await save;
save=api.command('table_view.create',{table_key:'people',name:'v',definition:{}});reply=await next();got.view=open();reply.ok();await save;
save=api.command('job.create',{workspace_id:'A',kind:'validation'});reply=await next();got.check=open();reply.ok();await save;
const merge=api.beginSaveHold('workspace.merge.apply',['A'],{words:'x',label:'y',run(){}});got.merge=open();
save=edit(4);reply=await next();got.mergeAndSave=open();reply.ok();await save;merge();got.end=open();
console.log(JSON.stringify(got));
""")
    assert got == {'guard': [True, 0], 'sent': True, 'queued': [True, True], 'done': False, 'confirming': True, 'confirmed': False,
                   'closure': True, 'view': True, 'check': False, 'merge': False, 'mergeAndSave': True, 'end': False}


STALE = r"""
let reloads=0,unsaved=false;const said=[],asked=[];location.reload=()=>{reloads++;};
const stale=await import(new URL('stale_bundle.js',import.meta.resolve?.(API)??API));
stale.staleHooks({unsaved:()=>unsaved,ask:()=>asked.push(1),waiting:on=>said.push(on)});
const edit=n=>api.command('shift.update',{workspace_id:'A',n},'s1',1).then(()=>'ok',e=>e.code);
"""


def stale(client_modules, body):
    api = (client_modules / 'api.js').as_uri()
    return run_api(client_modules, HELD_REPLIES + f"const API='{api}';" + STALE + body)


def test_the_own_reload_waits_for_every_save_then_decides_again(client_modules):
    """Two faults, two saves: one reload, after the second save. Past 3 s the page says what it waits for. Something unsaved
    by then keeps the page; with nothing open the reload is immediate."""
    got = stale(client_modules, r"""
const got={};
for(const typed of [false,true]){
  const build='new-'+typed;stale.noticeServerBuild(build);reloads=0;said.length=0;asked.length=0;unsaved=false;
  const saves=[edit(1),edit(2)];await until('write sent',()=>held.length);
  const answers=[stale.updateAfter(true),stale.updateAfter(true)];
  let later=false;setTimeout(()=>{later=true;},4000);virtualClock=true;setTimeout(()=>{},0);await until('4 s passed',()=>later);virtualClock=false;
  const waiting=[reloads,...said];held.shift().ok();await saves[0];await until('write sent',()=>held.length);const between=reloads;
  unsaved=typed;held.shift().ok();await saves[1];await until('wait over',()=>said.length===2);await new Promise(r=>setImmediate(r));
  got[typed]={answers,waiting,between,end:reloads,said:[...said]};
}
unsaved=false;reloads=0;stale.noticeServerBuild('new-idle');got.idle=[stale.updateAfter(true),reloads];
console.log(JSON.stringify(got));
""")
    wait = {'answers': ['ask', 'ask'], 'waiting': [0, True], 'between': 0, 'said': [True, False]}
    assert got == {'false': {**wait, 'end': 1}, 'true': {**wait, 'end': 0}, 'idle': ['reload', 1]}


def test_a_wait_says_whether_every_save_was_saved(client_modules):
    """False when one of them was refused, not confirmed, declined before it was sent, or an Undo refused, although another
    was saved after it; true when all were, a closure too."""
    got = stale(client_modules, r"""
const got={},next=async()=>{await until('write sent',()=>held.length);return held.shift();},went=p=>p.then(()=>'ok',()=>0);
const ended=async(name,...saves)=>{const wait=stale.afterSaves();got[name]=wait;await Promise.all(saves.map(went));got[name]=await wait;};
const after=async(end,...saves)=>{for(const how of end)(await next())[how]();};
void after(['ok','ok']);await ended('saved',edit(1),edit(2));
void after(['ok']);await ended('closure',closure());
void after(['refuse','ok']);await ended('refusedThenSaved',edit(1),edit(2));
void after(['ok','refuse']);await ended('savedThenRefused',edit(1),edit(2));
void after(['refuse']);await ended('undoRefused',api.undoLatestDraft('A',{id:'e1',revision:1,own:false}));
void after(['lose']);await ended('unknown',closure());
api.guardDraftEdits(async()=>false);await ended('declined',edit(1));api.guardDraftEdits(null);
void after(['ok']);await ended('savedAgain',edit(1));
console.log(JSON.stringify(got));
""")
    assert got == {'saved': True, 'closure': True, 'refusedThenSaved': False, 'savedThenRefused': False, 'undoRefused': False,
                   'unknown': False, 'declined': False, 'savedAgain': True}


def test_the_own_reload_stays_off_once_a_save_it_waited_for_was_refused(client_modules):
    """The update is offered instead, also when the refusal's own message is one more fault (a server error)."""
    got = stale(client_modules, r"""
stale.noticeServerBuild('new');const save=api.command('shift.update',{workspace_id:'A'},'s1',1).catch(e=>stale.staleFault(e));
await until('write sent',()=>held.length);const first=stale.updateAfter(true);
held.shift().refuse(500);const told=await save;await new Promise(r=>setImmediate(r));
console.log(JSON.stringify({first,told,later:stale.updateAfter(true),reloads,asked:asked.length>0}));
""")
    assert got == {'first': 'ask', 'told': 'ask', 'later': 'ask', 'reloads': 0, 'asked': True}


def test_a_waiting_save_dropped_by_a_new_sign_in_ends_the_wait(client_modules):
    """The queue never sends a save as another session: it ends then, and a reload that waits for it hears that."""
    got = stale(client_modules, r"""
const saves=[edit(1),edit(2)];await until('write sent',()=>held.length);
let gone=false,well;const wait=stale.afterSaves().then(w=>{gone=true;well=w;});
await signInAgain();const during=[gone,api.openSaveNow()];held.shift().lose();
const codes=await Promise.all(saves);await wait;
console.log(JSON.stringify({during,codes,gone,well,open:api.openSaveNow(),sent:held.length}));
""")
    assert got == {'during': [False, True], 'codes': ['SESSION_CHANGED', 'SESSION_CHANGED'], 'gone': True, 'well': False, 'open': False, 'sent': 0}


def test_a_pressed_reload_waits_first_and_its_answer_covers_only_that_reload(client_modules):
    """app.ts reloadToUpdate: with a save open it waits, then asks once about everything typed by then. Discard changes
    silences the browser for that reload only: not after one that failed, nor for the next. A save that was not saved keeps
    the page, without a question; the next press reloads. Two buttons pressed while it waits ask once."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    press = cut(source, r'\n(let reloadPressed = null;\nconst reloadToUpdate = .*?;)\nconst WEB_RELEASE')
    unsaved = cut(source, r'\n(const unsavedNow = [^\n]+;)\n')
    leaving = cut(source, r"\n(let reloadAgreed = false;.*?window\.addEventListener\('beforeunload'.*?\n?.*?\}\);)\n")
    got = node(r"""
let open=false,typed='',leaveCheck=()=>!!typed,ended=null,question=null,close;const log=[],sheetStagedCount=()=>0;
let dirtyPanel=false;const dockDirty=()=>dirtyPanel;
const window={addEventListener:(_,run)=>{close=run;}},openSaveNow=()=>open,reloadLoses=()=>unsavedNow();
const afterSaves=()=>new Promise(done=>{ended=(well=true)=>{open=false;done(well);};}),leaveGuard=(_,go)=>{log.push('asks about '+typed);question=go;};
const closing=()=>{let asks=false;close({preventDefault(){asks=true;}});return asks;},turn=()=>new Promise(r=>setTimeout(r));
""" + press + unsaved + leaving + r"""
const reload=()=>{log.push('reloads, browser asks: '+closing());},failing=()=>{throw new Error('Synthetic');};
open=true;typed='first';reloadToUpdate(reload);log.push('waits');typed='second';ended();await turn();
open=true;question();log.push('waits again');typed='third';ended();await turn();question();
log.push('next closing asks: '+closing());
reloadToUpdate(failing);try{question();}catch(e){log.push(e.message);}log.push('closing after a failure asks: '+closing());
typed='';open=true;reloadToUpdate(reload);ended(false);await turn();log.push('stays');
reloadToUpdate(reload);
const ends=[];open=true;typed='fourth';for(const press of [1,2]){reloadToUpdate(reload);ends.push(ended);}open=false;for(const end of new Set(ends))end();await turn();
typed='';dirtyPanel=true;const restored=closing();
let agreed;reloadAgreedOnce(()=>{agreed=closing();});
const again=closing();dirtyPanel=false;
console.log(JSON.stringify({log,restored,agreed,again,discarded:closing()}));
""")
    assert got['log'] == ['waits', 'asks about second', 'waits again', 'asks about third', 'reloads, browser asks: false',
                          'next closing asks: true', 'asks about third', 'Synthetic', 'closing after a failure asks: true',
                          'stays', 'reloads, browser asks: false', 'asks about fourth']
    assert (got['restored'], got['agreed'], got['again'], got['discarded']) == (True, False, True, False)


def test_a_save_that_outlives_its_session_stays_open_until_it_is_answered(client_modules):
    """The app started again for other access (clearSessionState) while a save is on its way: a reload waits for it, one asked
    for before the start and one after it. Its end is told once, and no reload takes it for well ended, whatever the answer."""
    got = stale(client_modules, r"""
const told=[],got=[];window.addEventListener('rota-save-outlived',e=>told.push(e.detail.message));
for(const [name,send] of [['command',()=>edit(1)],['view',()=>api.command('table_view.create',{table_key:'people',name:'v',definition:{}}).catch(()=>0)],['closure',closure]])
  for(const how of ['ok','refuse','lose']){
    told.length=0;let before='waits',after='waits';const save=send();await until('write sent',()=>held.length);
    stale.afterSaves().then(w=>{before=w;});api.clearSessionState();await signInAgain();
    stale.afterSaves().then(w=>{after=w;});await new Promise(r=>setImmediate(r));
    const during=[before,after,api.openSaveNow()];held.shift()[how]();await save;await new Promise(r=>setImmediate(r));
    got.push([name,how,...during,before,after,api.openSaveNow(),told.length]);
  }
console.log(JSON.stringify(got));
""")
    assert got == [[name, how, 'waits', 'waits', True, False, False, False, 1]
                   for name in ('command', 'view', 'closure') for how in ('ok', 'refuse', 'lose')]
